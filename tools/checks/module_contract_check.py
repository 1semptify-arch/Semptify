"""module_contract_check.py — validate module_contract.json files and the registry index.

Part 1 of SEMPTIFY_BUILD_CONTRACT.md requires every new module to ship a
module_contract.json. This check:
  1. Discovers app/modules/<name>/module_contract.json files.
  2. Validates each against app.core.module_contract.ModuleContract.
  3. Re-computes the registry index in memory — without writing it — and
     fails if the committed docs/registry/module_contracts_index.json does
     not match the generated output (i.e. the index is stale).
  4. Enforces the derivation policy (2026-12-13, task-25d3a341): non-description
     machine-owned fields (inputs, input_audit coverage, generated-form
     layout/output_how/output_where) must match the live FunctionGroupContract
     registry, or the divergence must be recorded in the contract's
     derivation_freeze map. tools.derive_module_contracts.assess_contract is
     the single source of truth — this check only wires it into the build.

The check is forward-only: modules without a module_contract.json are logged
as missing but do not fail the build, matching the contract's retroactivity rule.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Guardrail plugins live in tools/checks/; the repo root is two levels up.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from guardrail_engine import CheckResult  # noqa: E402


def _derivation_drift_failures(repo_root: Path) -> list[str]:
    """Compare machine-owned contract fields against the live FGC registry.

    Returns one human-readable failure string per drifted unfrozen field.
    Modules without live FunctionGroupContracts are outside derivation scope;
    malformed files are left to the schema-validation stage.
    """
    modules_dir = repo_root / "app" / "modules"
    if not modules_dir.exists():
        return []
    contract_files = sorted(
        p for p in modules_dir.glob("*/module_contract.json")
    )
    if not contract_files:
        return []

    import tools.derive_module_contracts as derive_tool
    from app.core.contract_loader import load_all_contracts
    from app.core.module_contracts import contract_registry

    load_all_contracts()
    by_module: dict[str, list] = {}
    for c in contract_registry.list_contracts():
        by_module.setdefault(c.module, []).append(c)

    failures: list[str] = []
    for target in contract_files:
        mod = target.parent.name
        if mod in derive_tool.NO_TOUCH_MODULES:
            continue
        groups = by_module.get(mod)
        if not groups:
            continue
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            continue  # malformed files belong to the schema-validation stage
        if not isinstance(data, dict):
            continue
        for issue in derive_tool.assess_contract(data, target.parent, groups):
            failures.append(f"{mod}: [{issue['kind']}] {issue['detail']}")
    return failures


def _index_up_to_date(expected: list[dict], index_path: Path) -> tuple[bool, str]:
    if not index_path.exists():
        return False, f"registry index missing at {index_path}"
    try:
        existing = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"registry index is not valid JSON: {exc}"

    if existing != {"version": "1", "entries": expected}:
        return False, "registry index is stale or differs from generated output"

    return True, "registry index matches generated output"


def run(repo_root: Path) -> CheckResult:
    """Validate module_contract.json files and the generated registry index."""
    from app.core.module_contract import (
        ModuleContractRegistry,
        validate_all_module_contracts,
    )

    validation = validate_all_module_contracts()
    if validation["status"] != "pass":
        details = "\n".join(
            f"{v['module']}: {v['reason']}"
            for v in validation["violations"]
        )
        return CheckResult(
            name="module_contract_check",
            passed=False,
            summary=f"{len(validation['violations'])} module_contract.json validation failure(s).",
            details=details,
        )

    registry = ModuleContractRegistry()

    index_path = repo_root / "docs" / "registry" / "module_contracts_index.json"
    expected = registry.build_index()

    up_to_date, message = _index_up_to_date(expected, index_path)
    if not up_to_date:
        return CheckResult(
            name="module_contract_check",
            passed=False,
            summary="Module contract registry index is stale or missing.",
            details=message,
        )

    drift_failures = _derivation_drift_failures(repo_root)
    if drift_failures:
        return CheckResult(
            name="module_contract_check",
            passed=False,
            summary=(
                f"{len(drift_failures)} derivation drift failure(s): machine-owned "
                "contract fields diverge from the live registry without a recorded freeze."
            ),
            details="\n".join(drift_failures),
        )

    summary = (
        f"{len(expected)} module_contract.json file(s) validated; "
        "registry index is up to date; derivation policy is satisfied."
    )
    return CheckResult(
        name="module_contract_check",
        passed=True,
        summary=summary,
    )
