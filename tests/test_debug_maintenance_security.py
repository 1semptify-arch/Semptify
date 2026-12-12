"""Regression tests for fail-closed debug maintenance gates."""

import os

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import alembic.command
import alembic.config
import alembic.runtime.migration
import pytest
import sqlalchemy
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.modules.debug import router as debug_router

MAINTENANCE_PATHS = (
    "/debug/force-migrate",
    "/debug/add-legal-columns",
    "/debug/stamp-alembic-head",
)


async def _post_debug(path: str):
    app = FastAPI()
    app.include_router(debug_router.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path)


class _FakeAlembicConfig:
    def __init__(self, path: str):
        self.path = path

    def get_main_option(self, key: str) -> str:
        assert key == "sqlalchemy.url"
        return "sqlite:///:memory:"


class _FakeConnection:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


class _FakeEngine:
    def connect(self):
        return _FakeConnection()


class _FakeMigrationContext:
    @classmethod
    def configure(cls, connection):
        return cls()

    def get_current_revision(self) -> str:
        return "test-revision"


@pytest.fixture
def alembic_spy(monkeypatch):
    """Replace alembic/schema engine operations with observable no-ops."""
    calls = []

    def stamp(config, revision):
        calls.append(("stamp", revision))

    def upgrade(config, revision):
        calls.append(("upgrade", revision))

    monkeypatch.setattr(alembic.config, "Config", _FakeAlembicConfig)
    monkeypatch.setattr(alembic.command, "stamp", stamp)
    monkeypatch.setattr(alembic.command, "upgrade", upgrade)
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda url: _FakeEngine())
    monkeypatch.setattr(alembic.runtime.migration, "MigrationContext", _FakeMigrationContext)
    return calls


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self):
        self.columns = set()
        self.statements = []
        self.committed = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "information_schema.columns" in sql:
            return _FakeResult([(column,) for column in sorted(self.columns)])
        if "ADD COLUMN legal_sub_role" in sql:
            self.columns.add("legal_sub_role")
        elif "ADD COLUMN bar_license_number" in sql:
            self.columns.add("bar_license_number")
        return _FakeResult([])

    async def commit(self):
        self.committed = True


class _FakeSessionFactory:
    def __init__(self):
        self.session = _FakeSession()
        self.called = False

    def __call__(self):
        self.called = True
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, traceback):
        return False


@pytest.fixture
def session_factory_spy(monkeypatch):
    factory = _FakeSessionFactory()
    monkeypatch.setattr(debug_router, "get_session_factory", lambda: factory)
    return factory


@pytest.mark.parametrize("path", MAINTENANCE_PATHS)
@pytest.mark.parametrize("mode", (None, "enforced"))
async def test_maintenance_endpoints_fail_closed_without_explicit_open(
    monkeypatch,
    alembic_spy,
    session_factory_spy,
    path,
    mode,
):
    if mode is None:
        monkeypatch.delenv("SECURITY_MODE", raising=False)
    else:
        monkeypatch.setenv("SECURITY_MODE", mode)

    response = await _post_debug(path)

    assert response.status_code == 404
    assert response.json() == {"error": "not found"}
    assert alembic_spy == []
    assert session_factory_spy.called is False
    assert session_factory_spy.session.committed is False


@pytest.mark.parametrize(
    ("path", "expected_calls", "result_key"),
    (
        (
            "/debug/force-migrate",
            [("stamp", "20260618_add_admin_error_queue"), ("upgrade", "head")],
            "final_revision",
        ),
        ("/debug/stamp-alembic-head", [("stamp", "head")], "stamped_to"),
    ),
)
async def test_explicit_open_allows_alembic_maintenance(
    monkeypatch,
    alembic_spy,
    path,
    expected_calls,
    result_key,
):
    monkeypatch.setenv("SECURITY_MODE", "open")

    response = await _post_debug(path)

    assert response.status_code == 200
    payload = response.json()
    assert payload["step"] == "done"
    assert payload[result_key] == "test-revision"
    assert alembic_spy == expected_calls


async def test_explicit_open_allows_schema_maintenance(monkeypatch, session_factory_spy):
    monkeypatch.setenv("SECURITY_MODE", "open")

    response = await _post_debug("/debug/add-legal-columns")

    assert response.status_code == 200
    payload = response.json()
    assert payload["step"] == "done"
    assert payload["added_legal_sub_role"] is True
    assert payload["added_bar_license_number"] is True
    assert sorted(payload["after"]) == ["bar_license_number", "legal_sub_role"]
    assert session_factory_spy.called is True
    assert session_factory_spy.session.committed is True
