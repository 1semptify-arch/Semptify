"""Privacy regression coverage for admin-console database audit rows."""

from types import SimpleNamespace

from app.core.user_context import StorageProvider, UserContext, UserRole
from app.models.models import AdminAuditLog
from app.modules.admin_console.router import _log_admin_action, get_audit_log

SYNTHETIC_IP = "203.0.113.99"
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
