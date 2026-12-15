"""Router regression tests for external-mappings create routes and auth guards."""

import importlib
import json
import os
from datetime import timedelta
from types import SimpleNamespace

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SEMPTIFY_ENV", "development")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-only-secret-key-for-external-mappings-router-tests")

import httpx
import pytest
from fastapi import FastAPI

external_mappings_router = importlib.import_module("app.modules.external_mappings.router")
from app.core import security as security_mod
from app.core.user_context import StorageProvider, StoredSession, UserRole
from app.core.utc import utc_now
from app.core.vault_paths import VAULT_OVERLAY_REGISTRY
from app.services import external_mapping_store as store
from app.services.unified_overlay_manager import UnifiedOverlayManager
from tests.test_unified_overlay_manager import FakeStorageProvider


@pytest.fixture(autouse=True)
async def setup_test_database():
    """Shadow the canonical database-creating fixture; these tests use overlay storage only."""
    yield


def _make_session() -> StoredSession:
    return StoredSession(
        session_id="external-mappings-test-session",
        user_id="GUmapping1",
        provider=StorageProvider.GOOGLE_DRIVE.value,
        storage_user_id="GUmapping1",
        access_token="external-mappings-test-token",
        role=UserRole.TENANT.value,
        created_at=utc_now(),
        expires_at=utc_now() + timedelta(hours=1),
    )


@pytest.fixture
def router_env(monkeypatch):
    storage = FakeStorageProvider()
    session = _make_session()
    managers: dict[str, UnifiedOverlayManager] = {}

    async def fake_overlay_manager(_storage, user_id: str):
        if user_id not in managers:
            managers[user_id] = UnifiedOverlayManager(storage, user_id)
        return managers[user_id]

    async def no_legacy_migration(_user, limit: int = 25):
        return 0

    monkeypatch.setattr(store, "get_provider", lambda *args, **kwargs: storage)
    monkeypatch.setattr(store, "get_unified_overlay_manager", fake_overlay_manager)
    monkeypatch.setattr(store, "migrate_legacy_mappings", no_legacy_migration)
    monkeypatch.setattr(security_mod, "_get_redis", lambda: None)
    monkeypatch.setitem(security_mod.ACTIVE_SESSIONS, session.session_id, session)

    app = FastAPI()
    app.include_router(external_mappings_router.mappings_router)
    return SimpleNamespace(app=app, storage=storage, session=session)


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _auth_headers(session: StoredSession) -> dict[str, str]:
    return {"Authorization": f"Bearer {session.session_id}"}


def _general_payload() -> dict:
    return {
        "mapping_type": "attorney",
        "external_system": "mn_bar",
        "external_id": "BAR-12345",
        "display_name": "Attorney mapping",
        "description": "Licensed attorney registry entry",
        "external_url": "https://example.test/attorney/BAR-12345",
        "semptify_entity_type": "complaint",
        "semptify_entity_id": "complaint-123",
        "verification_source": "user_input",
    }


def _court_case_payload() -> dict:
    return {
        "court_system": "mn_state",
        "case_number": "27-CV-26-12345",
        "case_type": "eviction",
        "case_title": "Acme Properties LLC v. Jane Doe",
        "court_name": "Hennepin County District Court",
        "plaintiff": "Acme Properties LLC",
        "defendant": "Jane Doe",
        "semptify_complaint_id": "complaint-123",
    }


def _property_payload() -> dict:
    return {
        "parcel_id": "12-345-678-9012",
        "county": "hennepin",
        "municipality": "minneapolis",
        "street_address": "123 Main St Apt 4B",
        "city": "Minneapolis",
        "state": "MN",
        "zip_code": "55401",
        "county_assessor_url": "https://example.test/property/12-345-678-9012",
        "semptify_lease_doc_id": "lease-456",
        "is_primary_residence": True,
    }


def _agency_payload() -> dict:
    return {
        "agency_code": "mn_ag_consumer",
        "agency_name": "Minnesota Attorney General's Office",
        "complaint_number": "AG-2026-001234",
        "complaint_type": "consumer_protection",
        "submission_method": "online",
        "tracking_url": "https://example.test/track/AG-2026-001234",
        "semptify_complaint_id": "complaint-789",
        "semptify_document_ids": '["doc-1"]',
    }


