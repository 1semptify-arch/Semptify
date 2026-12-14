"""
External Vault Client — Phase 3.2a

Read/write vault files on behalf of an external module. Enforces
vault.read and vault.write permissions.

This is a thin wrapper around the internal VaultClient that injects the
external module's context for audit logging and permission checks.
"""

import logging

from app.core.path_utils import normalize_cloud_path
from app.core.vault_paths import SEMPTIFY_ROOT, VAULT_ROOT
from app.sdk.external.context import ExternalModuleContext
from app.sdk.external.permissions import Permission
from app.sdk.vault import VaultClient as InternalVaultClient, VaultFolderSpec

logger = logging.getLogger(__name__)


def _split_vault_file_path(file_path: str) -> tuple[str, str]:
    """Map an external vault file path to the internal (subfolder, filename) contract."""
    normalized = normalize_cloud_path(file_path)
    if normalized.startswith(f"{VAULT_ROOT}/"):
        normalized = normalized[len(f"{VAULT_ROOT}/") :]
    elif normalized == SEMPTIFY_ROOT or normalized.startswith(f"{SEMPTIFY_ROOT}/"):
        raise ValueError("vault file path must stay inside the vault document root")

    parts = normalized.split("/") if normalized else []
    if len(parts) < 2 or any(part in ("", ".", "..") for part in parts):
        raise ValueError("vault file path must be '<subfolder>/<filename>' inside the vault document root")
    return "/".join(parts[:-1]), parts[-1]


class VaultClient:
    """External module vault access — enforces least privilege."""

    def __init__(
        self,
        ctx: ExternalModuleContext,
        provider: str,
        access_token: str,
        folder_spec: VaultFolderSpec,
    ):
        self._ctx = ctx
        self._provider = provider
        self._access_token = access_token
        self._folder_spec = folder_spec
        self._client = InternalVaultClient(
            provider=provider,
            access_token=access_token,
            user_id=ctx.user_id,
            folder_spec=folder_spec,
        )

    async def list_files(self, folder_path: str) -> list[dict]:
        """List files in a vault folder. Requires vault.read."""
        self._ctx.require_permission(Permission.VAULT_READ.value, "list_files")
        logger.info(
            "ExternalVault: module=%s vendor=%s list_files path=%s",
            self._ctx.module_name,
            self._ctx.vendor,
            folder_path,
        )
        return await self._client.list_files(folder_path)

    async def read_file(self, file_path: str) -> bytes:
        """Read a vault file. Requires vault.read.

        file_path may be relative to the vault document root
        (``documents/file.txt``) or a canonical absolute vault path.
        """
        self._ctx.require_permission(Permission.VAULT_READ.value, "read_file")
        subfolder, filename = _split_vault_file_path(file_path)
        logger.info(
            "ExternalVault: module=%s read_file path=%s",
            self._ctx.module_name,
            file_path,
        )
        return await self._client.download(subfolder, filename)

    async def upload_file(self, file_path: str, content: bytes) -> dict:
        """Upload a file to the vault. Requires vault.write.

        file_path may be relative to the vault document root
        (``documents/file.txt``) or a canonical absolute vault path.
        """
        self._ctx.require_permission(Permission.VAULT_WRITE.value, "upload_file")
        subfolder, filename = _split_vault_file_path(file_path)
        logger.info(
            "ExternalVault: module=%s upload_file path=%s size=%d",
            self._ctx.module_name,
            file_path,
            len(content),
        )
        return await self._client.upload(subfolder, filename, content)

    async def delete_file(self, file_path: str) -> bool:
        """Delete a vault file. Requires vault.write.

        file_path may be relative to the vault document root
        (``documents/file.txt``) or a canonical absolute vault path.
        """
        self._ctx.require_permission(Permission.VAULT_WRITE.value, "delete_file")
        subfolder, filename = _split_vault_file_path(file_path)
        logger.info(
            "ExternalVault: module=%s delete_file path=%s",
            self._ctx.module_name,
            file_path,
        )
        return await self._client.delete(subfolder, filename)
