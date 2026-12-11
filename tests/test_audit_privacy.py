"""Privacy regression coverage for the JSONL audit system in app.core.audit."""

import json
from pathlib import Path

import pytest

import app.core.audit as audit_module
from app.core.audit import AuditAction, AuditEntry, AuditLogger, _sanitize_audit_text

SYNTHETIC_FILENAME = "synthetic-tenant-lease-2026.pdf"
SYNTHETIC_IP = "203.0.113.99"
SYNTHETIC_USER_AGENT = "SyntheticPrivacyProbe/1.0"
SYNTHETIC_CONTENT = "synthetic tenant document contents that must never persist"
FORBIDDEN_STRINGS = (SYNTHETIC_FILENAME, SYNTHETIC_IP, SYNTHETIC_USER_AGENT, SYNTHETIC_CONTENT)


@pytest.fixture(autouse=True)
def setup_test_database():
    """No-op override: these audit privacy tests never touch the app database."""
    yield


@pytest.fixture
def isolated_audit_logger(tmp_path, monkeypatch):
    """Route audit module writes to an isolated JSONL directory."""
    audit = AuditLogger()
    audit._log_dir = tmp_path
    monkeypatch.setattr(audit_module, "_audit_logger", audit)
    return audit, tmp_path


def _jsonl_entries(log_dir: Path) -> list[dict]:
    files = sorted(log_dir.glob("audit_*.jsonl"))
    assert len(files) == 1
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line.strip()]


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
                "clienthost",
                "remoteaddr",
                "useragent",
                "filename",
                "originalfilename",
                "documentname",
                "path",
                "filepath",
                "storagepath",
                "content",
                "documentcontent",
                "filecontent",
                "extractedcontent",
                "extractedtext",
                "ocrtext",
                "text",
            }
            _assert_no_sensitive_keys(child)
    elif isinstance(value, list):
        for child in value:
            _assert_no_sensitive_keys(child)


def test_audit_entry_drops_network_identifiers_and_sensitive_details_before_serialization():
    entry = AuditEntry(
        action=AuditAction.DOCUMENT_UPLOAD,
        user_id="user-1",
        resource_type="document",
        resource_id="doc-1",
        ip_address=SYNTHETIC_IP,
        user_agent=SYNTHETIC_USER_AGENT,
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
            "file_size": 1234,
        },
        success=False,
        error_message=f"Rejected {SYNTHETIC_FILENAME} from {SYNTHETIC_IP} with {SYNTHETIC_USER_AGENT}",
    )

    serialized = json.dumps(entry.to_dict())
    _assert_no_forbidden_strings(serialized)
    _assert_no_sensitive_keys(entry.to_dict())
    assert entry.ip_address is None
    assert entry.user_agent is None
    assert "ip_address" not in entry.to_dict()
    assert "user_agent" not in entry.to_dict()
    assert entry.details["nested"] == {"security_risk": "mime_mismatch"}
    assert entry.details["items"] == [{}, {"count": 2}]
    assert entry.details["safe_detail"] == "mime_mismatch"
    assert entry.details["file_size"] == 1234
    assert "[withheld]" in entry.details["validation_error"]
    assert "[withheld]" in entry.error_message


async def test_audit_log_writes_clean_jsonl_while_preserving_operational_metadata(isolated_audit_logger):
    _, log_dir = isolated_audit_logger

    await audit_module.audit_log(
        action=AuditAction.DOCUMENT_UPLOAD,
        user_id="user-1",
        resource_type="document",
        resource_id="doc-1",
        ip_address=SYNTHETIC_IP,
        user_agent=SYNTHETIC_USER_AGENT,
        details={
            "file_size": 2048,
            "file_type": "pdf",
            "security_risk": "mime_mismatch",
            "filename": SYNTHETIC_FILENAME,
            "nested": {"document_content": SYNTHETIC_CONTENT},
            "note": f"Rejected {SYNTHETIC_FILENAME} for {SYNTHETIC_USER_AGENT} at {SYNTHETIC_IP}",
        },
        success=False,
        error_message=f"Rejected {SYNTHETIC_FILENAME} for {SYNTHETIC_USER_AGENT} at {SYNTHETIC_IP}",
    )

    files = sorted(log_dir.glob("audit_*.jsonl"))
    assert len(files) == 1
    persisted = files[0].read_text(encoding="utf-8")
    _assert_no_forbidden_strings(persisted)
    assert '"ip_address"' not in persisted
    assert '"user_agent"' not in persisted
    assert '"filename"' not in persisted

    entries = _jsonl_entries(log_dir)
    assert len(entries) == 1
    entry = entries[0]
    _assert_no_sensitive_keys(entry)
    assert entry["action"] == AuditAction.DOCUMENT_UPLOAD.value
    assert entry["user_id"] == "user-1"
    assert entry["resource_type"] == "document"
    assert entry["resource_id"] == "doc-1"
    assert entry["details"]["file_size"] == 2048
    assert entry["details"]["file_type"] == "pdf"
    assert entry["details"]["security_risk"] == "mime_mismatch"
    assert entry["details"]["nested"] == {}
    assert entry["details"]["note"] == "Rejected [withheld] for [withheld] at [withheld]"
    assert entry["success"] is False
    assert entry["error_message"] == "Rejected [withheld] for [withheld] at [withheld]"


