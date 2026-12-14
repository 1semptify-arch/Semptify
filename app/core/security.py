"""
Semptify 5.0 - Security Module
Storage-based authentication: Access to cloud storage = Identity

Core Principle:
- User authenticates with their cloud storage (Google Drive, Dropbox, OneDrive)
- Encrypted auth token stored in their storage (.semptify/auth_token.enc)
- If they can access their storage and we can decrypt the token, they're authenticated
- No passwords, no email verification, no traditional sign-up/sign-in

Additional Features (Flask Parity):
- Anonymous user tokens (12-digit digits-only tokens)
- Breakglass emergency admin access
- Event logging to logs/events.log
- Prometheus-compatible metrics
"""

import hashlib
import html
import json
import logging
import os
import re
import secrets
import string
import time
from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import Cookie, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings
from app.core.log_redaction import safe_exception_log_details
from app.core.user_context import (
    StorageProvider,
    StoredSession,
    UserContext,
    UserRole,
)
from app.core.utc import utc_now

try:
    from sqlalchemy import delete, select
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.models import FunctionAccessToken, UserRelationship

    SQLALCHEMY_AVAILABLE = True
except ImportError:
    SQLALCHEMY_AVAILABLE = False


# =============================================================================
# Logging Setup
# =============================================================================

logger = logging.getLogger("semptify.security")

# Data-sensitivity tiers are ordered from least to most sensitive. Professional
# roles can handle court evidence, while tenants are limited to their own T2
# data; route-level user_id filters remain responsible for resource scoping.
_TIER_ORDER = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}
ROLE_MAX_TIER: dict[UserRole, str] = {
    UserRole.ADMIN: "T3",
    UserRole.ADVOCATE: "T3",
    UserRole.MANAGER: "T3",
    UserRole.LEGAL: "T3",
    UserRole.JUDGE: "T3",
    UserRole.TENANT: "T2",
    UserRole.USER: "T2",
}


# =============================================================================
# Metrics (Prometheus-compatible)
# =============================================================================

_metrics: dict[str, int] = {
    "requests_total": 0,
    "admin_requests_total": 0,
    "admin_actions_total": 0,
    "errors_total": 0,
    "releases_total": 0,
    "rate_limited_total": 0,
    "breakglass_used_total": 0,
    "token_rotations_total": 0,
    "user_registrations_total": 0,
}

_latencies: list[float] = []
_startup_time: float = time.time()


def incr_metric(name: str, delta: int = 1) -> None:
    """Increment a counter metric."""
    if name in _metrics:
        _metrics[name] += delta


def record_request_latency(latency_ms: float) -> None:
    """Record request latency for percentile calculations."""
    _latencies.append(latency_ms)
    # Keep last 1000 samples
    if len(_latencies) > 1000:
        _latencies.pop(0)


def get_metrics() -> dict:
    """Get all metrics for /metrics endpoint."""
    uptime = time.time() - _startup_time

    # Calculate latency percentiles
    latency_stats = {}
    if _latencies:
        sorted_lat = sorted(_latencies)
        n = len(sorted_lat)
        latency_stats = {
            "p50_ms": sorted_lat[int(n * 0.50)] if n > 0 else 0,
            "p95_ms": sorted_lat[int(n * 0.95)] if n >= 20 else 0,
            "p99_ms": sorted_lat[int(n * 0.99)] if n >= 100 else 0,
            "mean_ms": sum(sorted_lat) / n if n > 0 else 0,
            "max_ms": max(sorted_lat) if n > 0 else 0,
        }

    return {
        **_metrics,
        "uptime_seconds": uptime,
        "latency": latency_stats,
    }


# =============================================================================
# Event Logging (JSON events to logs/events.log)
# =============================================================================

_events_log_path: Path | None = None


def _get_events_log_path() -> Path:
    """Get or initialize events log path."""
    global _events_log_path
    if _events_log_path is None:
        logs_dir = Path("logs")
        logs_dir.mkdir(exist_ok=True)
        _events_log_path = logs_dir / "events.log"
    return _events_log_path


def log_event(event_type: str, details: dict | None = None) -> None:
    """
    Log a structured JSON event to events.log.

    Args:
        event_type: Type of event (e.g., "admin_login", "rate_limited", "breakglass_used")
        details: Additional event details
    """
    try:
        event = {
            "ts": utc_now().isoformat().replace("+00:00", "Z"),
            "type": event_type,
            "details": details or {},
        }

        log_path = _get_events_log_path()
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

        logger.debug(f"Event logged: {event_type}")
    except Exception as e:
        logger.error(f"Failed to log event {event_type}: {e}")


# =============================================================================
# Anonymous User Tokens (Flask Parity)
# =============================================================================


class UserTokenStore:
    """
    Manages anonymous user tokens stored in security/users.json.
    These are 12-digit numeric tokens for vault access.
    """

    def __init__(self, security_dir: str = "security"):
        self.security_dir = Path(security_dir)
        self.security_dir.mkdir(exist_ok=True)
        self.users_file = self.security_dir / "users.json"
        self._ensure_file()

    def _ensure_file(self):
        """Create users file if it doesn't exist."""
        if not self.users_file.exists():
            self._atomic_write({})

    def _atomic_write(self, data: dict):
        """Write JSON atomically (temp file + rename)."""
        temp_path = self.users_file.with_suffix(".tmp")
        with temp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        temp_path.replace(self.users_file)

    def _read_json(self) -> dict:
        """Read JSON file safely."""
        try:
            with self.users_file.open(encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError):
            return {}

    def generate_user_token(self) -> str:
        """Generate a 12-digit numeric token."""
        return "".join(secrets.choice(string.digits) for _ in range(12))

    def save_user_token(self, token: str | None = None) -> tuple[str, str]:
        """
        Generate and save a new user token.
        Returns: (token, user_id)
        """
        if token is None:
            token = self.generate_user_token()

        token_hash = hash_token(token)
        user_id = f"user_{secrets.token_hex(8)}"

        users = self._read_json()
        users[user_id] = {
            "hash": token_hash,
            "created": utc_now().isoformat().replace("+00:00", "Z"),
            "type": "vault_user",
        }
        self._atomic_write(users)

        incr_metric("user_registrations_total")
        log_event("user_registered", {"user_id": user_id})
        return token, user_id

    def validate_user_token(self, token: str) -> str | None:
        """
        Validate a user token.
        Returns user_id if valid, None otherwise.
        """
        if not token:
            return None

        token_hash = hash_token(token)
        users = self._read_json()

        for user_id, user_data in users.items():
            if user_data.get("hash") == token_hash:
                return user_id

        return None


_user_token_store: UserTokenStore | None = None


