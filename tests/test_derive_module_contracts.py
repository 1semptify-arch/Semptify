"""Regression tests for tools/derive_module_contracts.py sync-flow writes."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

import app.core.contract_loader as contract_loader
from app.core import module_contracts
from app.core.module_contracts import ContractStage, FunctionGroupContract


def _load_derive_module():
    repo_root = Path(__file__).resolve().parents[1]
    module_path = repo_root / "tools" / "derive_module_contracts.py"
    spec = importlib.util.spec_from_file_location("derive_module_contracts_under_test", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _contract_payload(module_name: str) -> dict:
    return {
        "module_name": module_name.replace("_", " ").title(),
        "layout": "sync-flow regression test",
        "flow": [],
        "inputs": [],
        "input_audit": [],
        "preview_state": None,
        "review_state": None,
        "output_type": "other",
        "output_how": "test harness output",
        "output_where": "test harness",
        "output_why": "regression coverage",
        "process_description": f"Existing {module_name} contract.",
        "process_context": "test context",
        "narrative_events": [],
    }


def _write_contract(modules_root: Path, module_name: str) -> Path:
    module_dir = modules_root / module_name
    module_dir.mkdir(parents=True)
    target = module_dir / "module_contract.json"
    blob = json.dumps(_contract_payload(module_name), indent=2, ensure_ascii=False) + "\n"
    target.write_bytes(blob.encode("utf-8"))
    return target


def _group(module: str) -> FunctionGroupContract:
    return FunctionGroupContract(
        module=module,
        group_name=f"{module}_sync",
        title=f"{module} sync test",
        description=f"Registered {module} contract used by the sync-flow regression tests.",
        inputs=(),
        outputs=("module_contract_flow",),
        dependencies=(),
        stages=(
            ContractStage(
                id=f"{module}_write",
                label="Write flow",
                action="Write flow",
                subject="system",
                verb="updates",
                object="module_contract_flow",
                next_condition="contract_valid == true",
                ui_component="contract_editor",
            ),
        ),
    )


def _run_derive(derive, monkeypatch, modules_root: Path, argv: list[str], groups: list[FunctionGroupContract]) -> int:
    monkeypatch.setattr(derive, "MODULES_DIR", modules_root)
    monkeypatch.setattr(contract_loader, "load_all_contracts", lambda: {})
    monkeypatch.setattr(module_contracts.contract_registry, "list_contracts", lambda: groups)
    monkeypatch.setattr(sys, "argv", ["derive_module_contracts.py", *argv])
    return derive.main()


@pytest.mark.parametrize("contract_exists", [True, False])
def test_sync_flow_never_writes_onboarding_even_when_explicitly_named(
    monkeypatch, tmp_path, capsys, contract_exists
):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    if contract_exists:
        onboarding_contract = _write_contract(modules_root, "onboarding")
        original_bytes = onboarding_contract.read_bytes()
    else:
        onboarding_dir = modules_root / "onboarding"
        onboarding_dir.mkdir(parents=True)
        onboarding_contract = onboarding_dir / "module_contract.json"
        original_bytes = None

    result = _run_derive(
        derive,
        monkeypatch,
        modules_root,
        ["--sync-flow", "onboarding"],
        [_group("onboarding")],
    )

    assert result == 0
    if contract_exists:
        assert onboarding_contract.read_bytes() == original_bytes
    else:
        assert not onboarding_contract.exists()
    output = capsys.readouterr().out
    assert "skipped: 1" in output
    assert "SKIP   onboarding: NO-TOUCH module — excluded" in output
    assert "SYNCED onboarding" not in output
    assert "ERROR  onboarding" not in output


def test_sync_flow_updates_legitimate_module_while_skipping_onboarding(monkeypatch, tmp_path, capsys):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    demo_contract = _write_contract(modules_root, "demo")
    onboarding_contract = _write_contract(modules_root, "onboarding")
    onboarding_original_bytes = onboarding_contract.read_bytes()
    groups = [_group("demo"), _group("onboarding")]

    result = _run_derive(
        derive,
        monkeypatch,
        modules_root,
        ["--sync-flow"],
        groups,
    )

    assert result == 0
    synced_data = json.loads(demo_contract.read_text(encoding="utf-8"))
    assert synced_data["process_description"] == "Existing demo contract."
    assert synced_data["flow"] == [
        {
            "step": 1,
            "id": "demo_write",
            "subject": "system",
            "verb": "updates",
            "object": "module_contract_flow",
            "ui_component": "contract_editor",
            "next_condition": "contract_valid == true",
            "group_name": "demo_sync",
        }
    ]
    assert onboarding_contract.read_bytes() == onboarding_original_bytes
    output = capsys.readouterr().out
    assert "flow synced: 1  unchanged: 0  skipped: 1  errors: 0" in output
    assert "SYNCED demo" in output
    assert "SKIP   onboarding: NO-TOUCH module — excluded" in output
