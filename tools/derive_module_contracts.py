"""Derive module_contract.json files from registered FunctionGroupContracts.

Implements the SEMPTIFY_BUILD_CONTRACT [AMENDED] rule: where fields overlap,
module contract data is generated from the registered runtime contract rather
than independently hand-authored.

Derivation policy for existing contracts (2026-12-13, task-25d3a341)
--------------------------------------------------------------------
Machine-owned fields — refreshed from the live registry on ``--write``:

- ``process_description``: concatenated group descriptions, always refreshed.
- ``inputs``: input names and ``required`` flags exactly as derived. Human
  annotations the registry cannot know (``type``, ``expected_size``, extra
  keys such as ``note``) are preserved per surviving input name; rows for
  inputs the registry no longer declares are dropped.
- ``input_audit``: exactly one entry per input. Existing ``source``/``note``
  are preserved per surviving input name; new inputs get the honest generic
  placeholder.
- ``layout`` / ``output_how`` / ``output_where``: refreshed only while still
  in machine-generated form. Once hand-polished they are human-owned prose —
  refreshing would destroy authored content — but the divergence MUST be
  recorded in the contract's ``derivation_freeze`` map (field -> reason).
  A hand-authored unfrozen prose field is a policy violation: the module is
  reported and not written until a human either restores the derived form or
  records the freeze.

Human-owned fields — never overwritten: ``output_type``, ``output_why``,
``process_context``, ``preview_state``, ``review_state``, ``narrative_events``,
``minimum_surface``, ``module_name``.

``flow`` is machine-owned through the separate ``--sync-flow`` pass.

``assess_contract`` is the single source of truth for non-description policy
compliance; the module_contract guardrail check consumes it so enforcement
can never drift from this tool. Description freshness is refreshed here but
deliberately not guard-enforced in this pass — that enforcement question
belongs to the description-refresh lineage (task-23ebc30b).

What is honestly generic on initial derivation (FGC has no data for it):
- layout, output_why, process_context — marked "Derived record" so a human
  can polish them later without mistaking them for authored content
- output_type: "other" — the FGC schema has no output classification
- preview_state / review_state: left null (only required for
  ui_state_change/notification output types)
- narrative_events: empty — verbs cannot be derived from FGC data

flow: derived from ContractStage grammar fields (subject/verb/object/
next_condition/ui_component). A stage contributes a flow step only when it
carries the full sentence (subject + verb + object all set).

Usage (from module root, venv311):
    python tools/derive_module_contracts.py --dry-run          # report only
    python tools/derive_module_contracts.py --only journal vault
    python tools/derive_module_contracts.py --write            # write missing,
                                                             # refresh machine-owned fields
    python tools/derive_module_contracts.py --sync-flow intake # update only the
                                                             # flow key in an
                                                             # existing contract
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MODULE_ROOT))

MODULES_DIR = MODULE_ROOT / "app" / "modules"
NO_TOUCH_MODULES = frozenset({"onboarding"})

DERIVED_LAYOUT_MARKER = "Derived record: page layout not yet described."
DERIVED_OUTPUT_HOW_PREFIX = "Registered function groups return named outputs"
GENERIC_AUDIT_NOTE = (
    "Derived from FunctionGroupContract; real input source not yet recorded."
)
PROSE_DERIVED_FIELDS = ("layout", "output_how", "output_where")


def humanize(dirname: str) -> str:
    return dirname.replace("_", " ").replace("-", " ").title()


def derive_process_description(groups: list) -> str:
    """Concatenate the canonical FunctionGroupContract descriptions."""
    return " ".join(g.description.strip() for g in groups if g.description)


def write_contract_json(target: Path, data: dict) -> None:
    """Write one contract with stable LF line endings across platforms."""
    target.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def derive_input_required(groups: list) -> dict[str, bool]:
    """Merge inputs across groups; `name?` = optional in that group.

    required=True only when the input is non-optional everywhere it appears.
    """
    inputs: dict[str, bool] = {}
    for g in groups:
        for raw in g.inputs:
            optional = raw.endswith("?")
            name = (raw[:-1] if optional else raw).strip()
            if not name:
                continue
            inputs[name] = inputs.get(name, True) and not optional
    return inputs


def derive_inputs(groups: list) -> list[dict]:
    """Canonical machine-owned input rows, sorted by name."""
    return [
        {"name": n, "type": "field", "required": req}
        for n, req in sorted(derive_input_required(groups).items())
    ]


def merge_inputs(existing_rows: list, derived_rows: list[dict]) -> list[dict]:
    """Merge machine-owned input facts with preserved human annotations.

    Names and `required` flags come from the registry derivation. Everything
    else on a surviving row (`type`, `expected_size`, extra keys like `note`)
    is human annotation the registry cannot know and is preserved. Rows for
    inputs the registry no longer declares are dropped — a divergent parallel
    copy is the staleness pattern the build contract prohibits.
    """
    by_name = {
        row["name"]: row
        for row in existing_rows or []
        if isinstance(row, dict) and row.get("name")
    }
    merged: list[dict] = []
    for derived in derived_rows:
        existing = by_name.get(derived["name"])
        if existing is None:
            merged.append(dict(derived))
            continue
        row = dict(existing)
        row["required"] = derived["required"]
        merged.append(row)
    return merged


def merge_input_audit(existing_rows: list, input_names: list[str]) -> list[dict]:
    """One audit entry per final input, preserving authored source/note.

    Entries for inputs that no longer exist are dropped; newly appearing
    inputs get the honest generic placeholder so a human knows the real
    provenance is unrecorded.
    """
    by_name = {
        row["input_name"]: row
        for row in existing_rows or []
        if isinstance(row, dict) and row.get("input_name")
    }
    merged: list[dict] = []
    for name in input_names:
        if name in by_name:
            merged.append(dict(by_name[name]))
        else:
            merged.append(
                {
                    "input_name": name,
                    "source": "other",
                    "note": GENERIC_AUDIT_NOTE,
                }
            )
    return merged


def is_derived_layout(value) -> bool:
    return isinstance(value, str) and DERIVED_LAYOUT_MARKER in value


def is_derived_output_how(value) -> bool:
    return isinstance(value, str) and value.startswith(DERIVED_OUTPUT_HOW_PREFIX)


def is_derived_output_where(value, mod: str) -> bool:
    """Machine-shaped output_where: the no-routes default or a bare
    comma-joined route list, either optionally carrying the prefixes suffix."""
    if not isinstance(value, str):
        return False
    base = value.split(" (prefixes:", 1)[0].strip()
    if base == f"app.modules.{mod} function outputs":
        return True
    tokens = [t.strip() for t in base.split(",") if t.strip()]
    return bool(tokens) and all(t.startswith("/") for t in tokens)


def _prose_detector(field: str, mod: str):
    if field == "layout":
        return is_derived_layout
    if field == "output_how":
        return is_derived_output_how
    return lambda v: is_derived_output_where(v, mod)


def _inputs_drift_detail(existing_rows: list, derived_rows: list[dict]) -> str:
    existing = {
        row["name"]: bool(row.get("required", True))
        for row in existing_rows or []
        if isinstance(row, dict) and row.get("name")
    }
    derived = {row["name"]: bool(row["required"]) for row in derived_rows}
    parts = []
    missing = sorted(set(derived) - set(existing))
    extra = sorted(set(existing) - set(derived))
    wrong_required = sorted(
        n for n in set(existing) & set(derived) if existing[n] != derived[n]
    )
    if missing:
        parts.append(f"missing inputs {missing}")
    if extra:
        parts.append(f"inputs the registry no longer declares {extra}")
    if wrong_required:
        parts.append(f"required flags diverge {wrong_required}")
    return "; ".join(parts)


def assess_contract(data: dict, module_dir: Path, groups: list) -> list[dict]:
    """Single source of truth for non-description derivation-policy compliance.

    Returns a list of issues; empty means compliant. Each issue is a dict:
    - field: the contract field at fault
    - kind: "drift" (machine-shaped but stale) or
      "unfrozen-hand-authored" (human-authored prose with no recorded freeze)
    - detail: human-readable explanation

    Frozen fields (``derivation_freeze``) are exempt by policy. Description
    freshness is intentionally outside this assessment — see module docstring.
    """
    fresh = derive(module_dir, groups)
    freeze = set(data.get("derivation_freeze") or {})
    issues: list[dict] = []

    if "inputs" in freeze:
        final_input_names = sorted(
            row["name"]
            for row in data.get("inputs") or []
            if isinstance(row, dict) and row.get("name")
        )
    else:
        existing_sig = sorted(
            (row["name"], bool(row.get("required", True)))
            for row in data.get("inputs") or []
            if isinstance(row, dict) and row.get("name")
        )
        derived_sig = sorted((row["name"], bool(row["required"])) for row in fresh["inputs"])
        if existing_sig != derived_sig:
            issues.append(
                {
                    "field": "inputs",
                    "kind": "drift",
                    "detail": _inputs_drift_detail(data.get("inputs") or [], fresh["inputs"]),
                }
            )
        final_input_names = sorted(row["name"] for row in fresh["inputs"])

    if "input_audit" not in freeze:
        audit_names = sorted(
            row["input_name"]
            for row in data.get("input_audit") or []
            if isinstance(row, dict) and row.get("input_name")
        )
        if audit_names != final_input_names:
            missing = sorted(set(final_input_names) - set(audit_names))
            extra = sorted(set(audit_names) - set(final_input_names))
            detail_parts = []
            if missing:
                detail_parts.append(f"no audit entry for inputs {missing}")
            if extra:
                detail_parts.append(f"audit entries for inputs no longer declared {extra}")
            issues.append(
                {
                    "field": "input_audit",
                    "kind": "drift",
                    "detail": "; ".join(detail_parts),
                }
            )

    for field in PROSE_DERIVED_FIELDS:
        if field in freeze:
            continue
        if data.get(field) == fresh[field]:
            continue
        if _prose_detector(field, module_dir.name)(data.get(field)):
            issues.append(
                {
                    "field": field,
                    "kind": "drift",
                    "detail": f"{field} is still in machine-generated form but stale "
                    "against the live registry",
                }
            )
        else:
            issues.append(
                {
                    "field": field,
                    "kind": "unfrozen-hand-authored",
                    "detail": f"{field} is hand-authored but not recorded in "
                    "derivation_freeze — either restore the derived form or record "
                    "the intentional freeze with a reason",
                }
            )

    return issues


def refresh_existing_contract(data: dict, module_dir: Path, groups: list) -> tuple[dict, list, list]:
    """Apply the derivation policy to one existing contract.

    Returns (refreshed_data, changed_fields, violations). Violations are
    hand-authored prose fields with no recorded freeze — the caller must not
    write the file until a human records the freeze or restores derived form.
    """
    fresh = derive(module_dir, groups)
    freeze = set(data.get("derivation_freeze") or {})
    refreshed = dict(data)
    changed: list[str] = []
    violations: list[str] = []

    # process_description is machine-owned (description-refresh lineage,
    # task-23ebc30b): always refreshed when a write happens, though only
    # non-description fields are guard-enforced in this pass.
    description = derive_process_description(groups)
    if data.get("process_description") != description:
        refreshed["process_description"] = description
        changed.append("process_description")

    if "inputs" in freeze:
        final_inputs = data.get("inputs") or []
    else:
        merged = merge_inputs(data.get("inputs") or [], fresh["inputs"])
        if merged != (data.get("inputs") or []):
            refreshed["inputs"] = merged
            changed.append("inputs")
        final_inputs = refreshed.get("inputs") or []

    if "input_audit" not in freeze:
        input_names = [
            row["name"] for row in final_inputs if isinstance(row, dict) and row.get("name")
        ]
        merged_audit = merge_input_audit(data.get("input_audit") or [], input_names)
        if merged_audit != (data.get("input_audit") or []):
            refreshed["input_audit"] = merged_audit
            changed.append("input_audit")

    for field in PROSE_DERIVED_FIELDS:
        if field in freeze:
            continue
        if data.get(field) == fresh[field]:
            continue
        if _prose_detector(field, module_dir.name)(data.get(field)):
            refreshed[field] = fresh[field]
            changed.append(field)
        else:
            violations.append(
                f"{field} is hand-authored but not recorded in derivation_freeze"
            )

    return refreshed, changed, violations


def derive_flow(groups: list) -> list[dict]:
    """Build the module-level `flow` list from grammar-carrying stages.

    A stage becomes a flow step only when the full sentence is declared
    (subject + verb + object). Steps are numbered in registration order
    across the module's function groups; group_name records provenance.
    """
    flow: list[dict] = []
    for g in groups:
        for s in g.stages:
            if not (s.subject and s.verb and s.object):
                continue
            flow.append(
                {
                    "step": len(flow) + 1,
                    "id": s.id,
                    "subject": s.subject,
                    "verb": s.verb,
                    "object": s.object,
                    "ui_component": s.ui_component or None,
                    "next_condition": s.next_condition or None,
                    "group_name": g.group_name,
                }
            )
    return flow


def derive(module_dir: Path, groups: list) -> dict:
    """Build one module_contract.json dict from a module's FGC groups."""
    mod = module_dir.name

    inputs = derive_inputs(groups)

    routes = sorted({r for g in groups for r in g.allowed_routes})
    prefixes = sorted({p for g in groups for p in g.allowed_prefixes})
    outputs = sorted({o for g in groups for o in g.outputs})
    group_names = ", ".join(g.group_name for g in groups)

    where = ", ".join(routes) if routes else f"app.modules.{mod} function outputs"
    if prefixes:
        where += f" (prefixes: {', '.join(prefixes)})"

    return {
        "module_name": humanize(mod),
        "layout": (
            f"app/modules/{mod}/ — {len(groups)} registered function groups "
            f"({group_names}). Derived record: page layout not yet described."
        ),
        "inputs": inputs,
        "input_audit": [
            {
                "input_name": row["name"],
                "source": "other",
                "note": GENERIC_AUDIT_NOTE,
            }
            for row in inputs
        ],
        "preview_state": None,
        "review_state": None,
        "output_type": "other",
        "output_how": (
            f"Registered function groups return named outputs "
            f"({', '.join(outputs[:8])}{'…' if len(outputs) > 8 else ''}) "
            f"via the module's routes/services."
        ),
        "output_where": where,
        "output_why": (
            f"Serves the {humanize(mod)} functions declared in its "
            f"FunctionGroupContracts."
        ),
        "process_description": derive_process_description(groups),
        "process_context": (
            f"Derived record. Invoked via the {mod} module's registered "
            f"routes and dependencies."
        ),
        "narrative_events": [],
        "flow": derive_flow(groups),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--write",
        action="store_true",
        help="write missing files and refresh machine-owned fields (default: dry run)",
    )
    ap.add_argument("--dry-run", action="store_true", help="report only (default)")
    ap.add_argument("--only", nargs="*", default=None, help="limit to module dirs")
    ap.add_argument(
        "--sync-flow",
        nargs="*",
        default=None,
        help="update only the `flow` key in existing module_contract.json files",
    )
    args = ap.parse_args()

    from pydantic import ValidationError

    from app.core.contract_loader import load_all_contracts
    from app.core.module_contract import ModuleContract
    from app.core.module_contracts import contract_registry

    load_all_contracts()
    by_module: dict[str, list] = {}
    for c in contract_registry.list_contracts():
        by_module.setdefault(c.module, []).append(c)

    if args.sync_flow is not None:
        synced, unchanged, skipped, errors = [], [], [], []
        for module_dir in sorted(MODULES_DIR.iterdir()):
            if not module_dir.is_dir():
                continue
            mod = module_dir.name
            if args.sync_flow and mod not in args.sync_flow:
                continue
            if mod in NO_TOUCH_MODULES:
                skipped.append((mod, "NO-TOUCH module — excluded"))
                continue
            target = module_dir / "module_contract.json"
            if not target.exists():
                errors.append((mod, "no module_contract.json to sync"))
                continue
            groups = by_module.get(mod, [])
            data = json.loads(target.read_text(encoding="utf-8"))
            flow = derive_flow(groups)
            if data.get("flow") == flow:
                unchanged.append(mod)
                continue
            data["flow"] = flow
            try:
                ModuleContract.model_validate(data)
            except Exception as exc:
                errors.append((mod, f"synced contract fails schema: {exc}"))
                continue
            write_contract_json(target, data)
            synced.append(mod)
        print(
            f"flow synced: {len(synced)}  unchanged: {len(unchanged)}  "
            f"skipped: {len(skipped)}  errors: {len(errors)}"
        )
        for m in synced:
            print(f"  SYNCED {m}")
        for m, why in skipped:
            print(f"  SKIP   {m}: {why}")
        for m, why in errors:
            print(f"  ERROR  {m}: {why}")
        return 1 if errors else 0

    written, skipped, would_write = [], [], []
    refreshed, would_refresh, current = [], [], []
    violations_found = []
    for module_dir in sorted(MODULES_DIR.iterdir()):
        if not module_dir.is_dir():
            continue
        mod = module_dir.name
        if args.only and mod not in args.only:
            continue
        # NO-TOUCH module — never write into onboarding without Brad's OK.
        if mod in NO_TOUCH_MODULES:
            skipped.append((mod, "NO-TOUCH module — excluded"))
            continue

        target = module_dir / "module_contract.json"
        groups = by_module.get(mod)
        if target.exists():
            if not groups:
                skipped.append((mod, "module_contract.json exists; no FunctionGroupContracts"))
                continue
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
                skipped.append((mod, f"existing module_contract.json unreadable: {exc}"))
                continue
            if not isinstance(existing, dict):
                skipped.append((mod, "existing module_contract.json is not a JSON object"))
                continue

            data, changed, violations = refresh_existing_contract(existing, module_dir, groups)
            if violations:
                violations_found.append((mod, violations))
                continue
            if not changed:
                current.append(mod)
                continue
            try:
                ModuleContract.model_validate(data)
            except ValidationError as exc:
                skipped.append((mod, f"refreshed contract fails schema: {exc}"))
                continue

            if args.write:
                write_contract_json(target, data)
                refreshed.append((mod, changed))
            else:
                would_refresh.append((mod, changed))
            continue

        if not groups:
            skipped.append((mod, "no FunctionGroupContracts"))
            continue

        data = derive(module_dir, groups)
        # Validate against the real schema before offering to write.
        try:
            ModuleContract.model_validate(data)
        except ValidationError as exc:
            skipped.append((mod, f"derived contract fails schema: {exc}"))
            continue

        if args.write:
            write_contract_json(target, data)
            written.append(mod)
        else:
            would_write.append(mod)

    print(
        f"written: {len(written)}  would-write: {len(would_write)}  "
        f"refreshed: {len(refreshed)}  would-refresh: {len(would_refresh)}  "
        f"current: {len(current)}  policy-violations: {len(violations_found)}  "
        f"skipped: {len(skipped)}"
    )
    for m in written:
        print(f"  WROTE  {m}")
    for m, fields in refreshed:
        print(f"  REFRESH  {m}: {', '.join(fields)}")
    for m in would_write[:40]:
        print(f"  WOULD  {m}")
    if len(would_write) > 40:
        print(f"  … and {len(would_write) - 40} more")
    for m, fields in would_refresh[:40]:
        print(f"  WOULD-REFRESH  {m}: {', '.join(fields)}")
    if len(would_refresh) > 40:
        print(f"  … and {len(would_refresh) - 40} more stale contracts")
    for m, violations in violations_found:
        for v in violations:
            print(f"  VIOLATION  {m}: {v}")
    for m, why in skipped:
        print(f"  SKIP   {m}: {why}")
    return 1 if violations_found else 0


if __name__ == "__main__":
    raise SystemExit(main())