def get_user_token_store() -> UserTokenStore:
    """Get or create user token store singleton."""
    global _user_token_store
    if _user_token_store is None:
        _user_token_store = UserTokenStore()
    return _user_token_store


def validate_user_token(token: str | None) -> str | None:
    """Convenience function: validate user token and return user_id."""
    if not token:
        return None
    store = get_user_token_store()
    return store.validate_user_token(token)


def save_user_token() -> tuple[str, str]:
    """Convenience function: generate and save a new user token."""
    store = get_user_token_store()
    return store.save_user_token()


# =============================================================================
# Breakglass Emergency Admin Access (Flask Parity)
# =============================================================================


def is_breakglass_active() -> bool:
    """Check if breakglass flag file exists."""
    return Path("security/breakglass.flag").exists()


def consume_breakglass() -> None:
    """Remove breakglass flag (one-time use)."""
    flag_path = Path("security/breakglass.flag")
    if flag_path.exists():
        flag_path.unlink()
        incr_metric("breakglass_used_total")
        log_event("breakglass_consumed")


# =============================================================================
# Session Store (Redis-backed, in-memory fallback for dev)
# =============================================================================

_REDIS_SESSION_PREFIX = "semptify:session:"
_REDIS_CLIENT = None


def _get_redis():
    global _REDIS_CLIENT
    if _REDIS_CLIENT is not None:
        return _REDIS_CLIENT
    try:
        import os as _os

        import redis as _redis

        url = _os.getenv("REDIS_URL", "")
        if not url:
            return None
        _REDIS_CLIENT = _redis.from_url(url, decode_responses=True, socket_connect_timeout=2)
        _REDIS_CLIENT.ping()
        logger.info("Redis session store connected: %s", url.split("@")[-1])
        return _REDIS_CLIENT
    except Exception as _e:
        logger.warning("Redis unavailable - using in-memory session store: %s", _e)
        return None


def _session_to_dict(session: "StoredSession") -> dict:
    d = session.__dict__.copy()
    for key in ("created_at", "expires_at", "last_seen"):
        if key in d and d[key] is not None:
            d[key] = d[key].isoformat()
    return d


def _session_from_dict(data: dict) -> "StoredSession":
    for key in ("created_at", "expires_at", "last_seen"):
        if key in data and data[key] is not None:
            data[key] = datetime.fromisoformat(data[key])
    return StoredSession(**data)


# In-memory fallback (used when Redis is not configured)
ACTIVE_SESSIONS: dict[str, StoredSession] = {}


def _store_session(session_id: str, session: "StoredSession") -> None:
    r = _get_redis()
    if r:
        try:
            ttl = None
            if session.expires_at:
                ttl = int((session.expires_at - utc_now()).total_seconds())
            payload = json.dumps(_session_to_dict(session))
            key = _REDIS_SESSION_PREFIX + session_id
            if ttl and ttl > 0:
                r.setex(key, ttl, payload)
            else:
                r.set(key, payload)
            return
        except Exception as _e:
            logger.warning("Redis session write failed, falling back to memory: %s", _e)
    ACTIVE_SESSIONS[session_id] = session


def _load_session(session_id: str) -> Optional["StoredSession"]:
    r = _get_redis()
    if r:
        try:
            raw = r.get(_REDIS_SESSION_PREFIX + session_id)
            if raw:
                return _session_from_dict(json.loads(raw))
            return None
        except Exception as _e:
            logger.warning("Redis session read failed, falling back to memory: %s", _e)
    return ACTIVE_SESSIONS.get(session_id)


def _delete_session(session_id: str) -> bool:
    r = _get_redis()
    if r:
        try:
            deleted = r.delete(_REDIS_SESSION_PREFIX + session_id)
            return bool(deleted)
        except Exception as _e:
            logger.warning("Redis session delete failed, falling back to memory: %s", _e)
    if session_id in ACTIVE_SESSIONS:
        del ACTIVE_SESSIONS[session_id]
        return True
    return False


# Short-lived function access tokens (used for overlay/function vault access checks).
# State lives in the database so issuance, verification, refresh, and revocation
# are consistent across multiple app instances. Raw bearer tokens are never
# persisted; only their SHA-256 hashes are stored.
FUNCTION_TOKEN_DEFAULT_TTL_SECONDS = 300
FUNCTION_TOKEN_REVERIFY_SECONDS = 120


def _require_function_token_store() -> None:
    if not SQLALCHEMY_AVAILABLE:
        raise RuntimeError("SQLAlchemy is required for function access token storage")