def _overlay_rows(storage: FakeStorageProvider) -> list[dict]:
    registry = json.loads(storage.files[VAULT_OVERLAY_REGISTRY].decode("utf-8"))
    return list(registry.values())


@pytest.mark.asyncio
async def test_general_mapping_create_uses_real_semptify_input_fields(router_env):
    async with _client(router_env.app) as client:
        response = await client.post(
            "/api/external-mappings/mapping",
            json=_general_payload(),
            headers=_auth_headers(router_env.session),
        )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["success"] is True
    assert body["mapping"]["septify_entity_type"] == "complaint"
    assert body["mapping"]["septify_entity_id"] == "complaint-123"

    overlay = next(row for row in _overlay_rows(router_env.storage) if row["overlay_type"] == "external_mapping")
    assert overlay["payload"]["semptify_entity_type"] == "complaint"
    assert overlay["payload"]["semptify_entity_id"] == "complaint-123"
    assert overlay["payload"]["verification_source"] == "user_input"


@pytest.mark.asyncio
async def test_property_create_uses_real_semptify_input_fields(router_env):
    async with _client(router_env.app) as client:
        response = await client.post(
            "/api/external-mappings/property",
            json=_property_payload(),
            headers=_auth_headers(router_env.session),
        )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["success"] is True
    assert body["property"]["septify_lease_doc_id"] == "lease-456"

    rows = _overlay_rows(router_env.storage)
    property_overlay = next(row for row in rows if row["overlay_type"] == "property_mapping")
    general_overlay = next(row for row in rows if row["overlay_type"] == "external_mapping")
    assert property_overlay["payload"]["semptify_lease_doc_id"] == "lease-456"
    assert general_overlay["payload"]["semptify_entity_type"] == "document"
    assert general_overlay["payload"]["semptify_entity_id"] == "lease-456"


@pytest.mark.asyncio
async def test_agency_create_uses_real_semptify_input_fields(router_env):
    async with _client(router_env.app) as client:
        response = await client.post(
            "/api/external-mappings/agency",
            json=_agency_payload(),
            headers=_auth_headers(router_env.session),
        )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["success"] is True
    assert body["agency"]["septify_complaint_id"] == "complaint-789"
    assert body["agency"]["septify_document_ids"] == '["doc-1"]'

    rows = _overlay_rows(router_env.storage)
    agency_overlay = next(row for row in rows if row["overlay_type"] == "agency_mapping")
    general_overlay = next(row for row in rows if row["overlay_type"] == "external_mapping")
    assert agency_overlay["payload"]["semptify_complaint_id"] == "complaint-789"
    assert agency_overlay["payload"]["semptify_document_ids"] == '["doc-1"]'
    assert general_overlay["payload"]["semptify_entity_type"] == "complaint"
    assert general_overlay["payload"]["semptify_entity_id"] == "complaint-789"


_AUTH_REQUIRED_CASES = [
    ("POST", "/api/external-mappings/mapping", {"json": _general_payload()}),
    ("GET", "/api/external-mappings/mappings", {}),
    ("GET", "/api/external-mappings/mapping/1", {}),
    ("PUT", "/api/external-mappings/mapping/1/status", {"json": {"status": "resolved"}}),
    ("POST", "/api/external-mappings/court-case", {"json": _court_case_payload()}),
    ("GET", "/api/external-mappings/court-cases", {}),
    ("POST", "/api/external-mappings/property", {"json": _property_payload()}),
    ("GET", "/api/external-mappings/properties", {}),
    ("POST", "/api/external-mappings/agency", {"json": _agency_payload()}),
    ("GET", "/api/external-mappings/agencies", {}),
    ("GET", "/api/external-mappings/search?query=12345", {}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer missing-or-invalid-session"}])
@pytest.mark.parametrize("method,path,kwargs", _AUTH_REQUIRED_CASES)
async def test_every_mapping_route_requires_authentication(router_env, method, path, kwargs, headers):
    async with _client(router_env.app) as client:
        response = await client.request(method, path, headers=headers, **kwargs)

    assert response.status_code == 401, response.text
