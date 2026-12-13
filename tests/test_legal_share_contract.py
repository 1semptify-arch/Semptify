"""Regression tests for the legal_share FunctionGroupContract input surface."""

import json
import os
from pathlib import Path

os.environ.setdefault("TESTING", "true")

import app.modules.legal_share.register  # noqa: F401 — executes the FGC registrations
from app.core.module_contracts import contract_registry
from app.modules.legal_share.router import ShareCreateRequest
from tools.derive_module_contracts import assess_contract, derive_inputs, merge_input_audit

REMAINING_CREATE_INPUTS = (
    "reviewer_contact",
    "include_notes",
    "deadline_ids",
    "include_summary",
)

CREATE_INPUT_AUDIT_EXPECTATIONS = {
    "reviewer_contact": ("typed", "contact detail"),
    "include_notes": ("toggle", "case notes"),
    "deadline_ids": ("dropdown", "calendar event"),
    "include_summary": ("toggle", "case summary"),
}


def test_ls_shares_declares_tenant_message_optional():
    contract = contract_registry.get("legal_share", "ls_shares")

    assert contract is not None
    assert "tenant_message?" in contract.inputs
    assert "tenant_message" not in contract.inputs


def test_ls_shares_declares_remaining_create_inputs_optional():
    contract = contract_registry.get("legal_share", "ls_shares")

    assert contract is not None
    for name in REMAINING_CREATE_INPUTS:
        assert f"{name}?" in contract.inputs
        assert name not in contract.inputs


def test_share_create_request_tenant_message_is_optional():
    field = ShareCreateRequest.model_fields["tenant_message"]

    assert not field.is_required()
    assert field.default is None


def test_share_create_request_remaining_inputs_have_truthful_defaults():
    request = ShareCreateRequest(reviewer_label="Reviewer", document_ids=["doc-001"])

    assert request.reviewer_contact is None
    assert request.include_notes is True
    assert request.deadline_ids == []
    assert request.include_summary is True


def test_derived_contract_preserves_tenant_message_and_its_audit_annotation():
    groups = [c for c in contract_registry.list_contracts() if c.module == "legal_share"]
    derived_rows = derive_inputs(groups)
    derived = next(row for row in derived_rows if row["name"] == "tenant_message")
    assert derived["required"] is False

    contract_path = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "modules"
        / "legal_share"
        / "module_contract.json"
    )
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    contract_row = next(row for row in data["inputs"] if row["name"] == "tenant_message")
    assert contract_row["required"] is False
    assert assess_contract(data, contract_path.parent, groups) == []

    audit_names = [row["name"] for row in data["inputs"]]
    audit_row = next(
        row
        for row in merge_input_audit(data["input_audit"], audit_names)
        if row["input_name"] == "tenant_message"
    )
    assert audit_row["source"] == "typed"
    assert "tenant's message" in audit_row["note"]
    assert "Stored verbatim" in audit_row["note"]


def test_derived_contract_preserves_remaining_create_inputs_and_audit_annotations():
    groups = [c for c in contract_registry.list_contracts() if c.module == "legal_share"]
    derived_rows = derive_inputs(groups)
    contract_path = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "modules"
        / "legal_share"
        / "module_contract.json"
    )
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    audit_names = [row["name"] for row in data["inputs"]]
    merged_audit = merge_input_audit(data["input_audit"], audit_names)

    for name, (source, note_fragment) in CREATE_INPUT_AUDIT_EXPECTATIONS.items():
        derived = next(row for row in derived_rows if row["name"] == name)
        assert derived["required"] is False

        contract_row = next(row for row in data["inputs"] if row["name"] == name)
        assert contract_row["required"] is False

        audit_row = next(row for row in merged_audit if row["input_name"] == name)
        assert audit_row["source"] == source
        assert note_fragment in audit_row["note"]

    assert assess_contract(data, contract_path.parent, groups) == []