def _function_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _json_safe_context_value(value):
    if isinstance(value, dict):
        return {str(key): _json_safe_context_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe_context_value(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "value") and hasattr(value, "name"):
        return value.value
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _json_safe_context(context: dict | None) -> dict:
    if not context:
        return {}
    return {str(key): _json_safe_context_value(value) for key, value in context.items()}


def _function_token_db(db: AsyncSession | None = None):
    if db is not None:
        return nullcontext(db)

    from app.core.database import get_db_session

    return get_db_session()


async def _purge_expired_function_tokens(db) -> None:
    now = utc_now()
    await db.execute(delete(FunctionAccessToken).where(FunctionAccessToken.expires_at <= now))


async def issue_function_access_token(
    user_id: str,
    ttl_seconds: int = FUNCTION_TOKEN_DEFAULT_TTL_SECONDS,
    context: dict | None = None,
    db: AsyncSession | None = None,
) -> dict:
    """Create a durable short-lived function token tied to a user session context."""
    _require_function_token_store()

    now = utc_now()
    expires_at = now + timedelta(seconds=max(30, ttl_seconds))
    token = secrets.token_urlsafe(32)
    token_hash = _function_token_hash(token)

    async with _function_token_db(db) as token_db:
        await _purge_expired_function_tokens(token_db)
        token_db.add(
            FunctionAccessToken(
                token_hash=token_hash,
                user_id=user_id,
                issued_at=now,
                expires_at=expires_at,
                last_verified_at=now,
                context=_json_safe_context(context),
                revoked_at=None,
            )
        )
        await token_db.commit()

    return {
        "token": token,
        "expires_at": expires_at.isoformat(),
        "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
    }


async def verify_function_access_token(
    user_id: str,
    token: str,
    refresh: bool = False,
    refresh_ttl_seconds: int = FUNCTION_TOKEN_DEFAULT_TTL_SECONDS,
    db: AsyncSession | None = None,
) -> dict:
    """Validate durable token ownership/expiry and optionally refresh its validity window."""
    _require_function_token_store()

    token_hash = _function_token_hash(token)
    now = utc_now()

    async with _function_token_db(db) as token_db:
        token_row = await token_db.get(FunctionAccessToken, token_hash)

        if token_row and token_row.revoked_at is not None and token_row.expires_at > now:
            return {
                "valid": False,
                "reason": "token_revoked",
                "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
            }

        if not token_row:
            return {
                "valid": False,
                "reason": "token_missing_or_expired",
                "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
            }

        if token_row.user_id != user_id:
            return {
                "valid": False,
                "reason": "token_user_mismatch",
                "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
            }

        if token_row.expires_at <= now:
            await token_db.delete(token_row)
            await token_db.commit()
            return {
                "valid": False,
                "reason": "token_expired",
                "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
            }

        token_row.last_verified_at = now
        if refresh:
            token_row.expires_at = now + timedelta(seconds=max(30, refresh_ttl_seconds))
        await token_db.commit()

        return {
            "valid": True,
            "user_id": user_id,
            "expires_at": token_row.expires_at.isoformat(),
            "issued_at": token_row.issued_at.isoformat(),
            "last_verified_at": token_row.last_verified_at.isoformat(),
            "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
            "context": token_row.context or {},
        }


async def verify_function_token_for_operation(
    user_id: str,
    token: str,
    action: str,
    document_id: str | None = None,
    refresh: bool = False,
    refresh_ttl_seconds: int = FUNCTION_TOKEN_DEFAULT_TTL_SECONDS,
    db: AsyncSession | None = None,
) -> dict:
    """Validate token and enforce optional scope/document constraints from token context."""
    base = await verify_function_access_token(
        user_id,
        token,
        refresh=refresh,
        refresh_ttl_seconds=refresh_ttl_seconds,
        db=db,
    )
    if not base.get("valid"):
        return base

    context = base.get("context") or {}
    scopes = context.get("scopes")
    if not scopes:
        scopes = ["overlay:read", "overlay:write"]
    if isinstance(scopes, str):
        scopes = [scopes]

    if "*" not in scopes and action not in scopes:
        return {
            "valid": False,
            "reason": "token_scope_denied",
            "required_action": action,
            "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
        }

    allowed_documents = context.get("document_ids")
    if allowed_documents is None and context.get("document_id"):
        allowed_documents = [context.get("document_id")]
    if isinstance(allowed_documents, str):
        allowed_documents = [allowed_documents]

    if document_id and allowed_documents and "*" not in allowed_documents and document_id not in allowed_documents:
        return {
            "valid": False,
            "reason": "token_document_denied",
            "required_document": document_id,
            "reverify_in_seconds": FUNCTION_TOKEN_REVERIFY_SECONDS,
        }

    base["authorized_action"] = action
    if document_id:
        base["authorized_document"] = document_id
    return base


async def get_function_token_user_id(token: str, db: AsyncSession | None = None) -> str | None:
    """
    Resolve the user_id stored inside a function access token.

    Used by header-only Bearer auth flows where no cookie is present.
    Returns None if the token is missing, expired, or revoked.
    """
    _require_function_token_store()

    async with _function_token_db(db) as token_db:
        token_row = await token_db.get(FunctionAccessToken, _function_token_hash(token))

    if token_row is None or token_row.revoked_at is not None:
        return None
    if token_row.expires_at <= utc_now():
        return None
    return token_row.user_id


async def invalidate_function_access_tokens(user_id: str, db: AsyncSession | None = None) -> int:
    """Invalidate all durable function tokens for a user (logout/disconnect/role switch)."""
    _require_function_token_store()

    now = utc_now()
    async with _function_token_db(db) as token_db:
        await _purge_expired_function_tokens(token_db)
        result = await token_db.execute(
            select(FunctionAccessToken).where(
                FunctionAccessToken.user_id == user_id,
                FunctionAccessToken.revoked_at.is_(None),
                FunctionAccessToken.expires_at > now,
            )
        )
        rows = list(result.scalars())
        for token_row in rows:
            token_row.revoked_at = now
        await token_db.commit()
        return len(rows)


def get_session(session_id: str) -> StoredSession | None:
    """Get session by ID."""
    session = _load_session(session_id)
    if not session:
        return None

    # Check expiry (belt-and-suspenders: Redis TTL handles it, but check locally too)
    if session.expires_at and session.expires_at < utc_now():
        _delete_session(session_id)
        return None

    return session


def update_session_role(session_id: str, role: str) -> StoredSession | None:
    """Update the role for an existing session."""
    session = _load_session(session_id)
    if session:
        session.role = role
        _store_session(session_id, session)
        return session
    return None


def update_session_impersonation(
    session_id: str,
    acting_as: str | None,
    acting_as_role: str | None,
) -> StoredSession | None:
    """Set or clear the acting_as impersonation state on a session."""
    session = _load_session(session_id)
    if session:
        session.acting_as = acting_as
        session.acting_as_role = acting_as_role
        _store_session(session_id, session)
        return session
    return None


def update_session_token(session_id: str, access_token: str) -> StoredSession | None:
    """Update the access token for an existing session."""
    session = _load_session(session_id)
    if session:
        session.access_token = access_token
        _store_session(session_id, session)
        return session
    return None


def invalidate_session(session_id: str) -> bool:
    """Invalidate/logout a session."""
    return _delete_session(session_id)


# =============================================================================
# User ID Extraction (FastAPI Dependencies)
# =============================================================================


def get_client_ip_from_request(request: Request) -> str | None:
    """
    Extract the real client IP address from a request.

    Checks X-Forwarded-For first (set by Cloudflare and other proxies),
    then CF-Connecting-IP (Cloudflare specific), then falls back to the
    direct connection IP from request.client.

    Used by vault upload auto-registration to record IP in the custody chain.
    Returns None if IP cannot be determined (e.g. in tests or serverless).
    """
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()

    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()

    if request.client and request.client.host:
        return request.client.host

    return None


# =============================================================================
# User ID Generation
# =============================================================================


def derive_user_id(provider: str, storage_user_id: str) -> str:
    """
    Derive a stable internal user ID from storage identity.

    This is deterministic - same provider + storage_user_id always gets same internal ID.
    The user ID does NOT encode role or provider - those are in the session.
    """
    combined = f"{provider}:{storage_user_id}"
    return hashlib.sha256(combined.encode()).hexdigest()[:24]


# =============================================================================
# Token Generation & Hashing
# =============================================================================


def generate_token() -> str:
    """Generate a secure token (hex string)."""
    return secrets.token_hex(32)


def hash_token(token: str) -> str:
    """SHA-256 hash a token for secure storage."""
    return hashlib.sha256(token.encode()).hexdigest()


# =============================================================================
# Admin Token Storage
# =============================================================================


class AdminTokenStore:
    """
    Manages admin token storage in JSON files.
    Admin access is separate from user storage-based auth.
    Supports breakglass emergency access.
    """

    def __init__(self, security_dir: str = "security"):
        self.security_dir = Path(security_dir)
        self.security_dir.mkdir(exist_ok=True)
        self.admin_file = self.security_dir / "admin_tokens.json"
        self._ensure_files()

    def _ensure_files(self):
        """Create token files if they don't exist."""
        if not self.admin_file.exists():
            self._atomic_write(self.admin_file, [])

    def _atomic_write(self, path: Path, data: dict | list):
        """Write JSON atomically (temp file + rename)."""
        temp_path = path.with_suffix(".tmp")
        with temp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        temp_path.replace(path)

    def _read_json(self, path: Path) -> dict | list:
        """Read JSON file safely."""
        try:
            with path.open(encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError):
            return []

    def validate_admin_token(self, token: str) -> dict | None:
        """
        Validate an admin token.

        Priority:
        1. MASTER_KEY env var -> returns {"id": "master_admin"}
        2. Breakglass flag + token with breakglass:true -> returns {"id": "breakglass_<id>"}
        3. ADMIN_TOKEN env var (legacy) -> returns {"id": "env_admin"}
        4. admin_tokens.json lookup -> returns token data
        """
        # 1. Check MASTER_KEY
        master_key = os.getenv("MASTER_KEY")
        if master_key and token == master_key:
            log_event("admin_auth", {"method": "master_key"})
            incr_metric("admin_requests_total")
            return {"id": "master_admin", "method": "master_key"}

        token_hash = hash_token(token)
        admins = self._read_json(self.admin_file)

        # 2. Check breakglass
        if is_breakglass_active():
            if isinstance(admins, list):
                for admin in admins:
                    if admin.get("hash") == token_hash and admin.get("breakglass"):
                        consume_breakglass()
                        log_event("admin_auth", {"method": "breakglass", "id": admin.get("id")})
                        incr_metric("admin_requests_total")
                        return {"id": f"breakglass_{admin.get('id')}", "method": "breakglass"}
            elif isinstance(admins, dict):
                for admin_id, admin_data in admins.items():
                    if admin_data.get("hash") == token_hash and admin_data.get("breakglass"):
                        consume_breakglass()
                        log_event("admin_auth", {"method": "breakglass", "id": admin_id})
                        incr_metric("admin_requests_total")
                        return {"id": f"breakglass_{admin_id}", "method": "breakglass"}

        # 3. Check ADMIN_TOKEN env var (legacy)
        env_admin_token = os.getenv("ADMIN_TOKEN")
        if env_admin_token and token == env_admin_token:
            log_event("admin_auth", {"method": "env_var"})
            incr_metric("admin_requests_total")
            return {"id": "env_admin", "method": "env_var"}

        # 4. Check admin_tokens.json
        if isinstance(admins, list):
            for admin in admins:
                if admin.get("hash") == token_hash:
                    log_event("admin_auth", {"method": "token_file", "id": admin.get("id")})
                    incr_metric("admin_requests_total")
                    return admin
        elif isinstance(admins, dict):
            for admin_id, admin_data in admins.items():
                if admin_data.get("hash") == token_hash:
                    log_event("admin_auth", {"method": "token_file", "id": admin_id})
                    incr_metric("admin_requests_total")
                    return {"id": admin_id, **admin_data}

        return None


_admin_token_store: AdminTokenStore | None = None


def get_admin_token_store() -> AdminTokenStore:
    """Get or create the admin token store singleton."""
    global _admin_token_store
    if _admin_token_store is None:
        _admin_token_store = AdminTokenStore()
    return _admin_token_store


# =============================================================================
# Rate Limiting
# =============================================================================


class RateLimiter:
    """In-memory sliding window rate limiter."""

    def __init__(self):
        self._requests: dict[str, list[float]] = defaultdict(list)

    def check(
        self,
        key: str,
        window_seconds: int = 60,
        max_requests: int = 100,
    ) -> tuple[bool, int | None]:
        """
        Check if request is allowed.
        Returns: (allowed: bool, retry_after: Optional[int])
        """
        now = time.time()
        window_start = now - window_seconds

        self._requests[key] = [ts for ts in self._requests[key] if ts > window_start]

        if len(self._requests[key]) >= max_requests:
            oldest_in_window = min(self._requests[key])
            retry_after = int(oldest_in_window + window_seconds - now) + 1
            return False, retry_after

        self._requests[key].append(now)
        return True, None


_rate_limiter: RateLimiter | None = None


def get_rate_limiter() -> RateLimiter:
    """Get or create rate limiter singleton."""
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = RateLimiter()
    return _rate_limiter


# =============================================================================
# Request Token Extraction (Flask Parity)
# =============================================================================


def get_token_from_request(request: Request) -> str | None:
    """
    Extract user token from request (multiple sources).

    Priority:
    1. X-User-Token header
    2. user_token query parameter
    3. token query parameter
    4. Form field user_token (for POST requests)
    """
    # Header
    token = request.headers.get("X-User-Token")
    if token:
        return token

    # Query params
    token = request.query_params.get("user_token")
    if token:
        return token

    token = request.query_params.get("token")
    if token:
        return token

    # Note: Form data extraction requires async, so handled in route
    return None


# =============================================================================
# Input Sanitization
# =============================================================================

# Dangerous patterns for path traversal and injection
_PATH_TRAVERSAL_PATTERN = re.compile(r"\.\.[\\/]|[\\/]\.\.|\.\./|/\.\.")
_SCRIPT_TAG_PATTERN = re.compile(r"<\s*script", re.IGNORECASE)
_SQL_INJECTION_PATTERNS = [
    re.compile(r";\s*(DROP|DELETE|INSERT|UPDATE|ALTER|CREATE)\s", re.IGNORECASE),
    re.compile(r"'\s*OR\s+'?1'?\s*=\s*'?1'?", re.IGNORECASE),
    re.compile(r"UNION\s+SELECT", re.IGNORECASE),
]


def sanitize_html(text: str) -> str:
    """
    Sanitize text for safe HTML display.
    Escapes HTML special characters to prevent XSS.
    """
    if not text:
        return ""
    return html.escape(str(text))


def sanitize_filename(filename: str) -> str:
    """
    Sanitize a filename to prevent path traversal attacks.
    Removes path separators and dangerous characters.
    """
    if not filename:
        return ""

    # Remove path components
    filename = str(filename)
    filename = filename.replace("\\", "/")
    filename = filename.split("/")[-1]  # Take only the filename part

    # Remove null bytes and control characters
    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename)

    # Remove dangerous characters
    filename = re.sub(r'[<>:"|?*]', "", filename)

    # Limit length
    if len(filename) > 255:
        filename = filename[:255]

    return filename


