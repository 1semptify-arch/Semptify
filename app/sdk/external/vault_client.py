"""
External Vault Client — Phase 3.2a

Read/write vault files on behalf of an external module. Enforces
vault.read and vault.write permissions.

This is a thin wrapper around the internal VaultClient that injects the
external module's context for audit logging and permission checks.

Boundary contract (least privilege):
  - External modules may only reach inside the user-visible document root
    ``Semptify5.0/Vault``. Canonical Semptify paths outside that root
    (including the hidden ``.semptify`` system tree) are invalid input,
    not rebased into a nested vault folder.
  - Paths are normalized exactly once, the canonical ``VAULT_ROOT/`` prefix
    is stripped, and the remainder is split into the internal client's
    ``(subfolder, filename)`` shape.
  - Listings never expose ``.semptify`` system material, even defensively
    filtered out of provider results.
  - Deletes are single-file operations; there is no recursive folder delete
    on this facade.
"""

import logging

from app.core.path_utils import normalize_cloud_path
from app.core.vault_paths import SEMPTIFY_ROOT, VAULT_ROOT
from app.sdk.external.context import ExternalModuleContext
from app.sdk.external.permissions import Permission
from app.sdk.vault import VaultClient as InternalVaultClient, VaultFolderSpec

logger = logging.getLogger(__name__)

HIDDEN_SYSTEM_SEGMENT = ".semptify"


def _path_segments(path: str) -> list[str]:
    return [segment for segment in path.split("/") if segment]


def _is_hidden_system_path(path: str) -> bool:
    return HIDDEN_SYSTEM_SEGMENT in _path_segments(normalize_cloud_path(path))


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

    @staticmethod
    def _relative_vault_path(path: str, operation: str) -> str:
        """Normalize a facade path to a vault-root-relative path.

        Accepts either a canonical path under ``Semptify5.0/Vault`` or a bare
        vault-relative path (``documents/lease.pdf``). Rejects traversal,
        hidden ``.semptify`` system material, and canonical Semptify paths
        outside the Vault document root.
        """
        normalized = normalize_cloud_path(path or "")
        if not normalized:
            raise ValueError(f"{operation}: empty path")

        segments = _path_segments(normalized)
        if HIDDEN_SYSTEM_SEGMENT in segments:
            raise PermissionError(
                f"{operation}: hidden {HIDDEN_SYSTEM_SEGMENT} system material "
                "is not accessible to external modules"
            )

        if any(segment in (".", "..") for segment in segments):
            raise ValueError(f"{operation}: path traversal is not allowed: {path!r}")

        if normalized == VAULT_ROOT:
            return ""
        if normalized.startswith(f"{VAULT_ROOT}/"):
            return normalized[len(VAULT_ROOT) + 1 :]

        if normalized == SEMPTIFY_ROOT or normalized.startswith(f"{SEMPTIFY_ROOT}/"):
            raise PermissionError(
                f"{operation}: path {path!r} is outside the vault document root "
                f"({VAULT_ROOT}); external modules cannot access it"
            )

        # Bare relative path — interpret as vault-relative.
        return normalized

    @classmethod
    def _split_file_path(cls, file_path: str, operation: str) -> tuple[str, str]:
        """Split a facade file path into the internal (subfolder, filename) shape."""
        relative = cls._relative_vault_path(file_path, operation)
        if not relative:
            raise ValueError(f"{operation}: {file_path!r} is the vault root, not a file")
        if "/" in relative:
            subfolder, _, filename = relative.rpartition("/")
        else:
            subfolder, filename = "", relative
        if not filename:
            raise ValueError(f"{operation}: {file_path!r} does not name a file")
        return subfolder, filename

    @staticmethod
    def _filter_hidden_system_entries(entries: list) -> list:
        """Drop hidden .semptify system material from provider listing results."""
        visible = []
        for entry in entries:
            entry_path = getattr(entry, "path", None)
            entry_name = getattr(entry, "name", None)
            if isinstance(entry, dict):
                entry_path = entry.get("path", entry_path)
                entry_name = entry.get("name", entry_name)
            candidate = entry_path or entry_name or ""
            if candidate and _is_hidden_system_path(str(candidate)):
                continue
            visible.append(entry)
        return visible

    async def list_files(self, folder_path: str = "") -> list:
        """List user-visible files in a vault folder. Requires vault.read.

        ``folder_path`` may be a canonical path under ``Semptify5.0/Vault`` or
        a vault-relative path. Hidden ``.semptify`` system material is never
        listed: requests for it are rejected, and defensively filtered out of
        provider results.
        """
        self._ctx.require_permission(Permission.VAULT_READ.value, "list_files")
        relative = self._relative_vault_path(folder_path, "list_files")
        logger.info(
            "ExternalVault: module=%s vendor=%s list_files path=%s",
            self._ctx.module_name,
            self._ctx.vendor,
            relative or VAULT_ROOT,
        )
        entries = await self._client.list_files(relative)
        return self._filter_hidden_system_entries(entries)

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

    async def upload_file(self, file_path: str, content: bytes, mime_type: str | None = None) -> dict:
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
        return await self._client.upload(subfolder, filename, content, mime_type=mime_type)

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
