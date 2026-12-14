"""Privacy regression coverage for file-backed audit events."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.audit_logger import AuditEvent, AuditEventType, AuditLogger, AuditSeverity, _sanitize_audit_text

SYNTHETIC_FILENAME = "synthetic-tenant-lease-2026.pdf"
SYNTHETIC_IP = "203.0.113.99"
SYNTHETIC_USER_AGENT = "SyntheticPrivacyProbe/1.0"
SYNTHETIC_CONTENT = "synthetic tenant document contents that must never persist"
FORBIDDEN_STRINGS = (SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT, SYNTHETIC_CONTENT)


@pytest.fixture
def isolated_audit_logger(tmp_path):
    """Give each test a file-backed AuditLogger without writing to the global audit file."""
    audit_log_logger = logging.getLogger("semptify.audit")
    previous_handlers = list(audit_log_logger.handlers)
    for handler in previous_handlers:
        audit_log_logger.removeHandler(handler)

    log_path = tmp_path / "audit.log"
    audit = AuditLogger(str(log_path))
    try:
        yield audit, log_path
    finally:
        for handler in list(audit_log_logger.handlers):
            if handler not in previous_handlers:
                audit_log_logger.removeHandler(handler)
                handler.close()
        for handler in previous_handlers:
            if handler not in audit_log_logger.handlers:
                audit_log_logger.addHandler(handler)


def _audit_entries(log_path: Path) -> list[dict]:
    entries = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entries.append(json.loads(line.split(" - ", 3)[3]))
    return entries


def _assert_no_forbidden_strings(text: str):
    for forbidden in FORBIDDEN_STRINGS:
        assert forbidden not in text


def _assert_no_sensitive_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = str(key).lower().replace("_", "").replace("-", "")
            assert normalized not in {
                "ip",
                "ipaddress",
                "useragent",
                "filename",
                "originalfilename",
                "documentcontent",
                "filecontent",
                "storagepath",
                "text",
            }
            _assert_no_sensitive_keys(child)
    elif isinstance(value, list):
        for child in value:
            _assert_no_sensitive_keys(child)


def test_document_upload_download_view_delete_log_scan_is_clean(isolated_audit_logger):
    audit, log_path = isolated_audit_logger

    audit.document_uploaded(
        "user-1",
        "doc-1",
        SYNTHETIC_FILENAME,
        1234,
        "pdf",
        SYNTHETIC_IP,
        SYNTHETIC_USER_AGENT,
        success=False,
        error=f"failed to store {SYNTHETIC_FILENAME} for {SYNTHETIC_USER_AGENT} at {SYNTHETIC_IP}",
    )
    audit.document_downloaded("user-1", "doc-1", SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT)
    audit.document_viewed("user-1", "doc-1", SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT)
    audit.document_deleted("user-1", "doc-1", SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT)

    persisted = log_path.read_text(encoding="utf-8")
    _assert_no_forbidden_strings(persisted)
    assert '"ip_address"' not in persisted
    assert '"user_agent"' not in persisted
    assert '"filename"' not in persisted

    entries = _audit_entries(log_path)
    assert [entry["action"] for entry in entries] == ["upload", "download", "view", "delete"]
    assert all(entry["user_id"] == "user-1" for entry in entries)
    assert all(entry["resource_id"] == "doc-1" for entry in entries)
    assert entries[0]["details"] == {"file_size": 1234, "file_type": "pdf"}
    assert all(entry["details"] == {} for entry in entries[1:])
    assert all("timestamp" in entry for entry in entries)


def test_direct_event_scrubs_nested_sensitive_details_before_memory_or_export():
    event = AuditEvent(
        event_type=AuditEventType.SECURITY_VIOLATION,
        user_id="user-1",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        severity=AuditSeverity.HIGH,
        ip_address=SYNTHETIC_IP,
        user_agent=SYNTHETIC_USER_AGENT,
        resource_id=None,
        resource_type="security",
        action="violation",
        details={
            "filename": SYNTHETIC_FILENAME,
            "nested": {
                "document_content": SYNTHETIC_CONTENT,
                "storage_path": f"vault/docs/{SYNTHETIC_FILENAME}",
                "security_risk": "mime_mismatch",
            },
            "items": [{"text": SYNTHETIC_CONTENT}, {"count": 2}],
            "validation_error": f"Rejected {SYNTHETIC_FILENAME} from {SYNTHETIC_IP} using {SYNTHETIC_USER_AGENT}",
            "safe_detail": "mime_mismatch",
        },
        success=False,
        error_message=f"Rejected {SYNTHETIC_FILENAME} from {SYNTHETIC_IP} with {SYNTHETIC_USER_AGENT}",
    )

    serialized = json.dumps(event.to_dict())
    _assert_no_forbidden_strings(serialized)
    _assert_no_sensitive_keys(event.to_dict())
    assert event.ip_address is None
    assert event.user_agent is None
    assert "ip_address" not in event.to_dict()
    assert "user_agent" not in event.to_dict()
    assert event.details["nested"] == {"security_risk": "mime_mismatch"}
    assert event.details["items"] == [{}, {"count": 2}]
    assert event.details["safe_detail"] == "mime_mismatch"
    assert "[withheld]" in event.details["validation_error"]


def test_audit_text_redacts_ip_literals_even_without_a_matching_event_field():
    assert _sanitize_audit_text(f"request from {SYNTHETIC_IP}") == "request from [withheld-ip]"


def test_security_and_validation_events_keep_operational_signal_without_sensitive_values(isolated_audit_logger):
    audit, log_path = isolated_audit_logger

    audit.security_violation(
        "user-1",
        "file_validation_failure",
        {
            "filename": SYNTHETIC_FILENAME,
            "document_content": SYNTHETIC_CONTENT,
            "security_risk": "mime_mismatch",
            "recommended_action": "use_supported_file_type",
        },
        SYNTHETIC_IP,
        SYNTHETIC_USER_AGENT,
    )
    audit.file_validation_failed(
        "user-1",
        SYNTHETIC_FILENAME,
        f"File content doesn't match extension for {SYNTHETIC_FILENAME} at {SYNTHETIC_IP}",
        "mime_mismatch",
        SYNTHETIC_IP,
        SYNTHETIC_USER_AGENT,
    )

    persisted = log_path.read_text(encoding="utf-8")
    _assert_no_forbidden_strings(persisted)

    entries = _audit_entries(log_path)
    assert entries[0]["event_type"] == "security_violation"
    assert entries[0]["details"]["security_risk"] == "mime_mismatch"
    assert entries[0]["details"]["recommended_action"] == "use_supported_file_type"
    assert entries[1]["event_type"] == "file_validation_failure"
    assert entries[1]["details"]["security_risk"] == "mime_mismatch"
    assert entries[1]["success"] is False
    _assert_no_sensitive_keys(entries)