def check_path_traversal(path: str) -> bool:
    """
    Check if a path contains path traversal attempts.
    Returns True if path is SAFE, False if suspicious.
    """
    if not path:
        return True
    return not _PATH_TRAVERSAL_PATTERN.search(str(path))


def sanitize_user_input(text: str, max_length: int = 10000) -> str:
    """
    General purpose input sanitization.
    - Escapes HTML
    - Truncates to max length
    - Removes null bytes
    """
    if not text:
        return ""

    text = str(text)

    # Remove null bytes
    text = text.replace("\x00", "")

    # Truncate
    if len(text) > max_length:
        text = text[:max_length]

    # Escape HTML
    text = html.escape(text)

    return text


def check_sql_injection(text: str) -> bool:
    """
    Check for common SQL injection patterns.
    Returns True if text is SAFE, False if suspicious.

    Note: This is a basic check - always use parameterized queries!
    """
    if not text:
        return True

    text = str(text)
    for pattern in _SQL_INJECTION_PATTERNS:
        if pattern.search(text):
            logger.warning("Potential SQL injection detected: %s...", text[:50])
            return False

    return True


def check_xss(text: str) -> bool:
    """
    Check for XSS attempts.
    Returns True if text is SAFE, False if suspicious.
    """
    if not text:
        return True

    text = str(text)
    if _SCRIPT_TAG_PATTERN.search(text):
        logger.warning("Potential XSS detected: %s...", text[:50])
        return False

    # Check for javascript: URLs
    if re.search(r"javascript\s*:", text, re.IGNORECASE):
        logger.warning("Potential XSS (javascript:) detected: %s...", text[:50])
        return False

    # Check for event handlers
    if re.search(r"on\w+\s*=", text, re.IGNORECASE):
        logger.warning("Potential XSS (event handler) detected: %s...", text[:50])
        return False

    return True


