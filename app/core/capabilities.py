"""
Capability System — Per-user Feature Module Access Control
==========================================================

Public API:
    seed_capability_defaults(user_id, role, session)  — call on first login
    get_user_capabilities(user_id, session)            — returns set of active, unexpired module_names
    can_load_module(user_id, module_name, session)     — True if user has access
    grant_capability(user_id, module_name, session, granted_by=None, source="admin_grant", *, expires_at=None)
    revoke_capability(user_id, module_name, session)

Architecture:
    - Pipeline modules are NEVER stored here. They are always-on.
    - Only Feature Modules (user-loadable) get rows in user_capabilities.
    - Defaults are seeded from CAPABILITY_DEFAULTS in product_manifest.py.
    - Admin role gets all modules via the "__all__" sentinel.
    - Redis caches the capability set per user for the session duration.
"""

import logging
from collections.abc import Callable
from datetime import datetime

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utc import to_utc, utc_now

logger = logging.getLogger(__name__)

_CACHE_TTL = 3600  # 1 hour — capability sets are stable within a session


# =============================================================================
# Internal helpers
# =============================================================================


def _cache_key(user_id: str) -> str:
    return f"capabilities:v2:{user_id}"


async def _cache_get(user_id: str) -> set[str] | None:
    """Read capability set from Redis. Returns None on miss or Redis unavailable."""
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        if redis is None:
            return None
        raw = await redis.smembers(_cache_key(user_id))
        if raw:
            return {v.decode() if isinstance(v, bytes) else v for v in raw}
        return None
    except Exception as exc:
        logger.debug("Capability cache read skipped: %s", exc)
        return None


async def _cache_set(user_id: str, modules: set[str]) -> None:
    """Write capability set to Redis with TTL."""
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        if redis is None:
            return
        key = _cache_key(user_id)
        if modules:
            await redis.sadd(key, *modules)
            await redis.expire(key, _CACHE_TTL)
    except Exception as exc:
        logger.debug("Capability cache write skipped: %s", exc)


async def _cache_invalidate(user_id: str) -> None:
    """Remove cached capability set for a user."""
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        if redis is None:
            return
        await redis.delete(_cache_key(user_id))
    except Exception as exc:
        logger.warning(
            "Capability cache invalidation failed; cached capabilities may be stale until TTL: %s",
            type(exc).__name__,
        )


def _dialect_insert(dialect_name: str):
    if dialect_name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert

        return insert
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert

        return insert
    raise RuntimeError(f"Capability writes require SQLite or PostgreSQL, got {dialect_name or 'unknown dialect'}")


# =============================================================================
# Public API
# =============================================================================


async def seed_capability_defaults(
    user_id: str,
    role: str,
    session: AsyncSession,
) -> int:
    """
    Seed user_capabilities with role defaults on first login.

    Only inserts rows that don't already exist in any state — safe to call on
    every login and safe under concurrent first-login seeding because the
    insert relies on the database uniqueness invariant rather than a
    read-then-insert check. An inactive row is an authoritative revocation
    tombstone: seeding never reactivates it or inserts a replacement active
    row. Restoring a revoked module requires an explicit grant. Returns the
    number of new rows inserted.
    """
    from app.core.product_manifest import CAPABILITY_DEFAULTS, MANIFEST
    from app.models.models import UserCapability

    defaults = CAPABILITY_DEFAULTS.get(role, CAPABILITY_DEFAULTS.get("tenant", []))

    if defaults == ["__all__"]:
        defaults = [e.module_path for e in MANIFEST.all()]

    defaults = list(dict.fromkeys(defaults))

    if not defaults:
        return 0

    now = utc_now()
    rows = [
        {
            "user_id": user_id,
            "module_name": module_name,
            "is_active": True,
            "source": "role_default",
            "granted_at": now,
            "updated_at": now,
        }
        for module_name in defaults
    ]

    dialect_name = session.bind.dialect.name if session.bind is not None else ""
    insert = _dialect_insert(dialect_name)
    stmt = insert(UserCapability.__table__).values(rows)
    stmt = stmt.on_conflict_do_nothing(index_elements=["user_id", "module_name"])
    result = await session.execute(stmt)
    await session.commit()

    inserted = result.rowcount if result.rowcount is not None and result.rowcount >= 0 else 0
    if inserted:
        await _cache_invalidate(user_id)
        logger.info("Seeded %d capability defaults for user %s (role=%s)", inserted, user_id, role)

    return inserted


