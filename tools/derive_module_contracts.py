"""Derive module_contract.json files from registered FunctionGroupContracts.

Implements the SEMPTIFY_BUILD_CONTRACT [AMENDED] rule: where fields overlap,
module contract data is generated from the registered runtime contract rather
than independently hand-authored.

What is derived (real data from FunctionGroupContract):
- module_name: humanized module dir name
- inputs: merged across the module's function groups; `name?` marks optional
- input_audit: one entry per input (source "other" — real source not in FGC)
- output_how / output_where: from allowed_routes / allowed_prefixes
- process_description: concatenated group descriptions

What is honestly generic (FGC has no data for it):
- layout, output_why, process_context — marked "Derived record" so a human
  can polish them later without mistaking them for authored content
- output_type: "other" — the FGC schema has no output classification
- preview_state / review_state: left null (only required for
  ui_state_change/notification output types)
- narrative_events: empty — verbs cannot be derived from FGC data

In normal derivation mode, existing module_contract.json files are not
rewritten wholesale. Write mode refreshes only process_description from the
registered FunctionGroupContract descriptions and preserves hand-polished
non-derived fields. The onboarding module remains excluded from normal
derive/write passes.

flow: derived from ContractStage grammar fields (subject/verb/object/
next_condition/ui_component). A stage contributes a flow step only when it
carries the full sentence (subject + verb + object all set).

Usage (from module root, venv311):
    python tools/derive_module_contracts.py --dry-run          # report only
    python tools/derive_module_contracts.py --only journal vault
    python tools/derive_module_contracts.py --write            # write missing,
                                                             # refresh descriptions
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


def humanize(dirname: str) -> str:
    return dirname.replace("_", " ").replace("-", " ").title()


def derive_process_description(groups: list) -> str:
    """Concatenate the canonical FunctionGroupContract descriptions."""
    return " ".join(g.description.strip() for g in groups if g.description)


def refresh_process_description(data: dict, groups: list) -> tuple[dict, bool]:
    """Return contract data with only the derived description refreshed."""
    description = derive_process_description(groups)
    if data.get("process_description") == description:
        return data, False
    refreshed = dict(data)
    refreshed["process_description"] = description
    return refreshed, True


def write_contract_json(target: Path, data: dict) -> None:
    """Write one contract with stable LF line endings across platforms."""
    target.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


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

    # Merge inputs across groups; `name?` = optional in that group.
    # required=True only when the input is non-optional everywhere it appears.
    inputs: dict[str, bool] = {}
    for g in groups:
        for raw in g.inputs:
            optional = raw.endswith("?")
            name = (raw[:-1] if optional else raw).strip()
            if not name:
                continue
            inputs[name] = inputs.get(name, True) and not optional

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
        "inputs": [
            {"name": n, "type": "field", "required": req}
            for n, req in sorted(inputs.items())
        ],
        "input_audit": [
            {
                "input_name": n,
                "source": "other",
                "note": "Derived from FunctionGroupContract; real input source "
                "not yet recorded.",
            }
            for n in sorted(inputs)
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
        help="write missing files and refresh stale descriptions (default: dry run)",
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
        synced, unchanged, errors = [], [], []
        for module_dir in sorted(MODULES_DIR.iterdir()):
            if not module_dir.is_dir():
                continue
            mod = module_dir.name
            if args.sync_flow and mod not in args.sync_flow:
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
            target.write_text(
                json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            synced.append(mod)
        print(f"flow synced: {len(synced)}  unchanged: {len(unchanged)}  errors: {len(errors)}")
        for m in synced:
            print(f"  SYNCED {m}")
        for m, why in errors:
            print(f"  ERROR  {m}: {why}")
        return 1 if errors else 0

    written, skipped, would_write = [], [], []
    refreshed, would_refresh, descriptions_current = [], [], []
    for module_dir in sorted(MODULES_DIR.iterdir()):
        if not module_dir.is_dir():
            continue
        mod = module_dir.name
        if args.only and mod not in args.only:
            continue
        # NO-TOUCH module — never write into onboarding without Brad's OK.
        if mod == "onboarding":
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

            data, changed = refresh_process_description(existing, groups)
            if not changed:
                descriptions_current.append(mod)
                continue
            try:
                ModuleContract.model_validate(data)
            except ValidationError as exc:
                skipped.append((mod, f"refreshed contract fails schema: {exc}"))
                continue

            if args.write:
                write_contract_json(target, data)
                refreshed.append(mod)
            else:
                would_refresh.append(mod)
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
        f"descriptions-refreshed: {len(refreshed)}  "
        f"descriptions-would-refresh: {len(would_refresh)}  "
        f"descriptions-current: {len(descriptions_current)}  skipped: {len(skipped)}"
    )
    for m in written:
        print(f"  WROTE  {m}")
    for m in refreshed:
        print(f"  REFRESH  {m}")
    for m in would_write[:40]:
        print(f"  WOULD  {m}")
    if len(would_write) > 40:
        print(f"  … and {len(would_write) - 40} more")
    for m in would_refresh[:40]:
        print(f"  WOULD-REFRESH  {m}")
    if len(would_refresh) > 40:
        print(f"  … and {len(would_refresh) - 40} more stale descriptions")
    for m, why in skipped:
        print(f"  SKIP   {m}: {why}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