def get_admin_token_from_request(request: Request) -> str | None:
    """
    Extract admin token from request.

    Priority:
    1. X-Admin-Token header
    2. Authorization: Bearer <token>
    3. admin_token query parameter
    4. token query parameter
    """
    # Header
    token = request.headers.get("X-Admin-Token")
    if token:
        return token

    # Authorization header
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:]

    # Query params
    token = request.query_params.get("admin_token")
    if token:
        return token

    token = request.query_params.get("token")
    if token:
        return token

    return None


# =============================================================================
# FastAPI Dependencies
# =============================================================================

security_bearer = HTTPBearer(auto_error=False)


def _idle_gate(request: Request, semptify_idle: str | None, user_id: str, role_value: str | None) -> str:
    """
    G10.8 idle-timeout gate for get_current_user.

    Verifies the signed semptify_idle marker against the role's idle window
    (~30 min legal/professional, ~60 min tenant — see app.core.session_idle)
    and returns the verdict: "ok" | "missing" | "expired" | "invalid".

    On "ok"/"missing" the request is flagged for a marker refresh, relayed to
    the outgoing response by IdleActivityMiddleware (sliding window).
    "expired"/"invalid" → caller treats the request as unauthenticated
    (clean reconnect, same as a missing session).
    """
    from app.core.session_idle import idle_timeout_for_role, request_idle_refresh, verify_idle_marker

    verdict = verify_idle_marker(semptify_idle, user_id, idle_timeout_for_role(role_value))
    if verdict in ("ok", "missing"):
        request_idle_refresh(request, user_id)
    else:
        logger.info(
            "Idle session timeout: user=%s*** role=%s verdict=%s",
            (user_id or "")[:6],
            role_value,
            verdict,
        )
    return verdict


def resolve_request_identity(
    request: Request,
    semptify_session: str | None = None,
    semptify_uid: str | None = None,
    semptify_idle: str | None = None,
    credentials: HTTPAuthorizationCredentials | None = None,
) -> UserContext | None:
    """
    Resolve the authenticated identity for a request without refreshing provider tokens.

    Authentication sources (priority order):
    1. semptify_session cookie (server-side session)
    2. Authorization: Bearer <session_id>
    3. X-Session-Id header
    4. HMAC-signed semptify_uid cookie

    Stored-session sources authenticate only when the server-side session exists,
    is unexpired, and passes the idle-activity gate. The uid cookie must pass HMAC
    verification before its raw user id is used. For the uid-cookie path the
    returned context is identity-only: access_token stays empty until
    get_current_user performs the provider-token refresh/enrichment step.
    """
    session_id = None

    # Check for OAuth session first
    if semptify_session:
        session_id = semptify_session
    elif credentials:
        session_id = credentials.credentials
    else:
        session_id = request.headers.get("X-Session-Id")

    if session_id:
        session = get_session(session_id)
        if session:
            ctx = session.to_context()
            # G10.8: enforce inactivity expiry before trusting the session.
            idle_verdict = _idle_gate(request, semptify_idle, ctx.user_id, ctx.get_effective_role().value)
            if idle_verdict in ("ok", "missing"):
                return ctx
            if idle_verdict == "expired":
                # Marker verified for this user but stale → session is dead.
                invalidate_session(session_id)
            # "invalid" (foreign/tampered marker) → leave the session intact;
            # either way fall through to the semptify_uid path, whose own
            # marker check decides whether that identity may authenticate.

    # Check for welcome sequence user ID cookie
    # SECURITY: Only accept UIDs that look like valid connected users
    # Valid format: <provider><role><8-char-random> (minimum 10 chars)
    # Do NOT create fallback contexts - user must complete OAuth
    #
    # CRITICAL: The cookie is HMAC-signed (e.g. "GT7x9kM2pQ.hmac_hash").
    # We must strip the signature to get the raw user_id for token lookups.
    if semptify_uid and len(str(semptify_uid)) >= 10:
        from app.core.cookie_auth import verify_user_id

        raw_uid = verify_user_id(semptify_uid)
        if not raw_uid:
            # Signature invalid — fall through to unauthenticated
            return None

        provider_code = raw_uid[0].upper()
        role_code = raw_uid[1].upper()

        # Map provider code to StorageProvider
        provider_map = {
            "G": StorageProvider.GOOGLE_DRIVE,
            "D": StorageProvider.DROPBOX,
            "O": StorageProvider.ONEDRIVE,
        }
        role_map = {
            "A": UserRole.ADMIN,
            "M": UserRole.MANAGER,
            "U": UserRole.USER,
            "T": UserRole.TENANT,
            "V": UserRole.ADVOCATE,
            "L": UserRole.LEGAL,
        }

        provider = provider_map.get(provider_code)
        role = role_map.get(role_code)

        # Only create context if we have valid provider and role codes
        if provider and role:
            # G10.8: enforce inactivity expiry before minting the context —
            # a stale marker means the session is unauthenticated, and we skip
            # the token-refresh call entirely.
            if _idle_gate(request, semptify_idle, raw_uid, role.value) not in ("ok", "missing"):
                return None

            # Get a valid access token, refreshing silently if expired.
            # Use raw_uid (unsigned) — token manager and session DB key on raw user_id.
            #
            # ICE-CUBE TOKEN MODEL (same as storage_middleware):
            #   1. Check in-memory cache (ice cube) — fastest, no DB/provider call.
            #   2. Cache empty or melted (expired) → load refresh_token from DB (freezer)
            #      and knock on provider's door to get a new access_token.
            #   3. Provider says no → return "no-token" so yellow/red access redirects
            #      to /storage/reconnect.
            #
            # CRITICAL: This must use auto_refresh.ensure_valid_token(), NOT
            # get_session_from_db() alone. The latter returns the stored access_token
            # without checking expiry or refreshing — which causes a reconnect loop
            # after server restarts (Render free-tier spin-down) because the stored
            # token is expired and the provider rejects it with 401.
            # See: app.core.auto_refresh.ensure_valid_token()
            # Tracking: RECONNECT-LOOP-001
            real_token = None
            reconnect_reason = None
            try:
                from app.core.auto_refresh import ensure_valid_token

                _is_valid, _token_obj, _status = await ensure_valid_token(raw_uid)
                if _is_valid and _token_obj:
                    real_token = _token_obj.access_token
                else:
                    reconnect_reason = _status
            except Exception as _e:
                logger.warning(
                    "Token refresh failed for %s***: %s",
                    raw_uid[:6],
                    safe_exception_log_details(_e),
                )

            return UserContext(
                user_id=raw_uid,
                provider=provider,
                storage_user_id=raw_uid,
                access_token="",
                role=role,
            )

    # No valid cookie - user needs to connect storage
    return None


