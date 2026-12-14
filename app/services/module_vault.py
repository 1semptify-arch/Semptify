"""Module-declared vault folders — lazy provisioning (F-001).

Modules (like the CRM) declare the vault folders they need in
``app/modules/vault_installer/module_configs/<module>.json`` using the same
``folder_tree`` shape role configs use. Folders are created on FIRST NEED —
a user who never enables a module never gets its folders.

Direction of adaptation (Brad, 2026-11-24): modules adapt to the vault —
this service is additive and touches nothing in ``app/modules/onboarding/``.
Rules enforced:

- Declared paths resolve relative to ``VAULT_ROOT`` and MUST live inside the
  module's own subtree ``Vault/<module>/`` — no cross-module squatting.
- Nested paths resolve segment-by-segment (the gap ``_resolve_leaf`` has:
  direct children only — left untouched, this resolver is module-side).
- Each leaf folder gets a ``semptify.<module>.manifest.json`` compat stamp
  per the ``semptify.storage v1`` contract (mirrors app-crm's
  ``ensureVaultPath`` client-side stamp).
- ``create_folder`` is idempotent by provider contract — re-runs are safe.

Proven in sandbox/vault_lazy_proto (9/9 sim tests) before landing.

Public entry points:
    ensure_module_folders(provider, module)   — provider-level, test-friendly
    ensure_module_vault_for_user(user_id, module) — resolves token+provider
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from app.core.utc import utc_now
from app.core.vault_paths import VAULT_ROOT
from app.sdk.vault.folders import ensure_folder_path, ensure_vault_folders as _ensure_vault_folders

logger = logging.getLogger(__name__)

STORAGE_VERSION = 1
MODULE_CONFIG_DIR = (
    Path(__file__).resolve().parent.parent / "modules" / "vault_installer" / "module_configs"
)


@dataclass
class ModuleVaultResult:
    module: str
    folders: list[str] = field(default_factory=list)
    manifests_stamped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class ModuleFolderRegistry:
    """Loads module folder declarations from module_configs/*.json."""

    def __init__(self, config_dir: Path = MODULE_CONFIG_DIR):
        self.config_dir = config_dir

    def has_declaration(self, module: str) -> bool:
        return (self.config_dir / f"{module}.json").is_file()

    def declaration(self, module: str) -> list[str]:
        path = self.config_dir / f"{module}.json"
        if not path.is_file():
            raise KeyError(
                f"Module {module!r} has no folder declaration at {path.name} — "
                "register one before requesting vault space."
            )
        config = json.loads(path.read_text(encoding="utf-8"))
        tree = config.get("folder_tree")
        if not isinstance(tree, list) or not all(isinstance(p, str) for p in tree):
            raise ValueError(f"{path.name}: folder_tree must be a list of strings")
        return tree


def resolve_module_path(module: str, rel: str) -> str:
    """Resolve a module-declared relative path to a canonical vault path.

    Enforces subtree containment: a module may only declare folders under
    ``Vault/<module>/`` — its own subtree root.
    """
    rel = rel.strip("/")
    if not rel:
        raise ValueError(f"Module {module!r} declared an empty folder path")
    if rel.split("/", 1)[0] != module:
        raise ValueError(
            f"Module {module!r} declared path {rel!r} outside its own subtree "
            f"{VAULT_ROOT}/{module}/ — modules may only declare folders under "
            "their own subtree root."
        )
    return f"{VAULT_ROOT}/{rel}"


async def ensure_vault_folder_paths(provider, paths: list[str]) -> bool:
    """General vault-birth entry point: create paths through the one canonical
    parent-before-child resolver used by eager install, repair, lazy module
    provisioning, and first-write folder materialization.
    """
    return await _ensure_vault_folders(provider, paths)


async def ensure_module_folders(
    provider,
    module: str,
    registry: ModuleFolderRegistry | None = None,
) -> ModuleVaultResult:
    """Create a module's declared vault folders on first need. Idempotent.

    Args:
        provider: a StorageProvider instance (create_folder / file_exists /
            upload_file per app.services.storage.base).
        module: the module name — must match a module_configs/<module>.json.

    Raises:
        KeyError: module has no folder declaration (fail closed, not silent).
        ValueError: declaration is corrupt or escapes the module subtree.
    """
    registry = registry or ModuleFolderRegistry()
    result = ModuleVaultResult(module=module)

    ensured: set[str] = set()
    for rel in registry.declaration(module):
        leaf = resolve_module_path(module, rel)
        created = await ensure_folder_path(provider, leaf, ensured)
        if not created:
            result.errors.append(f"create_folder returned False in chain for: {leaf}")
            continue
        result.folders.append(leaf)
        await _stamp_manifest(provider, module, leaf, result)

    return result


async def _stamp_manifest(provider, module: str, leaf: str, result: ModuleVaultResult) -> None:
    name = f"semptify.{module}.manifest.json"
    manifest_path = f"{leaf}/{name}"
    try:
        if await provider.file_exists(manifest_path):
            return
        await provider.upload_file(
            file_content=json.dumps(
                {
                    "semptify_storage": STORAGE_VERSION,
                    "module": module,
                    "scope": "drive.file",
                    "created": utc_now().isoformat(),
                }
            ).encode("utf-8"),
            destination_path=leaf,
            filename=name,
            mime_type="application/json",
        )
        result.manifests_stamped.append(manifest_path)
    except Exception as exc:  # stamp failure must not mask the folders
        logger.warning("Manifest stamp failed for %s: %s", leaf, exc)
        result.errors.append(f"manifest stamp failed at {leaf}: {exc}")


async def ensure_module_vault_for_user(user_id: str, module: str) -> ModuleVaultResult:
    """User-facing entry: resolve the user's provider and provision lazily.

    Called by the vault service / module code at module-enable or first-use —
    the lazy trigger. Follows the canonical token+provider pattern
    (ADR-0001 consequence: never a parallel factory).
    """
    from app.core.oauth_token_manager import aget_valid_token_for_user
    from app.core.user_id import get_provider_from_user_id
    from app.services.storage import get_provider

    token = await aget_valid_token_for_user(user_id)
    if not token:
        raise RuntimeError(
            f"No valid storage token for user {user_id[:4]}*** — "
            "cannot provision module folders without a connected provider."
        )
    provider = get_provider(get_provider_from_user_id(user_id), access_token=token)
    return await ensure_module_folders(provider, module)
