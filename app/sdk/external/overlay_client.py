"""
External Overlay Client — Phase 3.2a

Read/create overlays on behalf of an external module. Enforces
overlay.read and overlay.write permissions.
"""

import logging
from typing import Any

from app.core.overlay_types import OverlayType
from app.models.unified_overlay_models import CreateOverlayRequest
from app.sdk.external.context import ExternalModuleContext
from app.sdk.external.permissions import Permission

logger = logging.getLogger(__name__)


class OverlayClient:
    """External module overlay access — enforces least privilege."""

    def __init__(self, ctx: ExternalModuleContext, provider: str, access_token: str):
        self._ctx = ctx
        self._provider = provider
        self._access_token = access_token
        self._manager = None

    async def _get_manager(self):
        """Build the real unified overlay manager for this user's storage."""
        if self._manager is None:
            from app.services.storage import get_provider
            from app.services.unified_overlay_manager import get_unified_overlay_manager

            storage = get_provider(self._provider, access_token=self._access_token)
            self._manager = await get_unified_overlay_manager(storage, self._ctx.user_id)
        return self._manager

    async def list_overlays(
        self,
        overlay_type: str | None = None,
        document_id: str | None = None,
    ) -> list[dict]:
        """List overlays. Requires overlay.read."""
        self._ctx.require_permission(Permission.OVERLAY_READ.value, "list_overlays")
        logger.info(
            "ExternalOverlay: module=%s list_overlays type=%s",
            self._ctx.module_name,
            overlay_type,
        )
        manager = await self._get_manager()
        response = await manager.get_overlays(
            overlay_type=OverlayType(overlay_type) if overlay_type else None,
            document_id=document_id,
            created_by=self._ctx.user_id,
        )
        if not response.success:
            raise RuntimeError("Overlay query failed")
        return [overlay.model_dump(mode="json") for overlay in response.overlays]

    async def create_overlay(
        self,
        overlay_type: str,
        document_id: str,
        vault_path: str,
        payload: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        ephemeral: bool = False,
    ) -> dict:
        """Create a new overlay. Requires overlay.write."""
        self._ctx.require_permission(Permission.OVERLAY_WRITE.value, "create_overlay")
        logger.info(
            "ExternalOverlay: module=%s create_overlay type=%s doc=%s",
            self._ctx.module_name,
            overlay_type,
            document_id,
        )
        manager = await self._get_manager()
        response = await manager.create_overlay(
            CreateOverlayRequest(
                overlay_type=OverlayType(overlay_type),
                document_id=document_id,
                vault_path=vault_path,
                payload=payload,
                metadata=metadata or {},
                ephemeral=ephemeral,
            )
        )
        return response.model_dump(mode="json")

    async def update_overlay(self, overlay_id: str, payload: dict[str, Any]) -> dict:
        """Update an existing overlay. Requires overlay.write."""
        self._ctx.require_permission(Permission.OVERLAY_WRITE.value, "update_overlay")
        logger.info(
            "ExternalOverlay: module=%s update_overlay id=%s",
            self._ctx.module_name,
            overlay_id,
        )
        manager = await self._get_manager()
        success = await manager.update_overlay(overlay_id=overlay_id, payload=payload)
        return {"success": success, "overlay_id": overlay_id}

    async def delete_overlay(self, overlay_id: str) -> bool:
        """Delete an overlay. Requires overlay.write."""
        self._ctx.require_permission(Permission.OVERLAY_WRITE.value, "delete_overlay")
        logger.info(
            "ExternalOverlay: module=%s delete_overlay id=%s",
            self._ctx.module_name,
            overlay_id,
        )
        manager = await self._get_manager()
        return await manager.delete_overlay(overlay_id=overlay_id)
