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


def test_write_contract_json_uses_platform_stable_utf8_lf_bytes(monkeypatch, tmp_path):
    derive = _load_derive_module()
    target = tmp_path / "module_contract.json"
    payload = {"module_name": "Café — alpha", "nested": ["one", "two"]}
    expected = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    written_blobs = []
    real_write_bytes = Path.write_bytes

    def recording_write_bytes(self, data):
        written_blobs.append(data)
        return real_write_bytes(self, data)

    def forbidden_write_text(*args, **kwargs):
        raise AssertionError("contract JSON must not use platform-translated text writes")

    monkeypatch.setattr(Path, "write_bytes", recording_write_bytes)
    monkeypatch.setattr(Path, "write_text", forbidden_write_text)

    derive.write_contract_json(target, payload)

    assert written_blobs == [expected]
    assert target.read_bytes() == expected
    assert target.read_bytes().endswith(b"\n")
    assert b"\r\n" not in target.read_bytes()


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
    synced_raw = demo_contract.read_bytes()
    assert b"\r\n" not in synced_raw
    assert synced_raw.endswith(b"\n")
    assert not synced_raw.endswith(b"\r\n")
    synced_data = json.loads(synced_raw.decode("utf-8"))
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


def test_write_creates_missing_contract_as_lf_bytes(monkeypatch, tmp_path, capsys):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    alpha_dir = modules_root / "alpha"
    alpha_dir.mkdir(parents=True)
    target = alpha_dir / "module_contract.json"

    result = _run_derive(
        derive,
        monkeypatch,
        modules_root,
        ["--write", "--only", "alpha"],
        [_group("alpha")],
    )

    assert result == 0
    raw = target.read_bytes()
    assert b"\r\n" not in raw
    assert raw.endswith(b"\n")
    assert not raw.endswith(b"\r\n")
    data = json.loads(raw.decode("utf-8"))
    assert data["module_name"] == "Alpha"
    assert data["process_description"] == (
        "Registered alpha contract used by the sync-flow regression tests."
    )
    assert data["flow"][0]["group_name"] == "alpha_sync"
    output = capsys.readouterr().out
    assert "written: 1" in output
    assert "WROTE  alpha" in output


# ---------------------------------------------------------------------------
# Derivation policy for existing contracts (task-25d3a341)
# ---------------------------------------------------------------------------


def _inputs_group(module: str, inputs: tuple[str, ...], group_name: str | None = None) -> FunctionGroupContract:
    return FunctionGroupContract(
        module=module,
        group_name=group_name or f"{module}_group",
        title=f"{module} group",
        description=f"Canonical {module} description.",
        inputs=inputs,
        outputs=("result",),
        dependencies=(),
    )


def _generated_layout(module_dir_name: str, count: int, group_names: str) -> str:
    return (
        f"app/modules/{module_dir_name}/ — {count} registered function groups "
        f"({group_names}). Derived record: page layout not yet described."
    )


def test_merge_inputs_preserves_annotations_and_drops_removed():
    derive = _load_derive_module()
    derived_rows = [
        {"name": "kept", "type": "field", "required": True},
        {"name": "new_input", "type": "field", "required": False},
    ]
    existing = [
        {"name": "kept", "type": "string (enum)", "expected_size": "short", "required": False, "note": "human note"},
        {"name": "removed_input", "type": "field", "required": True},
    ]

    merged = derive.merge_inputs(existing, derived_rows)

    assert [row["name"] for row in merged] == ["kept", "new_input"]
    kept = merged[0]
    assert kept["required"] is True  # machine-owned flag corrected
    assert kept["type"] == "string (enum)"  # human annotation preserved
    assert kept["expected_size"] == "short"
    assert kept["note"] == "human note"
    assert merged[1] == {"name": "new_input", "type": "field", "required": False}


