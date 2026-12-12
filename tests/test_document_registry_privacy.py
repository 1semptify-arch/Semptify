"""Privacy containment tests for the ephemeral document registry and legacy scrub tool."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.document_registry import (
    CustodyAction,
    DocumentRegistry,
    DocumentStatus,
    ForgeryIndicator,
    IntegrityStatus,
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """Registry privacy tests do not touch the database; skip the global schema setup."""
    yield


@pytest.fixture
def fresh_registry():
    """Reset the process-memory registry singleton without touching disk."""
    registry = DocumentRegistry()
    registry._documents = {}
    registry._case_index = {}
    registry._hash_index = {}
    registry._user_index = {}
    return registry


def test_registration_omits_sensitive_input_and_does_not_write_disk(fresh_registry, tmp_path):
    storage_dir = tmp_path / "server-registry"
    registry = DocumentRegistry(storage_dir=str(storage_dir))
    registry.storage_dir = storage_dir
    registry._documents = {}
    registry._case_index = {}
    registry._hash_index = {}
    registry._user_index = {}

    doc = registry.register_document(
        user_id="GUtenant001",
        content=b"synthetic tenant content",
        filename="SECRET-TENANT-FILENAME.pdf",
        mime_type="application/pdf",
        case_number="SECRET-CASE-123",
        intake_document_id="SECRET-INTAKE-ID",
        ip_address="192.0.2.10",
        device_info="SyntheticDevice/1.0",
    )
    registry.record_access(
        doc.document_id,
        actor="api_user@192.0.2.11",
        action=CustodyAction.ACCESSED,
        details="SECRET-TENANT-FREE-TEXT",
        ip_address="192.0.2.11",
    )
    assert doc.document_id.startswith("SEM-")
    assert doc.user_id == "GUtenant001"
    assert doc.original_filename == ""
    assert doc.case_number is None
    assert doc.intake_document_id is None
    assert doc.storage_path is None
    assert all(record.ip_address is None for record in doc.custody_chain)
    assert all(record.device_info is None for record in doc.custody_chain)
    assert doc.custody_chain[-1].actor == "api_user"
    assert "SECRET-TENANT-FREE-TEXT" not in {record.details for record in doc.custody_chain}
    assert not (storage_dir / "registry.json").exists()

    serialized = json.dumps(doc.to_dict(), sort_keys=True)
    for marker in (
        "SECRET-TENANT-FILENAME.pdf",
        "SECRET-CASE-123",
        "SECRET-INTAKE-ID",
        "192.0.2.10",
        "192.0.2.11",
        "SyntheticDevice/1.0",
        "SECRET-TENANT-FREE-TEXT",
    ):
        assert marker not in serialized


def test_registry_never_loads_or_writes_registry_json(tmp_path):
    storage_dir = tmp_path / "registry"
    storage_dir.mkdir()
    registry_file = storage_dir / "registry.json"
    original_contents = json.dumps({"SEM-2099-000001-AAAA": {"document_id": "SEM-2099-000001-AAAA"}})
    registry_file.write_text(original_contents, encoding="utf-8")

    registry = DocumentRegistry(storage_dir=str(storage_dir))
    registry.storage_dir = storage_dir
    registry._documents = {}
    registry._case_index = {}
    registry._hash_index = {}
    registry._user_index = {}
    registry._load_registry()

    assert registry._documents == {}
    assert registry_file.read_text(encoding="utf-8") == original_contents

    doc = registry.register_document(
        user_id="GUtenant001",
        content=b"memory only content",
        filename="memory-only.pdf",
        mime_type="application/pdf",
    )
    registry._save_registry()

    assert doc.document_id in registry._documents
    assert registry_file.read_text(encoding="utf-8") == original_contents


def test_duplicate_detection_is_scoped_to_the_same_tenant(fresh_registry):
    content = b"identical synthetic content"
    first = fresh_registry.register_document(
        user_id="GUtenant001", content=content, filename="first.pdf", mime_type="application/pdf"
    )
    other_tenant = fresh_registry.register_document(
        user_id="GUtenant002", content=content, filename="second.pdf", mime_type="application/pdf"
    )
    same_tenant_copy = fresh_registry.register_document(
        user_id="GUtenant001", content=content, filename="copy.pdf", mime_type="application/pdf"
    )

    assert other_tenant.is_duplicate is False
    assert other_tenant.status == DocumentStatus.ORIGINAL
    assert other_tenant.original_document_id is None
    assert same_tenant_copy.is_duplicate is True
    assert same_tenant_copy.status == DocumentStatus.COPY
    assert same_tenant_copy.original_document_id == first.document_id


def test_privacy_safe_metadata_verify_and_tamper_detection(fresh_registry):
    content = b"synthetic content for verification"
    doc = fresh_registry.register_document(
        user_id="GUtenant001",
        content=content,
        filename="SECRET-VERIFY-FILENAME.pdf",
        mime_type="application/pdf",
        case_number="SECRET-VERIFY-CASE",
    )

    assert fresh_registry.verify_integrity(doc.document_id, content) == IntegrityStatus.VERIFIED
    assert fresh_registry.verify_integrity(doc.document_id, content + b"tamper") == IntegrityStatus.TAMPERED


def test_legacy_enrichment_is_a_privacy_preserving_noop(fresh_registry):
    doc = fresh_registry.register_document(
        user_id="GUtenant001", content=b"enrich me", filename="secret.pdf", mime_type="application/pdf"
    )

    assert fresh_registry.enrich_document(
        document_id=doc.document_id,
        case_number="SECRET-ENRICH-CASE",
        ip_address="192.0.2.20",
        vault_metadata={"secret": "SECRET-VAULT-METADATA"},
    )

    stored = fresh_registry.get_document(doc.document_id)
    serialized = json.dumps(stored.to_dict(), sort_keys=True)
    assert stored.case_number is None
    assert "SECRET-ENRICH-CASE" not in serialized
    assert "192.0.2.20" not in serialized
    assert "SECRET-VAULT-METADATA" not in serialized


def test_memory_only_removal_cleans_indexes_and_duplicate_references(fresh_registry):
    content = b"removal test content"
    original = fresh_registry.register_document(
        user_id="GUtenant001", content=content, filename="original.pdf", mime_type="application/pdf"
    )
    duplicate = fresh_registry.register_document(
        user_id="GUtenant001", content=content, filename="copy.pdf", mime_type="application/pdf"
    )
    hash_key = fresh_registry._hash_key("GUtenant001", original.content_hash)

    assert fresh_registry._hash_index[hash_key] == original.document_id
    assert duplicate.document_id in fresh_registry.get_document(original.document_id).duplicate_ids

    assert fresh_registry.remove_document(duplicate.document_id) is True
    assert duplicate.document_id not in fresh_registry._documents
    assert fresh_registry._hash_index[hash_key] == original.document_id
    assert duplicate.document_id not in fresh_registry.get_document(original.document_id).duplicate_ids

    assert fresh_registry.remove_documents_for_user("GUtenant001") == 1
    assert original.document_id not in fresh_registry._documents
    assert hash_key not in fresh_registry._hash_index
    assert "GUtenant001" not in fresh_registry._user_index


def test_flag_reason_and_case_association_are_not_retained(fresh_registry):
    doc = fresh_registry.register_document(
        user_id="GUtenant001", content=b"flag me", filename="secret.pdf", mime_type="application/pdf"
    )

    assert fresh_registry.flag_document(
        doc.document_id,
        reason="SECRET-TENANT-FLAG-REASON",
        actor="GUtenant001",
        indicator=ForgeryIndicator.METADATA_TAMPERING,
    )
    assert fresh_registry.associate_case(doc.document_id, "SECRET-CASE-NUMBER", actor="GUtenant001") is False
    assert fresh_registry.get_documents_by_case("SECRET-CASE-NUMBER") == []

    stored = fresh_registry.get_document(doc.document_id)
    serialized = json.dumps(stored.to_dict(), sort_keys=True)
    assert stored.case_number is None
    assert "SECRET-TENANT-FLAG-REASON" not in serialized
    assert "SECRET-CASE-NUMBER" not in serialized
    assert all(alert.evidence is None for alert in stored.forgery_alerts)
    assert all(alert.affected_area is None for alert in stored.forgery_alerts)


def _synthetic_legacy_registry() -> dict:
    return {
        "SEM-2025-000001-ABCD": {
            "document_id": "SEM-2025-000001-ABCD",
            "user_id": "SECRET-TENANT-USER",
            "case_number": "SECRET-CASE-123",
            "original_filename": "SECRET-TENANT-FILENAME.pdf",
            "file_size": 123,
            "mime_type": "application/pdf",
            "content_hash": "a" * 64,
            "metadata_hash": "b" * 64,
            "combined_hash": "c" * 64,
            "status": "original",
            "integrity_status": "verified",
            "is_duplicate": False,
            "original_document_id": None,
            "duplicate_ids": [],
            "duplicate_count": 0,
            "forgery_alerts": [
                {
                    "indicator": "metadata_tampering",
                    "severity": "high",
                    "description": "SECRET-ALERT-DESCRIPTION",
                    "affected_area": "SECRET-AFFECTED-AREA",
                    "evidence": "SECRET-ALERT-EVIDENCE",
                    "detected_at": "2025-01-01T00:00:00+00:00",
                }
            ],
            "forgery_score": 0.5,
            "requires_review": True,
            "registered_at": "2025-01-01T00:00:00+00:00",
            "last_verified_at": None,
            "last_accessed_at": None,
            "custody_chain": [
                {
                    "timestamp": "2025-01-01T00:00:00+00:00",
                    "action": "received",
                    "actor": "api_user@192.0.2.10",
                    "details": "Document registered: SECRET-TENANT-FILENAME.pdf",
                    "ip_address": "192.0.2.10",
                    "device_info": "SyntheticAgent/1.0",
                    "integrity_hash": "c" * 64,
                }
            ],
            "versions": [
                {
                    "version": 1,
                    "timestamp": "2025-01-01T00:00:00+00:00",
                    "content_hash": "a" * 64,
                    "changes": "SECRET-VERSION-CHANGES",
                    "changed_by": "SECRET-TENANT-USER",
                }
            ],
            "current_version": 1,
            "storage_path": "SECRET/STORAGE/PATH",
            "intake_document_id": "SECRET-INTAKE-ID",
            "unexpected_tenant_note": "SECRET-UNKNOWN-FIELD",
        }
    }


def _scrub_script_path() -> Path:
    return Path(__file__).resolve().parents[1] / "scripts" / "scrub_document_registry.py"


def test_scrub_script_dry_run_and_output_use_only_synthetic_copy(tmp_path):
    source = tmp_path / "legacy-registry.json"
    output = tmp_path / "scrubbed-registry.json"
    source.write_text(json.dumps(_synthetic_legacy_registry()), encoding="utf-8")
    original_text = source.read_text(encoding="utf-8")
    script = _scrub_script_path()

    dry_run = subprocess.run(
        [sys.executable, str(script), str(source)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_run.returncode == 0, dry_run.stderr
    assert json.loads(dry_run.stdout)["mode"] == "dry-run"
    assert not output.exists()
    assert source.read_text(encoding="utf-8") == original_text

    written = subprocess.run(
        [sys.executable, str(script), str(source), "--output", str(output)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert written.returncode == 0, written.stderr
    assert output.exists()
    assert source.read_text(encoding="utf-8") == original_text

    scrubbed_text = output.read_text(encoding="utf-8")
    for marker in (
        "SECRET-TENANT-USER",
        "SECRET-CASE-123",
        "SECRET-TENANT-FILENAME.pdf",
        "SECRET-ALERT-DESCRIPTION",
        "SECRET-AFFECTED-AREA",
        "SECRET-ALERT-EVIDENCE",
        "192.0.2.10",
        "SyntheticAgent/1.0",
        "SECRET-VERSION-CHANGES",
        "SECRET/STORAGE/PATH",
        "SECRET-INTAKE-ID",
        "SECRET-UNKNOWN-FIELD",
    ):
        assert marker not in scrubbed_text

    scrubbed = json.loads(scrubbed_text)
    doc = scrubbed["SEM-2025-000001-ABCD"]
    assert doc["document_id"] == "SEM-2025-000001-ABCD"
    assert doc["content_hash"] == "a" * 64
    assert doc["privacy_scrubbed"] is True
    assert doc["user_id"] == "[redacted-user]"
    assert doc["original_filename"] == ""
    assert doc["case_number"] is None
    assert doc["custody_chain"][0]["ip_address"] is None
    assert doc["custody_chain"][0]["device_info"] is None
    assert doc["custody_chain"][0]["actor"] == "[redacted-actor]"


def test_scrub_script_requires_confirmation_for_in_place_and_then_scrubs_synthetic_copy(tmp_path):
    source = tmp_path / "legacy-registry.json"
    source.write_text(json.dumps(_synthetic_legacy_registry()), encoding="utf-8")
    original_text = source.read_text(encoding="utf-8")
    script = _scrub_script_path()

    refused = subprocess.run(
        [sys.executable, str(script), str(source), "--in-place"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 2
    assert source.read_text(encoding="utf-8") == original_text

    output_bypass = subprocess.run(
        [sys.executable, str(script), str(source), "--output", str(source), "--overwrite"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert output_bypass.returncode == 2
    assert source.read_text(encoding="utf-8") == original_text

    confirmed = subprocess.run(
        [sys.executable, str(script), str(source), "--in-place", "--confirm-in-place"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert confirmed.returncode == 0, confirmed.stderr
    scrubbed_text = source.read_text(encoding="utf-8")
    assert "SECRET-TENANT-FILENAME.pdf" not in scrubbed_text
    assert "192.0.2.10" not in scrubbed_text
    assert json.loads(scrubbed_text)["SEM-2025-000001-ABCD"]["privacy_scrubbed"] is True
