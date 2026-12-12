"""Privacy regression coverage for admin-console database audit rows."""

import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.core.user_context import StorageProvider, UserContext, UserRole
from app.models.models import AdminAuditLog
from app.modules.admin_console.router import _log_admin_action, _stealth_admin, get_audit_log

SYNTHETIC_IP = "203.0.113.99"
SYNTHETIC_RATE_LIMIT_IP = "198.51.100.77"
SYNTHETIC_USER_AGENT = "SyntheticAdminAuditProbe/1.0"


def _admin_context() -> UserContext:
    return UserContext(
        user_id="admin-test-user",
        provider=StorageProvider.LOCAL,
        storage_user_id="admin-test-user",
        access_token="",
        role=UserRole.ADMIN,
    )


class FakeSession:
    def __init__(self):
        self.added = []
        self.commit_count = 0

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commit_count += 1


async def test_log_admin_action_never_persists_request_client_identifiers():
    session = FakeSession()
    request = SimpleNamespace(
        client=SimpleNamespace(host=SYNTHETIC_IP),
        headers={"user-agent": SYNTHETIC_USER_AGENT},
    )
    details = {"target_role": "tenant", "operation": "synthetic"}

    await _log_admin_action(
        admin_user=_admin_context(),
        action="impersonate_start",
        target_user="target-test-user",
        details=details,
        db=session,
        request=request,
    )

    assert session.commit_count == 1
    assert len(session.added) == 1
    persisted = session.added[0]
    assert persisted.ip_address is None
    assert persisted.user_agent is None
    assert persisted.admin_user_id == "admin-test-user"
    assert persisted.admin_role == UserRole.ADMIN.value
    assert persisted.action == "impersonate_start"
    assert persisted.target_user == "target-test-user"
    assert persisted.details == details
    assert persisted.timestamp is not None


class _ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _Scalars:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class _RowsResult:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return _Scalars(self.rows)


class FakeAuditQuerySession:
    def __init__(self, entry):
        self.entry = entry
        self.execute_count = 0

    async def execute(self, _query):
        self.execute_count += 1
        if self.execute_count == 1:
            return _ScalarResult(1)
        if self.execute_count == 2:
            return _RowsResult([self.entry])
        return _RowsResult([self.entry.action])


async def test_audit_api_response_preserves_audit_metadata_without_client_identifiers():
    legacy_entry = AdminAuditLog(
        admin_user_id="admin-test-user",
        admin_role=UserRole.ADMIN.value,
        action="set_feature_flag",
        target_user="beta_analytics",
        details={"old_value": False, "new_value": True},
        ip_address=SYNTHETIC_IP,
        user_agent=SYNTHETIC_USER_AGENT,
    )
    db = FakeAuditQuerySession(legacy_entry)

    response = await get_audit_log(user=_admin_context(), db=db)

    assert response["total"] == 1
    assert response["available_actions"] == ["set_feature_flag"]
    assert len(response["entries"]) == 1
    row = response["entries"][0]
    assert row["admin_user_id"] == "admin-test-user"
    assert row["admin_role"] == UserRole.ADMIN.value
    assert row["action"] == "set_feature_flag"
    assert row["target_user"] == "beta_analytics"
    assert row["details"] == {"old_value": False, "new_value": True}
    assert "ip_address" not in row
    assert "user_agent" not in row
    assert SYNTHETIC_IP not in str(response)
    assert SYNTHETIC_USER_AGENT not in str(response)


def _admin_token_request() -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/admin-console/health",
        "headers": [(b"x-admin-token", b"synthetically-invalid-admin-token")],
        "client": (SYNTHETIC_RATE_LIMIT_IP, 12345),
        "query_string": b"",
        "server": ("testserver", 80),
        "scheme": "http",
    }
    return Request(scope)


async def test_stealth_admin_rate_limit_warning_omits_client_ip_and_throttle_still_works(monkeypatch, caplog):
    class InvalidAdminTokenStore:
        def __init__(self):
            self.calls = 0

        def validate_admin_token(self, _token):
            self.calls += 1
            return None

    async def no_current_user(_request):
        raise HTTPException(status_code=401, detail="synthetic unauthenticated request")

    store = InvalidAdminTokenStore()
    monkeypatch.setattr("app.core.security.get_admin_token_store", lambda: store)
    monkeypatch.setattr("app.core.security.get_current_user", no_current_user)
    _stealth_admin._rate_limit_cache = {}

    try:
        with caplog.at_level(logging.WARNING, logger="app.modules.admin_console.router"):
            for _attempt in range(6):
                with pytest.raises(HTTPException) as exc_info:
                    await _stealth_admin(_admin_token_request())
                assert exc_info.value.status_code == 404
    finally:
        _stealth_admin._rate_limit_cache = {}

    assert store.calls == 5
    rate_limit_messages = [
        record.getMessage() for record in caplog.records if "Admin token rate limit exceeded" in record.getMessage()
    ]
    assert len(rate_limit_messages) == 1
    assert SYNTHETIC_RATE_LIMIT_IP not in caplog.text