def test_merge_input_audit_preserves_source_note_and_covers_exactly():
    derive = _load_derive_module()
    existing = [
        {"input_name": "kept", "source": "typed", "note": "tenant types it"},
        {"input_name": "gone", "source": "upload", "note": "stale row"},
    ]

    merged = derive.merge_input_audit(existing, ["kept", "new_input"])

    assert [row["input_name"] for row in merged] == ["kept", "new_input"]
    assert merged[0]["source"] == "typed"
    assert merged[0]["note"] == "tenant types it"
    assert merged[1]["source"] == "other"
    assert "real input source not yet recorded" in merged[1]["note"]


def test_output_where_shape_detection():
    derive = _load_derive_module()
    assert derive.is_derived_output_where("app.modules.alpha function outputs", "alpha")
    assert derive.is_derived_output_where("/api/x, /api/y (prefixes: /api)", "alpha")
    assert derive.is_derived_output_where("/api/x", "alpha")
    assert not derive.is_derived_output_where(
        "Tenant's cloud vault — Semptify servers hold no documents.", "alpha"
    )
    assert not derive.is_derived_output_where(
        "data/composer_resources.json on disk; read by the Composer.", "alpha"
    )


def _write_payload_contract(modules_root: Path, module_name: str, payload: dict) -> Path:
    module_dir = modules_root / module_name
    module_dir.mkdir(parents=True)
    target = module_dir / "module_contract.json"
    target.write_bytes((json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return target


def _refresh_payload(module_name: str, layout: str, **overrides) -> dict:
    payload = _contract_payload(module_name)
    payload["layout"] = layout
    # Machine-current output fields for the _inputs_group shape (outputs=("result",),
    # no routes/prefixes), so tests isolate the field under test instead of
    # tripping unrelated hand-authored-prose violations.
    payload["output_how"] = (
        "Registered function groups return named outputs (result) via the module's routes/services."
    )
    payload["output_where"] = f"app.modules.{module_name} function outputs"
    payload.update(overrides)
    return payload


def test_write_refreshes_stale_generated_contract_preserving_human_annotations(
    monkeypatch, tmp_path, capsys
):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    groups = [_inputs_group("alpha", ("kept", "new_input?"))]

    payload = _refresh_payload(
        "alpha",
        _generated_layout("alpha", 0, "alpha_group"),
        inputs=[
            {"name": "kept", "type": "string (enum)", "expected_size": "short", "required": False, "note": "curated"},
            {"name": "removed_input", "type": "field", "required": True},
        ],
        input_audit=[
            {"input_name": "kept", "source": "dropdown", "note": "curated provenance"},
            {"input_name": "removed_input", "source": "typed", "note": "stale row"},
        ],
    )
    target = _write_payload_contract(modules_root, "alpha", payload)

    result = _run_derive(derive, monkeypatch, modules_root, ["--write", "--only", "alpha"], groups)

    assert result == 0
    raw = target.read_bytes()
    assert b"\r\n" not in raw
    assert raw.endswith(b"\n")
    assert not raw.endswith(b"\r\n")
    data = json.loads(raw.decode("utf-8"))

    # Layout group count/list refreshed from the live registry.
    assert "1 registered function groups (alpha_group)" in data["layout"]
    # inputs: registry names exactly, required flags derived, annotations preserved.
    assert [(row["name"], row["required"]) for row in data["inputs"]] == [
        ("kept", True),
        ("new_input", False),
    ]
    kept = data["inputs"][0]
    assert kept["type"] == "string (enum)"
    assert kept["expected_size"] == "short"
    assert kept["note"] == "curated"
    # input_audit: coverage exact, curated provenance preserved, new rows generic.
    assert [row["input_name"] for row in data["input_audit"]] == ["kept", "new_input"]
    audit_kept = data["input_audit"][0]
    assert audit_kept["source"] == "dropdown"
    assert audit_kept["note"] == "curated provenance"
    audit_new = data["input_audit"][1]
    assert audit_new["source"] == "other"
    # process_description is machine-owned and refreshed even on a scoped write.
    assert data["process_description"] == "Canonical alpha description."

    output = capsys.readouterr().out
    assert "refreshed: 1" in output
    assert "REFRESH  alpha" in output


def test_description_only_drift_refreshes_without_touching_human_owned_fields(
    monkeypatch, tmp_path, capsys
):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    groups = [_inputs_group("alpha", ("kept",))]
    narrative_event = {
        "verb": "saved",
        "object": "the record",
        "context_clause": "because the tenant confirmed it",
    }
    payload = _refresh_payload(
        "alpha",
        _generated_layout("alpha", 1, "alpha_group"),
        inputs=[{"name": "kept", "type": "field", "required": True}],
        input_audit=[{"input_name": "kept", "source": "typed", "note": "curated"}],
        process_description="stale alpha description",
        process_context="curated process context",
        output_why="curated output purpose",
        narrative_events=[narrative_event],
    )
    target = _write_payload_contract(modules_root, "alpha", payload)
    original_bytes = target.read_bytes()

    assert _run_derive(derive, monkeypatch, modules_root, ["--dry-run", "--only", "alpha"], groups) == 0
    dry_output = capsys.readouterr().out
    assert "would-refresh: 1" in dry_output
    assert target.read_bytes() == original_bytes

    assert _run_derive(derive, monkeypatch, modules_root, ["--write", "--only", "alpha"], groups) == 0
    write_output = capsys.readouterr().out
    assert "refreshed: 1" in write_output

    data = json.loads(target.read_bytes().decode("utf-8"))
    assert data["process_description"] == "Canonical alpha description."
    assert data["layout"] == payload["layout"]
    assert data["inputs"] == payload["inputs"]
    assert data["input_audit"] == payload["input_audit"]
    assert data["process_context"] == "curated process context"
    assert data["output_why"] == "curated output purpose"
    assert data["narrative_events"] == [narrative_event]


def test_hand_authored_prose_without_freeze_blocks_write_and_reports_violation(
    monkeypatch, tmp_path, capsys
):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    groups = [_inputs_group("alpha", ("kept",))]
    payload = _refresh_payload("alpha", "Hand-authored layout prose with no derived marker.")
    target = _write_payload_contract(modules_root, "alpha", payload)
    original_bytes = target.read_bytes()

    result = _run_derive(derive, monkeypatch, modules_root, ["--write", "--only", "alpha"], groups)

    assert result == 1
    assert target.read_bytes() == original_bytes  # violation blocks the write entirely
    output = capsys.readouterr().out
    assert "VIOLATION  alpha: layout is hand-authored but not recorded in derivation_freeze" in output


def test_frozen_prose_is_preserved_while_machine_fields_refresh(monkeypatch, tmp_path, capsys):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    groups = [_inputs_group("alpha", ("kept", "new_input"))]
    payload = _refresh_payload(
        "alpha",
        "Hand-authored layout prose, intentionally curated.",
        inputs=[{"name": "kept", "type": "field", "required": True}],
        input_audit=[{"input_name": "kept", "source": "typed", "note": "curated"}],
        derivation_freeze={"layout": "Hand-authored page layout documentation; curated 2026-12-13."},
    )
    target = _write_payload_contract(modules_root, "alpha", payload)

    result = _run_derive(derive, monkeypatch, modules_root, ["--write", "--only", "alpha"], groups)

    assert result == 0
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["layout"] == "Hand-authored layout prose, intentionally curated."
    assert data["derivation_freeze"]["layout"].startswith("Hand-authored")
    assert [row["name"] for row in data["inputs"]] == ["kept", "new_input"]
    output = capsys.readouterr().out
    assert "VIOLATION" not in output


def test_frozen_inputs_preserve_conceptual_rows(monkeypatch, tmp_path, capsys):
    derive = _load_derive_module()
    modules_root = tmp_path / "modules"
    groups = [_inputs_group("alpha", ("registry_param",))]
    conceptual_inputs = [
        {"name": "conceptual_document", "type": "VaultDocument record", "required": True},
    ]
    conceptual_audit = [
        {"input_name": "conceptual_document", "source": "auto_detect", "note": "found in the vault"},
    ]
    payload = _refresh_payload(
        "alpha",
        _generated_layout("alpha", 0, "alpha_group"),
        inputs=conceptual_inputs,
        input_audit=conceptual_audit,
        derivation_freeze={
            "inputs": "Module-concept inputs documented instead of FGC parameters — recorded exception.",
            "input_audit": "Audit covers the frozen conceptual inputs above.",
        },
    )
    target = _write_payload_contract(modules_root, "alpha", payload)

    result = _run_derive(derive, monkeypatch, modules_root, ["--write", "--only", "alpha"], groups)

    assert result == 0
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["inputs"] == conceptual_inputs
    assert data["input_audit"] == conceptual_audit
    # The generated-form layout still refreshes — freeze is per-field, not per-module.
    assert "1 registered function groups (alpha_group)" in data["layout"]


def test_assess_contract_classifies_drift_freeze_and_violations():
    derive = _load_derive_module()
    module_dir = Path("alpha")
    groups = [_inputs_group("alpha", ("kept", "new_input"))]

    stale = _refresh_payload(
        "alpha",
        _generated_layout("alpha", 0, "alpha_group"),
        inputs=[{"name": "kept", "type": "field", "required": True}],
        input_audit=[{"input_name": "kept", "source": "typed", "note": "x"}],
    )
    kinds = {(issue["field"], issue["kind"]) for issue in derive.assess_contract(stale, module_dir, groups)}
    assert ("inputs", "drift") in kinds
    assert ("input_audit", "drift") in kinds
    assert ("layout", "drift") in kinds

    frozen = dict(stale)
    frozen["derivation_freeze"] = {
        "inputs": "x",
        "input_audit": "x",
        "layout": "x",
    }
    assert derive.assess_contract(frozen, module_dir, groups) == []

    hand_authored = _refresh_payload("alpha", "Curated prose with no derived marker.")
    violation_kinds = {
        (issue["field"], issue["kind"]) for issue in derive.assess_contract(hand_authored, module_dir, groups)
    }
    assert ("layout", "unfrozen-hand-authored") in violation_kinds


def test_assess_contract_output_where_prose_is_violation_but_route_list_is_drift():
    derive = _load_derive_module()
    module_dir = Path("alpha")
    groups = [_inputs_group("alpha", ("kept",))]

    prose_where = _refresh_payload(
        "alpha",
        _generated_layout("alpha", 1, "alpha_group"),
        inputs=[{"name": "kept", "type": "field", "required": True}],
        input_audit=[{"input_name": "kept", "source": "typed", "note": "x"}],
        output_where="Tenant's cloud vault — nothing server-side.",
    )
    issues = derive.assess_contract(prose_where, module_dir, groups)
    assert ("output_where", "unfrozen-hand-authored") in {(i["field"], i["kind"]) for i in issues}

    # A bare route list is machine-shaped: refreshable drift, not a violation.
    machine_where = dict(prose_where)
    machine_where["output_where"] = "/api/old-route"
    machine_where["layout"] = _generated_layout("alpha", 1, "alpha_group")
    machine_where["inputs"] = [{"name": "kept", "type": "field", "required": True}]
    machine_where["input_audit"] = [{"input_name": "kept", "source": "typed", "note": "x"}]
    issues = derive.assess_contract(machine_where, module_dir, groups)
    kinds = {(i["field"], i["kind"]) for i in issues}
    assert ("output_where", "drift") in kinds
    assert not any(kind == "unfrozen-hand-authored" for _, kind in kinds)
