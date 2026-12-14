"""Regression tests for the module-contract guardrail check."""

import importlib.util
import json
import sys
from pathlib import Path

import app.core.module_contract as module_contract
from app.core.module_contract import ModuleContract, ModuleContractRegistry


def _load_module_contract_check():
    repo_root = Path(__file__).resolve().parents[1]
    tools_dir = repo_root / "tools"
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))

    module_path = repo_root / "tools" / "checks" / "module_contract_check.py"
    spec = importlib.util.spec_from_file_location("module_contract_check_under_test", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_index(index_path: Path, entries: list[dict]) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(
        json.dumps({"version": "1", "entries": entries}, indent=2) + "\n",
        encoding="utf-8",
    )


def _tree_snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file()
    }


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _assert_no_repo_write_target(generate_calls: list[Path | None], repo_root: Path) -> None:
    assert all(output_path is not None and not _is_inside(output_path, repo_root) for output_path in generate_calls)


def test_module_contract_check_detects_staleness_without_mutating_repo(monkeypatch, tmp_path):
    expected_entries = [
        {
            "module_path": "app.modules.demo",
            "contract_path": "app/modules/demo/module_contract.json",
            "module_name": "Demo",
            "output_type": "other",
            "has_preview_state": False,
            "has_review_state": False,
            "narrative_event_count": 0,
            "has_minimum_surface": False,
            "surface_total": 0,
            "surface_extra_count": 0,
        }
    ]
    contract = ModuleContract.model_validate(
        {
            "module_name": "Demo",
            "layout": "contract-test",
            "output_type": "other",
            "output_how": "test harness",
            "output_where": "test output",
            "output_why": "regression coverage",
            "process_description": "test process",
            "process_context": "test context",
        }
    )
    registry = ModuleContractRegistry(modules_root=tmp_path / "no-modules")
    registry.contracts["app.modules.demo"] = contract

    assert registry.build_index() == expected_entries
    generated_path = tmp_path / "generated-index.json"
    assert registry.generate_index(output_path=generated_path) == expected_entries
    assert json.loads(generated_path.read_text(encoding="utf-8")) == {
        "version": "1",
        "entries": expected_entries,
    }
    expected_bytes = (
        json.dumps({"version": "1", "entries": expected_entries}, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    assert generated_path.read_bytes() == expected_bytes

    def load_noop():
        return registry

    registry.load = load_noop
    generate_calls: list[Path | None] = []

    def generate_index_spy(output_path=None):
        generate_calls.append(output_path)
        return [dict(entry) for entry in expected_entries]

    registry.generate_index = generate_index_spy

    monkeypatch.setattr(
        module_contract,
        "validate_all_module_contracts",
        lambda: {"status": "pass", "loaded": ["app.modules.demo"], "violations": []},
    )
    monkeypatch.setattr(module_contract, "ModuleContractRegistry", lambda: registry)

    check = _load_module_contract_check()

    fresh_repo = tmp_path / "fresh-repo"
    fresh_index = fresh_repo / "docs" / "registry" / "module_contracts_index.json"
    _write_index(fresh_index, expected_entries)
    fresh_before = _tree_snapshot(fresh_repo)
    generate_calls.clear()

    fresh_result = check.run(repo_root=fresh_repo)

    assert fresh_result.passed, fresh_result.details or fresh_result.summary
    assert "up to date" in fresh_result.summary
    assert _tree_snapshot(fresh_repo) == fresh_before
    _assert_no_repo_write_target(generate_calls, fresh_repo)

    stale_repo = tmp_path / "stale-repo"
    stale_index = stale_repo / "docs" / "registry" / "module_contracts_index.json"
    stale_entries = [dict(expected_entries[0], module_name="Stale Demo")]
    _write_index(stale_index, stale_entries)
    stale_bytes = stale_index.read_bytes()
    stale_before = _tree_snapshot(stale_repo)
    generate_calls.clear()

    stale_result = check.run(repo_root=stale_repo)

    assert not stale_result.passed
    assert "stale" in stale_result.summary.lower()
    assert "stale" in stale_result.details.lower()
    assert stale_index.read_bytes() == stale_bytes
    assert _tree_snapshot(stale_repo) == stale_before
    _assert_no_repo_write_target(generate_calls, stale_repo)

    missing_repo = tmp_path / "missing-repo"
    missing_repo.mkdir()
    missing_index = missing_repo / "docs" / "registry" / "module_contracts_index.json"
    generate_calls.clear()

    missing_result = check.run(repo_root=missing_repo)

    assert not missing_result.passed
    assert "missing" in missing_result.details.lower()
    assert not missing_index.exists()
    assert list(missing_repo.rglob("*")) == []
    _assert_no_repo_write_target(generate_calls, missing_repo)


# ---------------------------------------------------------------------------
# Derivation drift enforcement (task-25d3a341)
# ---------------------------------------------------------------------------


def _demo_group():
    from app.core.module_contracts import FunctionGroupContract

    return FunctionGroupContract(
        module="demo",
        group_name="demo_group",
        title="Demo",
        description="Demo canonical description.",
        inputs=("alpha_input",),
        outputs=("result",),
        dependencies=(),
    )


def _demo_contract_payload(**overrides) -> dict:
    payload = {
        "module_name": "Demo",
        "layout": (
            "app/modules/demo/ — 1 registered function groups (demo_group). "
            "Derived record: page layout not yet described."
        ),
        "inputs": [{"name": "alpha_input", "type": "field", "required": True}],
        "input_audit": [
            {
                "input_name": "alpha_input",
                "source": "other",
                "note": "Derived from FunctionGroupContract; real input source not yet recorded.",
            }
        ],
        "preview_state": None,
        "review_state": None,
        "output_type": "other",
        "output_how": "Registered function groups return named outputs (result) via the module's routes/services.",
        "output_where": "app.modules.demo function outputs",
        "output_why": "Serves the Demo functions declared in its FunctionGroupContracts.",
        "process_description": "Demo canonical description.",
        "process_context": "Derived record. Invoked via the demo module's registered routes and dependencies.",
        "narrative_events": [],
    }
    payload.update(overrides)
    return payload


def _wire_demo_registry(monkeypatch, module_contract_payload: dict):
    """Monkeypatch the schema registry/index path and the live FGC registry so
    the check runs against exactly one demo module."""
    contract = ModuleContract.model_validate(module_contract_payload)
    registry = ModuleContractRegistry(modules_root=None)
    registry.contracts["app.modules.demo"] = contract
    registry.load = lambda: registry

    monkeypatch.setattr(
        module_contract,
        "validate_all_module_contracts",
        lambda: {"status": "pass", "loaded": ["app.modules.demo"], "violations": []},
    )
    monkeypatch.setattr(module_contract, "ModuleContractRegistry", lambda: registry)

    import app.core.contract_loader as contract_loader
    from app.core.module_contracts import contract_registry as fgc_registry

    monkeypatch.setattr(contract_loader, "load_all_contracts", lambda *a, **k: {"loaded": 1, "failed": 0})
    monkeypatch.setattr(fgc_registry, "list_contracts", lambda: [_demo_group()])

    return registry


def _write_demo_module(repo: Path, payload: dict) -> None:
    module_dir = repo / "app" / "modules" / "demo"
    module_dir.mkdir(parents=True)
    (module_dir / "module_contract.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def test_drift_check_fails_on_stale_inputs_and_unfrozen_prose(monkeypatch, tmp_path):
    payload = _demo_contract_payload(
        inputs=[],  # alpha_input missing — machine-owned drift
        input_audit=[],
        layout="Hand-authored prose with no freeze recorded.",
    )
    _wire_demo_registry(monkeypatch, payload)
    check = _load_module_contract_check()

    repo = tmp_path / "drift-repo"
    _write_demo_module(repo, payload)
    entries = ModuleContractRegistry(modules_root=None)
    contract = ModuleContract.model_validate(_demo_contract_payload())
    entries.contracts["app.modules.demo"] = contract
    _write_index(repo / "docs" / "registry" / "module_contracts_index.json", entries.build_index())

    result = check.run(repo_root=repo)

    assert not result.passed
    assert "derivation drift" in result.summary.lower()
    assert "demo" in result.details
    assert "inputs" in result.details
    assert "unfrozen-hand-authored" in result.details


def test_drift_check_passes_current_contract_and_honors_freeze(monkeypatch, tmp_path):
    check = _load_module_contract_check()

    # Compliant exactly-derived contract passes.
    payload = _demo_contract_payload()
    _wire_demo_registry(monkeypatch, payload)
    repo = tmp_path / "current-repo"
    _write_demo_module(repo, payload)
    entries = ModuleContractRegistry(modules_root=None)
    entries.contracts["app.modules.demo"] = ModuleContract.model_validate(_demo_contract_payload())
    _write_index(repo / "docs" / "registry" / "module_contracts_index.json", entries.build_index())

    result = check.run(repo_root=repo)
    assert result.passed, result.details or result.summary

    # The same hand-authored layout passes once the freeze is recorded.
    frozen_payload = _demo_contract_payload(
        layout="Hand-authored prose, intentionally curated.",
        derivation_freeze={"layout": "Curated page documentation; derivation would destroy it."},
    )
    _wire_demo_registry(monkeypatch, frozen_payload)
    frozen_repo = tmp_path / "frozen-repo"
    _write_demo_module(frozen_repo, frozen_payload)
    frozen_entries = ModuleContractRegistry(modules_root=None)
    frozen_entries.contracts["app.modules.demo"] = ModuleContract.model_validate(frozen_payload)
    _write_index(
        frozen_repo / "docs" / "registry" / "module_contracts_index.json",
        frozen_entries.build_index(),
    )

    frozen_result = check.run(repo_root=frozen_repo)
    assert frozen_result.passed, frozen_result.details or frozen_result.summary
