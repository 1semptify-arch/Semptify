"""Legal Share public contract — the module's cross-module API surface.

Architecture canon (2026-12-10): modules call each other ONLY through declared
``public.py`` surfaces. Lane-one consumers (the quick-read page, later the
tenant home) use this to create and manage document-first share links without
knowing anything about CASE_SHARE overlays, tokens, or reviewer resolution.

    create_document_share(user, vault_ids, reviewer_label, expires_days)
        — one-tap document-first share: no case, no capability row, 30-day
          default. Returns {share_id, token, url_path, expires_at} or None.
    resolve_share_link(token)
        — the share view for an anonymous reviewer token, or None.
    revoke_share_link(user, share_id)
        — revoke a share the user owns. True when the share exists.

Boundary rules: shares live as CASE_SHARE overlays in the OWNER's vault —
never server-side. Reviewer writes stay behind the module's MD2 flag; this
surface exposes no write capability at all.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


async def create_document_share(
    user,
    vault_ids: list[str],
    reviewer_label: str = "Helper",
    expires_days: int = 30,
) -> dict[str, Any] | None:
    """One-tap document-first share (V15): no case, no note, 30-day default.

    ``user`` is the request-scoped StorageUser/UserContext. Returns the link
    essentials or None when the share could not be saved to the owner's vault.
    """
    from datetime import timedelta

    from app.core.utc import utc_now
    from app.modules.legal_share import service
    from app.services.vault_upload_service import get_vault_service

    if expires_days not in (7, 30, 90):
        expires_days = 30

    docs: list[dict] = []
    vault_service = get_vault_service()
    for vid in vault_ids:
        doc = await vault_service.get_document(user.user_id, vid)
        if doc is None or doc.user_id != user.user_id:
            return None  # one generic failure — never echo which id failed (G5.8)
        docs.append({"id": vid, "name": doc.filename or doc.safe_filename})
    if not docs:
        return None

    share = await service.create_share(
        user,
        case_id=None,
        case_title=None,
        reviewer_label=reviewer_label,
        reviewer_contact=None,
        tenant_message=None,
        documents=docs,
        include_notes=False,
        deadlines=[],
        include_summary=False,
        expires_at=utc_now() + timedelta(days=expires_days),
    )
    if share is None:
        return None

    token = getattr(share, "token", None) or getattr(share, "share_token", None)
    return {
        "share_id": share.id,
        "token": token,
        "url_path": f"/r/{token}",
        "expires_at": share.expires_at.isoformat() if share.expires_at else None,
    }


async def resolve_share_link(token: str):
    """The share view for an anonymous reviewer token, or None."""
    from app.modules.legal_share import service

    return await service.resolve_share(token)


async def revoke_share_link(user, share_id: str) -> bool:
    """Revoke a share the user owns. True when the share exists."""
    from app.modules.legal_share import service

    return (await service.revoke_share(user, share_id)) is not None
