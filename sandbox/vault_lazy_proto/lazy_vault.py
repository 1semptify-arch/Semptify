"""Lazy vault provisioning + module-declared folders — sandbox prototype.

Mirrors the real machinery WITHOUT touching it:

  real: app/modules/onboarding/role_configs/<role>.json   (role declares)
  proto: module_configs/<module>.json                     (module declares)

  real: role_config._resolve_leaf() — direct children of VAULT_ROOT only
  proto: resolve_path() — nested relative paths under Vault/<module>/

  real: VaultClient.create_folders() — eager, all folders at install
  proto: LazyVaultProvisioner.ensure_module_folders() — on first need only

  real: PROVISIONING_FILE = Semptify5.0/.semptify/auth/provisioning.json
  proto: provisioned state dict (persistable the same way)

Governance rule the prototype enforces: a module's folders live under
Vault/<module>/ — its declared subtree root. A module cannot declare a
path outside its own subtree (can't squat inside another module's tree).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

SEMPTIFY_ROOT = "Semptify5.0"
VAULT_ROOT = f"{SEMPTIFY_ROOT}/Vault"          # mirrors vault_paths.VAULT_ROOT
CONFIG_DIR = Path(__file__).parent / "module_configs"
STORAGE_VERSION = 1

# Universal base folders every vault gets (mirrors folder_spec.BASE_VAULT
# product-neutral portion). Role folders are out of scope for this proto.
BASE_FOLDERS = [
    SEMPTIFY_ROOT,
    VAULT_ROOT,
    f"{SEMPTIFY_ROOT}/.semptify",
    f"{SEMPTIFY_ROOT}/.semptify/auth",
    f"{SEMPTIFY_ROOT}/.semptify/vault",
]


class ModuleFolderRegistry:
    """Loads module folder declarations from module_configs/*.json."""

    def __init__(self, config_dir: Path = CONFIG_DIR):
        self.config_dir = config_dir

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


def resolve_path(module: str, rel: str) -> str:
    """Resolve a module-declared relative path to a full vault path.

    The real _resolve_leaf only accepts direct VAULT_ROOT children; this
    resolver walks nested segments — the F-001 gap fix. Enforces the
    subtree rule: every declared path must start with the module's own
    name ('crm/exports' OK under module 'crm'; 'shared/x' is not).
    """
    rel = rel.strip("/")
    first = rel.split("/", 1)[0]
    if first != module:
        raise ValueError(
            f"Module {module!r} declared path {rel!r} outside its own subtree "
            f"Vault/{module}/ — modules may only declare folders under their "
            "own subtree root."
        )
    return f"{VAULT_ROOT}/{rel}"


class LazyVaultProvisioner:
    """Creates declared folders on first need — the eager-installer fix.

    State: `provisioned` tracks which (module, path) pairs already exist,
    plus which modules have ever run — the answer to "zero folders for
    modules never enabled."
    """

    def __init__(self, provider, registry: ModuleFolderRegistry | None = None):
        self.provider = provider
        self.registry = registry or ModuleFolderRegistry()
        self.provisioned: dict[str, list[str]] = {}   # module -> [paths]

    def ensure_base(self) -> None:
        for path in BASE_FOLDERS:
            self.provider.create_folder(path)

    def ensure_module_folders(self, module: str) -> list[str]:
        """Create a module's declared folders on first need. Idempotent.

        Returns the list of leaf paths that were (or already were)
        provisioned. Raises KeyError for undeclared modules — loud, not
        silent, per the fail-closed rule.
        """
        tree = self.registry.declaration(module)
        done = self.provisioned.setdefault(module, [])
        leaves: list[str] = []
        for rel in tree:
            full = resolve_path(module, rel)
            # walk each segment — nested parents must exist first
            segments = rel.split("/")
            cursor = VAULT_ROOT
            for seg in segments:
                cursor = f"{cursor}/{seg}"
                self.provider.create_folder(cursor)
            leaf = cursor
            leaves.append(leaf)
            if leaf not in done:
                self._stamp_manifest(module, leaf)
                done.append(leaf)
        return leaves

    def _stamp_manifest(self, module: str, leaf: str) -> None:
        self.provider.upload_file(
            leaf,
            f"semptify.{module}.manifest.json",
            json.dumps(
                {
                    "semptify_storage": STORAGE_VERSION,
                    "module": module,
                    "scope": "drive.file",
                    "created": datetime.now(timezone.utc).isoformat(),
                }
            ),
        )

    def manifest_for(self, module: str) -> dict:
        """The persistable provisioning record (mirrors provisioning.json)."""
        return {
            "semptify_storage": STORAGE_VERSION,
            "provisioned": {m: list(paths) for m, paths in self.provisioned.items()},
            "updated": datetime.now(timezone.utc).isoformat(),
        }
