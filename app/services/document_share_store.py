"""Document share store — DOCUMENT_SHARE overlays in the owner's cloud vault.

Share grants persist as overlays anchored to `document_id="shares:{user_id}"`
at VAULT_RECORDS_FILE. A share is the owner's data (their grant of access) —
the recipient only ever sees the token-gated view.

Token design: new share tokens are owner-scoped —
`"{effective_user_id}:{urlsafe32}"` — so `/api/dc/shared/{token}` can resolve
the owning vault without any server-side index. owner_user_id was already
returned to recipients in the shared-document response, so embedding it in
the token exposes nothing new.

The server-side `document_shares` table was dropped in the vault-index
zero-possession teardown (it was empty in prod and a server-side metadata
store of who-shared-what). No data migration: pre-teardown bare tokens simply
no longer resolve.

View contract: SimpleNamespace carrying the ORM surface used by
document_center/router.py (id, owner_user_id, vault_id,
recipient_identifier, scope, message, share_token, expires_at, accessed_at,
access_count, created_at).
"""

import logging
import secrets
from datetime import datetime
from types import SimpleNamespace

from app.core.id_gen import make_id
from app.core.overlay_types import OverlayType
from app.core.utc import utc_now
from app.core.user_context import UserContext, build_context_for_user_id
from app.core.vault_paths import VAULT_RECORDS_FILE
from app.models.unified_overlay_models import CreateOverlayRequest
from app.services.storage import get_provider
from app.services.unified_overlay_manager import UnifiedOverlayManager, get_unified_overlay_manager

logger = logging.getLogger(__name__)


def _anchor(effective_id: str) -> str:
    return f"shares:{effective_id}"


async def _get_manager(user: UserContext) -> UnifiedOverlayManager:
    storage = get_provider(user.provider.value, access_token=user.access_token)
    return await get_unified_overlay_manager(storage, user.get_effective_user_id())


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _view(overlay, owner_id: str) -> SimpleNamespace:
    p = overlay.payload
    return SimpleNamespace(
        id=p.get("share_id") or overlay.overlay_id,
        owner_user_id=owner_id,
        vault_id=p.get("vault_id"),
        recipient_identifier=p.get("recipient_identifier"),
        scope=p.get("scope"),
        message=p.get("message"),
        share_token=p.get("share_token"),
        expires_at=_parse_dt(p.get("expires_at")),
        accessed_at=_parse_dt(p.get("accessed_at")),
        access_count=p.get("access_count") or 0,
        created_at=_parse_dt(p.get("created_at")) or overlay.created_at,
        overlay_id=overlay.overlay_id,
    )


async def _list_overlays(user: UserContext) -> list:
    manager = await _get_manager(user)
    effective_id = user.get_effective_user_id()
    response = await manager.get_overlays(document_id=_anchor(effective_id), overlay_type=OverlayType.DOCUMENT_SHARE)
    if not response.success:
        logger.warning("Share overlay list failed for user %s: %s", user.user_id[:8], response.message)
        return []
    return [o for o in response.overlays if o.created_by == effective_id]


async def create_share(
    user: UserContext,
    vault_id: str,
    recipient: str,
    scope: str,
    message: str | None = None,
    expires_at: datetime | None = None,
) -> SimpleNamespace | None:
    """Create an owner-scoped share overlay. Token embeds the effective user id
    so recipients can resolve the owning vault with no server-side index."""
    effective_id = user.get_effective_user_id()
    manager = await _get_manager(user)

    share_token = f"{effective_id}:{secrets.token_urlsafe(32)}"
    payload = {
        "share_id": make_id("share"),
        "vault_id": vault_id,
        "recipient_identifier": recipient,
        "scope": scope,
        "message": message,
        "share_token": share_token,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "accessed_at": None,
        "access_count": 0,
        "created_at": utc_now().isoformat(),
    }
    response = await manager.create_overlay(
        CreateOverlayRequest(
            overlay_type=OverlayType.DOCUMENT_SHARE,
            document_id=_anchor(effective_id),
            vault_path=VAULT_RECORDS_FILE,
            payload=payload,
            metadata={"scope": scope, "scope_area": "shares"},
        )
    )
    if not response.success or not response.overlay_id:
        logger.error("Failed to create share for user %s: %s", user.user_id[:8], response.message)
        return None
    overlay = await manager.get_overlay(response.overlay_id)
    return _view(overlay, effective_id) if overlay else None


async def list_shares(user: UserContext, vault_id: str | None = None) -> list[SimpleNamespace]:
    """Shares owned by the user (optionally one document)."""
    overlays = await _list_overlays(user)
    if vault_id:
        overlays = [o for o in overlays if o.payload.get("vault_id") == vault_id]
    overlays.sort(key=lambda o: o.payload.get("created_at") or "", reverse=True)
    effective_id = user.get_effective_user_id()
    return [_view(o, effective_id) for o in overlays]


async def resolve_share(share_token: str) -> SimpleNamespace | None:
    """Resolve a share token to its record — no user context required.

    Owner-scoped tokens (`owner:token`) read the owner's vault. Bare
    pre-teardown tokens do not resolve — the legacy server-side table they
    keyed into was dropped, by design, in the zero-possession teardown."""
    owner_id, sep, _raw = share_token.rpartition(":")
    if sep and owner_id:
        user = await build_context_for_user_id(owner_id)
        if user:
            effective_id = user.get_effective_user_id()
            for o in await _list_overlays(user):
                if o.payload.get("share_token") == share_token:
                    return _view(o, effective_id)
        return None
    return None


async def record_share_access(share_token: str) -> None:
    """Bump access_count/accessed_at on the share record."""
    owner_id, sep, _raw = share_token.rpartition(":")
    if sep and owner_id:
        user = await build_context_for_user_id(owner_id)
        if not user:
            return
        for o in await _list_overlays(user):
            if o.payload.get("share_token") == share_token:
                o.payload["access_count"] = (o.payload.get("access_count") or 0) + 1
                o.payload["accessed_at"] = utc_now().isoformat()
                manager = await _get_manager(user)
                await manager.update_overlay(o.overlay_id, payload=o.payload)
                return
        return