async def test_convenience_helpers_accept_legacy_sensitive_arguments_without_persisting_them(isolated_audit_logger):
    _, log_dir = isolated_audit_logger

    await audit_module.audit_login(
        "user-1",
        False,
        ip_address=SYNTHETIC_IP,
        error=f"login failure from {SYNTHETIC_IP}",
    )
    await audit_module.audit_document_access("user-1", "doc-1", action="view", filename=SYNTHETIC_FILENAME)
    await audit_module.audit_security_event(
        AuditAction.SUSPICIOUS_ACTIVITY,
        ip_address=SYNTHETIC_IP,
        details={
            "filename": SYNTHETIC_FILENAME,
            "security_risk": "mime_mismatch",
            "note": f"probe from {SYNTHETIC_IP}",
        },
    )

    files = sorted(log_dir.glob("audit_*.jsonl"))
    assert len(files) == 1
    persisted = files[0].read_text(encoding="utf-8")
    _assert_no_forbidden_strings(persisted)

    entries = _jsonl_entries(log_dir)
    assert len(entries) == 3
    _assert_no_sensitive_keys(entries)
    assert entries[0]["action"] == AuditAction.LOGIN_FAILURE.value
    assert entries[0]["error_message"] == "login failure from [withheld]"
    assert entries[1]["details"] == {"action": "view"}
    assert entries[2]["details"]["security_risk"] == "mime_mismatch"
    assert entries[2]["details"]["note"] == "probe from [withheld]"


async def test_database_mirror_does_not_populate_client_identifier_columns(monkeypatch):
    monkeypatch.setenv("TESTING", "true")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("SECURITY_MODE", "open")

    from app.core import database as database_module

    class FakeSession:
        def __init__(self):
            self.added = []
            self.committed = False

        def add(self, obj):
            self.added.append(obj)

        async def commit(self):
            self.committed = True

    session = FakeSession()

    class FakeContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(database_module, "get_db_session", lambda: FakeContext())

    entry = AuditEntry(
        action=AuditAction.USER_ROLE_CHANGE,
        user_id="admin-1",
        resource_id="target-1",
        ip_address=SYNTHETIC_IP,
        user_agent=SYNTHETIC_USER_AGENT,
        details={"role": "admin", "filename": SYNTHETIC_FILENAME},
    )
    await AuditLogger()._log_to_database(entry)

    assert len(session.added) == 1
    assert session.committed is True
    persisted = session.added[0]
    assert persisted.ip_address is None
    assert persisted.user_agent is None
    assert persisted.details == {"role": "admin"}


def test_audit_text_redacts_ip_literals_even_without_a_matching_event_field():
    assert _sanitize_audit_text(f"request from {SYNTHETIC_IP}") == "request from [withheld-ip]"
    assert _sanitize_audit_text(f"request from {SYNTHETIC_IP}:8000") == "request from [withheld-ip]"
    assert _sanitize_audit_text(f"request from {SYNTHETIC_IP}.") == "request from [withheld-ip]."
    assert _sanitize_audit_text("request from 2001:db8::ff00:42:8329") == "request from [withheld-ip]"


def test_exact_sensitive_term_redaction_is_case_insensitive():
    assert (
        _sanitize_audit_text(f"Rejected {SYNTHETIC_FILENAME.upper()}", {SYNTHETIC_FILENAME})
        == "Rejected [withheld]"
    )