async def get_user_capabilities(
    user_id: str,
    session: AsyncSession,
) -> set[str]:
    """
    Return the set of active, unexpired module_names for a user.
    Reads from Redis cache first; falls back to DB.

    Time-limited grants are not cached: a fixed-TTL cache entry would otherwise
    keep granting access after expires_at passes. Once every active row is
    permanent (or every time-limited row has expired), the stable set may be
    cached normally.
    """
    cached = await _cache_get(user_id)
    if cached is not None:
        return cached

    from app.models.models import UserCapability

    now = utc_now()
    result = await session.execute(
        select(UserCapability.module_name, UserCapability.expires_at).where(
            UserCapability.user_id == user_id,
            UserCapability.is_active,
            or_(
                UserCapability.expires_at.is_(None),
                UserCapability.expires_at > now,
            ),
        )
    )
    rows = result.fetchall()
    modules = {row[0] for row in rows}

    if not any(row[1] is not None for row in rows):
        await _cache_set(user_id, modules)
    return modules


async def can_load_module(
    user_id: str,
    module_name: str,
    session: AsyncSession,
) -> bool:
    """
    Return True if the user has the given module active.
    Fast path: Redis cache hit. Slow path: DB query + cache fill.
    """
    capabilities = await get_user_capabilities(user_id, session)
    return module_name in capabilities


async def grant_capability(
    user_id: str,
    module_name: str,
    session: AsyncSession,
    granted_by: str | None = None,
    source: str = "admin_grant",
    *,
    expires_at: datetime | None = None,
) -> None:
    """
    Grant a capability to a user. Upserts the row (inserts or re-activates).
    Invalidates the Redis cache.

    Expiry semantics are explicit on every grant:
    - ``expires_at=None`` (the default) means a permanent grant. Regranting
      without an expiry clears any prior time limit, even if that limit had
      already passed.
    - ``expires_at=<datetime>`` means a time-limited grant. Regranting with an
      expiry replaces the prior expiry, and the row stops granting access once
      that replacement expiry passes. Naive datetimes are treated as UTC,
      matching ``DateTimeTZ`` storage semantics.
    """
    from app.models.models import UserCapability

    normalized_expires_at = to_utc(expires_at) if expires_at is not None else None
    now = utc_now()
    values = {
        "user_id": user_id,
        "module_name": module_name,
        "is_active": True,
        "source": source,
        "granted_by": granted_by,
        "granted_at": now,
        "updated_at": now,
        "expires_at": normalized_expires_at,
    }
    dialect_name = session.bind.dialect.name if session.bind is not None else ""
    insert = _dialect_insert(dialect_name)
    stmt = insert(UserCapability.__table__).values(values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id", "module_name"],
        set_={
            "is_active": True,
            "source": source,
            "granted_by": granted_by,
            "updated_at": now,
            "expires_at": normalized_expires_at,
        },
    )

    await session.execute(stmt)
    await session.commit()
    await _cache_invalidate(user_id)
    logger.info("Capability granted: user=%s module=%s source=%s by=%s", user_id, module_name, source, granted_by)


async def revoke_capability(
    user_id: str,
    module_name: str,
    session: AsyncSession,
    revoked_by: str | None = None,
) -> None:
    """
    Revoke a capability from a user. Sets is_active=False (keeps audit trail).
    Invalidates the Redis cache.
    """
    from app.models.models import UserCapability

    result = await session.execute(
        select(UserCapability).where(
            UserCapability.user_id == user_id,
            UserCapability.module_name == module_name,
        )
    )
    caps = list(result.scalars().all())

    if caps:
        revoked_at = utc_now()
        for cap in caps:
            cap.is_active = False
            cap.updated_at = revoked_at
        await session.commit()
        await _cache_invalidate(user_id)
        logger.info("Capability revoked: user=%s module=%s by=%s", user_id, module_name, revoked_by)


# =============================================================================
# Gate — FastAPI Dependency Factory
# =============================================================================