async def get_current_user(
    request: Request,
    semptify_session: str | None = Cookie(None),
    semptify_uid: str | None = Cookie(None),
    semptify_idle: str | None = Cookie(None),
    credentials: HTTPAuthorizationCredentials | None = Depends(security_bearer),
    settings: Settings = Depends(get_settings),
) -> UserContext | None:
    """
    Get current user context from session.

    Identity resolution is shared with the capability gate through
    resolve_request_identity(). This function adds the provider-token
    refresh/enrichment step required for cookie-authenticated storage access.
    """
    user = resolve_request_identity(
        request,
        semptify_session=semptify_session,
        semptify_uid=semptify_uid,
        semptify_idle=semptify_idle,
        credentials=credentials,
    )
    if user is None:
        return None

    # Stored sessions already carry their access token server-side.
    if user.session_id:
        return user

    raw_uid = user.user_id

    # Get a valid access token, refreshing silently if expired.
    # Use raw_uid (unsigned) — token manager and session DB key on raw user_id.
    #
    # ICE-CUBE TOKEN MODEL (same as storage_middleware):
    #   1. Check in-memory cache (ice cube) — fastest, no DB/provider call.
    #   2. Cache empty or melted (expired) → load refresh_token from DB (freezer)
    #      and knock on provider's door to get a new access_token.
    #   3. Provider says no → return "no-token" so yellow/red access redirects
    #      to /storage/reconnect.
    #
    # CRITICAL: This must use auto_refresh.ensure_valid_token(), NOT
    # get_session_from_db() alone. The latter returns the stored access_token
    # without checking expiry or refreshing — which causes a reconnect loop
    # after server restarts (Render free-tier spin-down) because the stored
    # token is expired and the provider rejects it with 401.
    # See: app.core.auto_refresh.ensure_valid_token()
    # Tracking: RECONNECT-LOOP-001
    real_token = None
    reconnect_reason = None
    try:
        from app.core.auto_refresh import ensure_valid_token

        _is_valid, _token_obj, _status = await ensure_valid_token(raw_uid)
        if _is_valid and _token_obj:
            real_token = _token_obj.access_token
        else:
            reconnect_reason = _status
    except Exception as _e:
        logger.warning("Token refresh failed for %s***: %s", raw_uid[:6], _e)

    user.access_token = real_token or "no-token"
    user.reconnect_reason = reconnect_reason
    return user


def is_valid_user_storage(user_id: str) -> bool:
    """
    Check if user ID represents a valid user with connected storage.

    SECURITY: System users and demo users are NOT valid for production use.
    Every user MUST connect one of the supported OAuth cloud storage providers
    (Google Drive, Dropbox, or OneDrive). Local-only identities are not supported.

    Valid user ID format: <provider><role><8-char-random>
    Example: GU7x9kM2pQ = Google Drive + User + 7x9kM2pQ

    Invalid patterns:
    - "open-mode-user" - demo/testing only
    - "system-*" - system processes only
    - "su*" or "SU*" - system user prefix
    - "test*" - testing only
    - IDs shorter than 10 characters
    """
    if not user_id:
        return False

    # Block system/demo user patterns
    invalid_prefixes = ["open-mode", "system", "su", "test", "demo", "admin-", "guest"]
    user_lower = user_id.lower()
    for prefix in invalid_prefixes:
        if user_lower.startswith(prefix):
            return False

    # Valid user IDs are at least 10 chars (1 provider + 1 role + 8 random)
    if len(str(user_id)) < 10:
        return False

    # Check provider code is valid (G=Google Drive, D=Dropbox, O=OneDrive)
    provider_code = user_id[0].upper()
    if provider_code not in ["G", "D", "O"]:
        return False

    # Check role code is valid (A, M, U, V, L)
    role_code = user_id[1].upper()
    return role_code in ["A", "M", "U", "V", "L"]


async def require_user(
    user: UserContext | None = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> UserContext:
    """
    Require authenticated user WITH connected storage.
    Returns UserContext with role, provider, and permissions.

    SECURITY POLICY:
    - Every user MUST have their own cloud storage connected
    - System users and demo users are NEVER allowed
    - Real authentication always required
    """
    # If we have a user from cookie/session, validate it
    if user:
        # SECURITY: Verify this is a real user with storage, not a system user
        if not is_valid_user_storage(user.user_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "storage_required",
                    "message": "We're setting up your storage. You'll be ready to continue in just a moment.",
                    "action": "redirect",
                    "redirect_url": "/storage/providers",
                },
            )
        return user

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "error": "auth_required",
            "message": "We're setting up your storage. You'll be ready to continue in just a moment.",
            "action": "redirect",
            "redirect_url": "/storage/providers",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


# =============================================================================
# TRAFFIC LIGHT ACCESS LEVELS
# =============================================================================
#
# GREEN  — cookie valid, ice cube present (any age). Read-only, low-risk.
#          Library pages, reading documents, viewing timeline.
#          Token checked: memory cache only. No provider call.
#
# YELLOW — cookie valid, ice cube not melted (< 4hrs old). Normal use.
#          Uploading docs, writing to vault, contacts, timeline writes.
#          Token checked: memory cache, refresh if expired via provider.
#
# RED    — cookie valid, fresh ice cube (< 30min). High-risk writes.
#          Deleting files, court filings, export, privileged docs.
#          Token checked: always ask provider to confirm, no cache accepted.
#          If live confirmation cannot be completed, the action is refused.
#
# Usage:
#   user = Depends(green_access)   ← library, read pages
#   user = Depends(yellow_access)  ← normal app use (default)
#   user = Depends(red_access)     ← destructive / sensitive actions
#
# =============================================================================


