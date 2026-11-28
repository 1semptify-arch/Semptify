"""Simulator tests — prove the lazy + module-declared model end-to-end.

Run:  python sandbox/vault_lazy_proto/test_sim.py
Stdlib only. Each check prints PASS/FAIL.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from lazy_vault import (  # noqa: E402
    LazyVaultProvisioner,
    ModuleFolderRegistry,
    resolve_path,
)
from mock_provider import MockProvider  # noqa: E402

results = []


def check(name: str, ok: bool, detail: str = ""):
    results.append((name, ok, detail))
    print(("PASS" if ok else "FAIL"), "-", name, ("| " + detail) if detail else "")


# --- 1. Eager baseline vs lazy: base folders exist, module folders do NOT ---
p = MockProvider()
prov = LazyVaultProvisioner(p)
prov.ensure_base()
check(
    "base provisioned, zero module folders before first use",
    p.folder_exists("Semptify5.0/Vault")
    and not p.folder_exists("Semptify5.0/Vault/crm"),
    f"folders={p.list_folders()}",
)

# --- 2. First use of 'crm' creates its declared tree (incl. nested) ---
leaves = prov.ensure_module_folders("crm")
check(
    "crm folders created on first use",
    p.folder_exists("Semptify5.0/Vault/crm")
    and p.folder_exists("Semptify5.0/Vault/crm/exports")
    and p.folder_exists("Semptify5.0/Vault/crm/imports"),
    str(leaves),
)

# --- 3. Never-enabled module gets zero folders ---
check(
    "letters module untouched (no folders for never-enabled)",
    not p.folder_exists("Semptify5.0/Vault/letters"),
)

# --- 4. Manifest stamped in each leaf with contract fields ---
check(
    "manifest stamped in leaf folders",
    p.file_exists(
        "Semptify5.0/Vault/crm/exports", "semptify.crm.manifest.json"
    )
    and p.file_exists(
        "Semptify5.0/Vault/crm/imports", "semptify.crm.manifest.json"
    ),
)

# --- 5. Idempotent: second call provisions nothing new ---
before = sum(1 for c in p.calls if c[0] == "upload_file")
prov.ensure_module_folders("crm")
after = sum(1 for c in p.calls if c[0] == "upload_file")
check("idempotent re-run (no new manifest writes)", before == after)

# --- 6. Composition: role-style tree + module tree coexist ---
prov.ensure_module_folders("letters")
check(
    "module trees compose (crm + letters both present)",
    p.folder_exists("Semptify5.0/Vault/crm/exports")
    and p.folder_exists("Semptify5.0/Vault/letters/sent"),
)

# --- 7. Unknown module fails loudly, not silently ---
try:
    prov.ensure_module_folders("ghost")
    check("unknown module rejected", False)
except KeyError:
    check("unknown module rejected", True)

# --- 8. Subtree rule: a module cannot squat in another's tree ---
try:
    resolve_path("evil", "crm/stolen")
    check("cross-module path rejected", False)
except ValueError:
    check("cross-module path rejected", True)

# --- 9. Nested resolver accepts module's own nested path ---
check(
    "nested path resolves (the _resolve_leaf gap fix)",
    resolve_path("crm", "crm/exports")
    == "Semptify5.0/Vault/crm/exports",
)

fails = [r for r in results if not r[1]]
print(f"\n{len(results) - len(fails)}/{len(results)} passed")
sys.exit(1 if fails else 0)