def require_capability(module_name: str) -> Callable:
    """
    FastAPI dependency factory. Returns a dependency that enforces capability
    access for a specific module.

    Usage in a router:
        from app.core.capabilities import require_capability

        @router.get("/something", dependencies=[Depends(require_capability("app.modules.case_builder.router"))])
        async def my_endpoint(): ...

    Or as a router-level dependency:
        router = APIRouter(dependencies=[Depends(require_capability("app.modules.fems.router"))])

    Rules:
    - Identity resolves through the same credential sources as get_current_user:
      server-side session cookie, Bearer session id, X-Session-Id header, then
      the HMAC-signed semptify_uid cookie.
    - Anonymous requests still pass here so public-information endpoints remain
      open and endpoints with their own auth dependency can reject downstream.
    - Capability rows are keyed to the authenticated principal, not an
      impersonated acting-as target; resource ownership stays downstream.
    - Admin role always passes — admins have __all__.
    - Authenticated non-admin users fail closed when the module is not active,
      including when they have no rows yet or every row is inactive. First-login
      provisioning is the OAuth/default-seeding path, not a gate bypass.
    - If the capability row exists and is_active=False, returns 403.
    """

    async def _gate(
        request: Request,
        db: AsyncSession = Depends(_get_db),
    ) -> None:
        # Import inside the gate: security re-exports require_capability for
        # backwards compatibility, so a module-level import would be circular.
        from app.core.security import resolve_request_identity, security_bearer

        credentials = await security_bearer(request)
        user = resolve_request_identity(
            request,
            semptify_session=request.cookies.get("semptify_session"),
            semptify_uid=request.cookies.get("semptify_uid"),
            semptify_idle=request.cookies.get("semptify_idle"),
            credentials=credentials,
        )
        if user is None:
            return  # No authenticated identity — let auth dependency handle it downstream

        user_id = user.user_id

        # Admin bypass — admins have __all__
        if user.role.value == "admin":
            return

        # Check overlay first — overlay grants always win
        overlay = await _overlay_get(user_id)
        if overlay and module_name in overlay:
            return

        capabilities = await get_user_capabilities(user_id, db)

        if module_name not in capabilities:
            logger.warning("Capability gate blocked: user=%s module=%s", user_id[:6], module_name)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "capability_required",
                    "module": module_name,
                    "message": "This feature is not available for your account.",
                },
            )

    return _gate


async def _get_db():
    """Thin wrapper so the gate can import get_db without circular imports."""
    from app.core.database import get_db

    async for session in get_db():
        yield session


# =============================================================================
# Overlay — Dev Node / Admin Hot-Swap Session Grants
# =============================================================================
#
# An overlay is a temporary set of extra modules attached to a user's session
# by an admin. It does NOT touch user_capabilities — it lives only in Redis.
# Stripped automatically when the session ends or the admin detaches it.
#
# Rules:
# - Overlay is ADD-ONLY. You cannot use it to remove a user's real capabilities.
# - Only admins can attach an overlay.
# - Overlay key expires with the Redis TTL (1 hour by default).
# =============================================================================

_OVERLAY_TTL = 3600  # 1 hour
_OVERLAY_PREFIX = "overlay:"


def _overlay_key(user_id: str) -> str:
    return f"{_OVERLAY_PREFIX}{user_id}"


async def _overlay_get(user_id: str) -> set[str] | None:
    """Read active overlay modules for a user. Returns None if no overlay."""
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        if redis is None:
            return None
        raw = await redis.smembers(_overlay_key(user_id))
        if raw:
            return {v.decode() if isinstance(v, bytes) else v for v in raw}
        return None
    except Exception as exc:
        logger.debug("Overlay read skipped: %s", exc)
        return None


async def attach_overlay(
    target_user_id: str,
    module_names: list[str],
    attached_by: str,
) -> None:
    """
    Admin attaches an overlay to a user's session.
    Grants temporary access to the listed modules without modifying user_capabilities.
    """
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        if redis is None:
            raise RuntimeError("Redis unavailable — overlay requires Redis")
        key = _overlay_key(target_user_id)
        if module_names:
            await redis.sadd(key, *module_names)
            await redis.expire(key, _OVERLAY_TTL)
        logger.info("Overlay attached: target=%s modules=%s by=%s", target_user_id[:6], module_names, attached_by[:6])
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Failed to attach overlay: {exc}") from exc


async def detach_overlay(
    target_user_id: str,
    detached_by: str,
) -> None:
    """
    Admin removes the overlay from a user's session.
    The user immediately loses the temporary modules.

    Raises RuntimeError when Redis cannot confirm the delete. Returning success
    in that case would be dishonest: the overlay key could become visible again
    when Redis recovers and silently re-grant temporary modules.
    """
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
    except Exception as exc:
        raise RuntimeError(f"Failed to detach overlay: {exc}") from exc

    if redis is None:
        raise RuntimeError("Redis unavailable — overlay detach cannot be confirmed")

    try:
        await redis.delete(_overlay_key(target_user_id))
        logger.info("Overlay detached: target=%s by=%s", target_user_id[:6], detached_by[:6])
    except Exception as exc:
        raise RuntimeError(f"Failed to detach overlay: {exc}") from exc


async def get_overlay_modules(target_user_id: str) -> list[str]:
    """Return the current overlay module list for a user (empty list if none)."""
    modules = await _overlay_get(target_user_id)
    return sorted(modules) if modules else []
