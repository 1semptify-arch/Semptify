"""Regression tests for tools/derive_module_contracts.py."""

import json
import sys

import pytest

import app.core.contract_loader as contract_loader
import tools.derive_module_contracts as derive_tool
from app.core.module_contracts import FunctionGroupContract, contract_registry


@pytest.fixture(scope="function", autouse=True)
async def setup_test_database(tmp_path):
    """Shadow the canonical conftest database fixture for these pure unit tests."""
    yield


def _group(module: str, description: str, group_name: str = "test_group") -> FunctionGroupContract:
    return FunctionGroupContract(
        module=module,
        group_name=group_name,
        title="Test Group",
        description=description,
        inputs=("input_one",),
        outputs=("output_one",),
        dependencies=(),
    )


def _module_contract_data(process_description: str) -> dict:
    return {
        "module_name": "Alpha",
        "layout": "hand-polished layout",
        "inputs": [],
        "input_audit": [],
        "preview_state": None,
        "review_state": None,
        "output_type": "other",
        "output_how": "hand-polished output mechanism",
        "output_where": "hand-polished output destination",
        "output_why": "hand-polished output purpose",
        "process_description": process_description,
        "process_context": "hand-polished context",
        "narrative_events": [],
        "flow": [],
    }


def _write_module_contract(module_dir, data: dict) -> None:
    (module_dir / "module_contract.json").write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _prepare_cli(monkeypatch, tmp_path, contracts: list[FunctionGroupContract]):
    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    monkeypatch.setattr(derive_tool, "MODULES_DIR", modules_dir)
    monkeypatch.setattr(
        contract_loader,
        "load_all_contracts",
        lambda *args, **kwargs: {"loaded": 0, "failed": 0, "skipped": 0},
    )
    monkeypatch.setattr(contract_registry, "list_contracts", lambda: list(contracts))
    return modules_dir


def _run_cli(monkeypatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["derive_module_contracts.py", *args])
    return derive_tool.main()


def test_dry_run_reports_stale_description_without_writing(monkeypatch, tmp_path, capsys):
    contracts = [_group("alpha", "Canonical alpha description.")]
    modules_dir = _prepare_cli(monkeypatch, tmp_path, contracts)
    alpha = modules_dir / "alpha"
    alpha.mkdir()
    original = _module_contract_data("stale alpha description")
    _write_module_contract(alpha, original)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "descriptions-would-refresh: 1" in out
    assert json.loads((alpha / "module_contract.json").read_text(encoding="utf-8")) == original


def test_write_refreshes_description_preserves_other_fields_and_skips_onboarding(
    monkeypatch, tmp_path, capsys
):
    contracts = [
        _group("alpha", "Canonical alpha description."),
        _group("newmod", "Canonical new module description."),
        _group("onboarding", "Canonical onboarding description."),
    ]
    modules_dir = _prepare_cli(monkeypatch, tmp_path, contracts)

    alpha = modules_dir / "alpha"
    alpha.mkdir()
    alpha_data = _module_contract_data("stale alpha description")
    alpha_data["narrative_events"] = [
        {
            "verb": "saved",
            "object": "the record",
            "context_clause": "because the tenant confirmed it",
        }
    ]
    _write_module_contract(alpha, alpha_data)

    (modules_dir / "newmod").mkdir()

    onboarding = modules_dir / "onboarding"
    onboarding.mkdir()
    onboarding_data = _module_contract_data("hand-maintained onboarding description")
    _write_module_contract(onboarding, onboarding_data)

    assert _run_cli(monkeypatch, "--write") == 0

    out = capsys.readouterr().out
    assert "descriptions-refreshed: 1" in out
    assert "NO-TOUCH module" in out

    alpha_written_bytes = (alpha / "module_contract.json").read_bytes()
    assert b"\r\n" not in alpha_written_bytes
    alpha_written = json.loads(alpha_written_bytes.decode("utf-8"))
    assert alpha_written["process_description"] == "Canonical alpha description."
    assert alpha_written["layout"] == "hand-polished layout"
    assert alpha_written["output_how"] == "hand-polished output mechanism"
    assert alpha_written["narrative_events"] == alpha_data["narrative_events"]

    newmod_written = json.loads((modules_dir / "newmod" / "module_contract.json").read_text(encoding="utf-8"))
    assert newmod_written["process_description"] == "Canonical new module description."

    onboarding_written = json.loads((onboarding / "module_contract.json").read_text(encoding="utf-8"))
    assert onboarding_written == onboarding_data


def test_canonical_description_edit_is_picked_up_on_next_write(monkeypatch, tmp_path, capsys):
    contracts = [_group("alpha", "First canonical description.")]
    modules_dir = _prepare_cli(monkeypatch, tmp_path, contracts)
    alpha = modules_dir / "alpha"
    alpha.mkdir()
    _write_module_contract(alpha, _module_contract_data("stale alpha description"))

    assert _run_cli(monkeypatch, "--write") == 0
    first_written = json.loads((alpha / "module_contract.json").read_text(encoding="utf-8"))
    assert first_written["process_description"] == "First canonical description."

    capsys.readouterr()
    contracts[:] = [_group("alpha", "Edited canonical description.")]
    assert _run_cli(monkeypatch, "--write") == 0

    second_written = json.loads((alpha / "module_contract.json").read_text(encoding="utf-8"))
    assert second_written["process_description"] == "Edited canonical description."
    out = capsys.readouterr().out
    assert "descriptions-refreshed: 1" in out