def auth_gate(
    user: UserContext | None = Depends(get_current_user),
) -> UserContext:
    """
    Basic login gate: user must be authenticated (any valid session).
    This is the canonical dependency for endpoints that require login
    but do not need a specific role, capability, or traffic-light level.
    """
    if not user or not is_valid_user_storage(user.user_id):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": "auth_required", "gate": "auth_gate"},
        )
    return user


def require_tier(max_tier: str):
    """Require an authenticated user whose role permits the requested tier."""
    if max_tier not in _TIER_ORDER:
        raise ValueError(f"Unknown data-sensitivity tier: {max_tier}")

    async def check_tier(
        user: UserContext = Depends(auth_gate),
    ) -> UserContext:
        role = user.get_effective_role()
        permitted_tier = ROLE_MAX_TIER.get(role, "T1")
        if _TIER_ORDER[max_tier] > _TIER_ORDER[permitted_tier]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "tier_forbidden",
                    "required": max_tier,
                    "permitted": permitted_tier,
                },
            )
        return user

    return check_tier


def green_access(
    user: UserContext | None = Depends(get_current_user),
) -> UserContext:
    """
    GREEN — cookie present and valid. Ice cube any age.
    Use for: read-only pages, library, viewing documents.
    """
    if not user or not is_valid_user_storage(user.user_id):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": "auth_required", "level": "green"},
        )
    return user


async def yellow_access(
    user: UserContext | None = Depends(get_current_user),
) -> UserContext:
    """
    YELLOW — cookie valid + token not expired (auto-refresh if melted).
    Use for: standard app actions — uploads, vault writes, contacts.
    This is the default level for most modules.
    """
    if not user or not is_valid_user_storage(user.user_id):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "auth_required",
                "level": "yellow",
                "message": "Connect your storage to continue. Your documents stay in your cloud.",
                "action": "redirect",
                "redirect_url": "/storage/reconnect",
            },
        )
    if not user.access_token or user.access_token == "no-token":
        if user.reconnect_reason == "token_corrupt":
            message = (
                "Your stored storage connection can't be read. "
                "Reconnecting will restore access. Your documents are safe."
            )
        else:
            message = "We're reconnecting you to your storage. Your documents are safe."
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "reconnect_required",
                "level": "yellow",
                "message": message,
                "action": "redirect",
                "redirect_url": "/storage/reconnect",
            },
        )
    return user


async def red_access(
    request: Request,
    user: UserContext | None = Depends(get_current_user),
) -> UserContext:
    """
    RED — cookie valid + provider confirms token is live right now.
    Use for: deleting files, court filings, exports, privileged docs.
    Always knocks on provider's door — no stale cache accepted.
    """
    if not user or not is_valid_user_storage(user.user_id):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "auth_required",
                "level": "red",
                "message": "Connect your storage to continue. Your documents stay in your cloud.",
                "action": "redirect",
                "redirect_url": "/storage/reconnect",
            },
        )
    if not user.access_token or user.access_token == "no-token":
        if user.reconnect_reason == "token_corrupt":
            message = (
                "Your stored storage connection can't be read. "
                "Reconnecting will restore access. Your documents are safe."
            )
        else:
            message = "We're refreshing your storage connection. You'll be ready to continue in just a moment."
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "reconnect_required",
                "level": "red",
                "message": message,
                "action": "redirect",
                "redirect_url": "/storage/reconnect",
            },
        )
    try:
        from app.core.stateless_oauth import StatelessOAuthManager
        from app.services.storage import get_provider as _get_provider
        from app.services.storage.local_disk import DEV_TOKEN

        # Dev god-mode uses local disk instead of OAuth storage. It exists only
        # in open security mode, so there is no provider door to knock on.
        if user.access_token == DEV_TOKEN and get_settings().security_mode == "open":
            return user

        storage = _get_provider(user.provider.value, access_token=user.access_token)
        mgr = StatelessOAuthManager(storage)
        valid = await mgr.validate_token_with_provider(user.provider.value, user.access_token)
        if not valid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": "token_expired",
                    "level": "red",
                    "message": "We're reconnecting you to your storage. Your documents are safe.",
                    "action": "redirect",
                    "redirect_url": "/storage/reconnect",
                },
            )
    except HTTPException:
        raise
    except Exception as _e:
        logger.warning(
            "RED access provider check failed for user %s***: %s",
            user.user_id[:6],
            safe_exception_log_details(_e),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": "storage_validation_unavailable",
                "level": "red",
                "message": "We couldn't confirm your storage connection right now. Your documents are safe.",
                "action": "retry",
            },
        ) from _e
    return user


def require_role(*roles: UserRole):
    """
    Dependency factory: require specific role(s).

    Usage:
        @router.get("/admin-only")
        async def admin_endpoint(user: UserContext = Depends(require_role(UserRole.ADMIN))):
            ...
    """

    async def check_role(
        user: UserContext = Depends(require_user),
        settings: Settings = Depends(get_settings),
    ) -> UserContext:
        if user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This action requires one of these roles: {[r.value for r in roles]}",
            )
        return user

    return check_role


def require_permission(*permissions: str):
    """
    Dependency factory: require specific permission(s).

    Usage:
        @router.post("/upload")
        async def upload(user: UserContext = Depends(require_permission("vault_write"))):
            ...
    """

    async def check_permission(
        user: UserContext = Depends(require_user),
        settings: Settings = Depends(get_settings),
    ) -> UserContext:
        if not user.can(*permissions):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required permissions: {permissions}",
            )
        return user

    return check_permission


