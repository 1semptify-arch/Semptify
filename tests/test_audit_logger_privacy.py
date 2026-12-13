"""Privacy regression coverage for file-backed audit events."""

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.audit_logger import AuditEvent, AuditEventType, AuditLogger, AuditSeverity, _sanitize_audit_text

SYNTHETIC_FILENAME = "synthetic-tenant-lease-2026.pdf"
SYNTHETIC_IP = "203.0.113.99"
SYNTHETIC_USER_AGENT = "SyntheticPrivacyProbe/1.0"
SYNTHETIC_CONTENT = "synthetic tenant document contents that must never persist"
FORBIDDEN_STRINGS = (SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT, SYNTHETIC_CONTENT)


def _close_instance_handlers(*instances):
    closed_handler_ids = set()
    for audit in instances:
        audit_log_path = os.path.abspath(audit.log_file)
        for handler in list(audit.logger.handlers):
            if not isinstance(handler, logging.FileHandler):
                continue
            if os.path.abspath(handler.baseFilename) != audit_log_path:
                continue
            if id(handler) in closed_handler_ids:
                continue
            closed_handler_ids.add(id(handler))
            audit.logger.removeHandler(handler)
            handler.close()


@pytest.fixture
def isolated_audit_logger(tmp_path):
    """Give each test a file-backed AuditLogger without writing to the global audit file."""
    log_path = tmp_path / "audit.log"
    audit = AuditLogger(str(log_path))
    try:
        yield audit, log_path
    finally:
        _close_instance_handlers(audit)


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


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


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


def test_isolated_instance_does_not_emit_through_shared_audit_logger(tmp_path):
    shared_logger = logging.getLogger("semptify.audit")
    capture = _CaptureHandler()
    shared_logger.addHandler(capture)

    log_path = tmp_path / "isolated.log"
    audit = AuditLogger(str(log_path))
    try:
        audit.document_viewed("user-1", "doc-1", SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT)

        assert capture.records == []
        assert len(_audit_entries(log_path)) == 1
    finally:
        if capture in shared_logger.handlers:
            shared_logger.removeHandler(capture)
        capture.close()
        _close_instance_handlers(audit)


def test_repeated_instances_sharing_a_file_do_not_duplicate_lines(tmp_path):
    log_path = tmp_path / "shared-file.log"
    first = AuditLogger(str(log_path))
    second = AuditLogger(str(log_path))
    try:
        first.document_viewed("user-1", "doc-1", SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT)
        assert len(_audit_entries(log_path)) == 1

        second.document_downloaded("user-1", "doc-1", SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT)
        assert len(_audit_entries(log_path)) == 2
    finally:
        _close_instance_handlers(first, second)


def test_default_instances_share_canonical_logger_without_stacking_file_handlers():
    first = AuditLogger()
    second = AuditLogger()

    assert first.logger is second.logger
    assert first.logger is logging.getLogger("semptify.audit")

    audit_log_path = os.path.abspath(first.log_file)
    matching_handlers = [
        handler
        for handler in first.logger.handlers
        if isinstance(handler, logging.FileHandler) and os.path.abspath(handler.baseFilename) == audit_log_path
    ]
    assert len(matching_handlers) == 1


def test_application_audit_logger_uses_canonical_logger_with_one_file_handler():
    import app.core.audit_logger as audit_module

    audit = audit_module.audit_logger
    assert audit.logger is logging.getLogger("semptify.audit")

    audit_log_path = os.path.abspath(audit.log_file)
    matching_handlers = [
        handler
        for handler in audit.logger.handlers
        if isinstance(handler, logging.FileHandler) and os.path.abspath(handler.baseFilename) == audit_log_path
    ]
    assert len(matching_handlers) == 1