async def require_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security_bearer),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Require admin authentication (separate from user auth)."""
    # Rate limiting for admin routes
    limiter = get_rate_limiter()
    client_ip = request.client.host if request.client else "unknown"
    key = f"admin:{client_ip}:{request.url.path}"

    allowed, retry_after = limiter.check(key, settings.admin_rate_limit_window, settings.admin_rate_limit_max_requests)

    if not allowed:
        incr_metric("rate_limited_total")
        log_event("rate_limited", {"key": key, "retry_after": retry_after})
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(retry_after)},
        )

    # Extract token from multiple sources
    token = get_admin_token_from_request(request)
    if not token and credentials:
        token = credentials.credentials

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required",
        )

    admin_store = get_admin_token_store()
    admin = admin_store.validate_admin_token(token)

    if not admin:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin token",
        )

    return admin


async def get_user_id(
    user: UserContext | None = Depends(get_current_user),
) -> str:
    """
    Get user_id from authenticated session.

    This is the SECURE way to get user_id - it comes from the session,
    not from query parameters that can be spoofed.
    """
    if user:
        return user.user_id

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "error": "storage_required",
            "message": "We're setting up your storage. You'll be ready to continue in just a moment.",
            "action": "redirect",
            "redirect_url": "/storage/providers",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_optional_user_id(
    user: UserContext | None = Depends(get_current_user),
) -> str | None:
    """
    Get user_id from session if available, otherwise None.

    This is for endpoints where auth is optional but we still want
    to avoid user_id query parameter spoofing.
    """
    if user:
        return user.user_id

    return None


def rate_limit_dependency(
    key_prefix: str = "api",
    window: int | None = None,
    max_requests: int | None = None,
):
    """Create a rate limiting dependency."""

    async def check_rate_limit(
        request: Request,
        settings: Settings = Depends(get_settings),
    ):
        limiter = get_rate_limiter()
        client_ip = request.client.host if request.client else "unknown"
        key = f"{key_prefix}:{client_ip}:{request.url.path}"

        _window = window or settings.rate_limit_window
        _max = max_requests or settings.rate_limit_max_requests

        allowed, retry_after = limiter.check(key, _window, _max)

        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
                headers={"Retry-After": str(retry_after)},
            )

    return check_rate_limit


# =============================================================================
# CSRF Protection
# =============================================================================


def generate_csrf_token() -> str:
    """Generate a CSRF token."""
    return secrets.token_hex(32)


async def validate_csrf(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """Validate CSRF token for state-changing requests."""
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        content_type = request.headers.get("content-type", "")
        if content_type.startswith("application/x-www-form-urlencoded"):
            form_data = await request.form()
            csrf_token = form_data.get("csrf_token")
        else:
            csrf_token = request.headers.get("X-CSRF-Token")

        session_token = request.cookies.get("csrf_token")

        if not csrf_token or csrf_token != session_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="CSRF token validation failed",
            )


# =============================================================================
# Anonymous User Auth Dependency (Flask Parity)
# =============================================================================


async def require_anonymous_user(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> str:
    """
    Require anonymous user token authentication.
    Used for vault access with 12-digit tokens.
    Returns user_id if valid.
    """
    # Extract token from request
    token = get_token_from_request(request)

    # Also try form data for POST requests
    if not token and request.method == "POST":
        try:
            form_data = await request.form()
            token = form_data.get("user_token")
        except Exception as _e:
            logger.debug("Failed to read user_token from form data: %s", _e)

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User token required. Provide via X-User-Token header or user_token query param.",
        )

    user_id = validate_user_token(token)

    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user token",
        )

    return user_id


def optional_anonymous_user(request: Request) -> str | None:
    """
    Optional anonymous user token - returns user_id or None.
    Use when auth is optional.
    """
    token = get_token_from_request(request)
    if token:
        return validate_user_token(token)
    return None


# =============================================================================
# Legacy Exports (for backward compatibility)
# =============================================================================

# Re-export for backward compatibility with routers using StorageUser
StorageUser = UserContext

# Re-export require_capability from app.core.capabilities for routers that
# import it from app.core.security (analytics, dashboard, batch, funding_mgmt,
# capabilities). Keeps a single SSOT definition in capabilities.py.
from app.core.capabilities import require_capability as require_capability  # noqa: E402,F401

# Export all security functions for easy imports
__all__ = [
    # Session management
    "ACTIVE_SESSIONS",
    "get_session",
    "update_session_role",
    "update_session_impersonation",
    "update_session_token",
    "invalidate_session",
    # User ID
    "derive_user_id",
    # Tokens
    "generate_token",
    "hash_token",
    # Anonymous user tokens
    "validate_user_token",
    "save_user_token",
    "get_user_token_store",
    # Admin tokens
    "get_admin_token_store",
    "AdminTokenStore",
    # Breakglass
    "is_breakglass_active",
    "consume_breakglass",
    # Rate limiting
    "get_rate_limiter",
    "RateLimiter",
    # Request helpers
    "get_token_from_request",
    "get_admin_token_from_request",
    # FastAPI dependencies
    "resolve_request_identity",
    "get_current_user",
    "require_user",
    "require_tier",
    "require_role",
    "require_permission",
    "require_admin",
    "require_anonymous_user",
    "optional_anonymous_user",
    "rate_limit_dependency",
    "require_capability",
    "get_user_id",
    "get_optional_user_id",
    # Input Sanitization
    "sanitize_html",
    "sanitize_filename",
    "sanitize_user_input",
    "check_path_traversal",
    "check_sql_injection",
    "check_xss",
    # CSRF
    "generate_csrf_token",
    "validate_csrf",
    # Metrics & Events
    "incr_metric",
    "get_metrics",
    "record_request_latency",
    "log_event",
    # Legacy
    "StorageUser",
    # Role Hierarchy
    "can_access",
]


# =============================================================================
# Role Hierarchy — Permission Check
# =============================================================================


async def can_access(
    from_user_id: str,
    to_user_id: str,
    db: AsyncSession,
    relationship_type: str | None = None,
) -> bool:
    """
    Check if from_user has permission to access to_user's resources.

    Permission rules:
    - Admin users (default_role='admin') can access any user via ADMIN_OVERRIDE
    - Manager can access tenant if LEASE relationship exists
    - Advocate can access client if ADVOCACY relationship exists
    - Team members can access each other if TEAM_MEMBER relationship exists

    Args:
        from_user_id: User requesting access
        to_user_id: User being accessed
        db: Database session
        relationship_type: Optional filter for specific relationship type

    Returns:
        True if access is permitted, False otherwise
    """
    if not SQLALCHEMY_AVAILABLE:
        logger.warning("SQLAlchemy not available - can_access check skipped")
        return False

    # Self-access always allowed
    if from_user_id == to_user_id:
        return True

    # Build query for active relationships
    query = select(UserRelationship).where(
        UserRelationship.from_user_id == from_user_id,
        UserRelationship.to_user_id == to_user_id,
        UserRelationship.is_active.is_(True),
    )

    # Filter by relationship type if specified
    if relationship_type:
        query = query.where(UserRelationship.relationship_type == relationship_type)

    # Check for non-expired relationships
    query = query.where((UserRelationship.expires_at.is_(None)) | (UserRelationship.expires_at > utc_now()))

    result = await db.execute(query)
    relationship = result.scalar_one_or_none()

    if relationship:
        logger.info(
            f"Access granted: {from_user_id[:6]}... -> {to_user_id[:6]}... via {relationship.relationship_type}"
        )
        return True

    logger.info(f"Access denied: {from_user_id[:6]}... -> {to_user_id[:6]}... (no active relationship)")
    return False
