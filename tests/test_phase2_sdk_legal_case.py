"""End-to-end regression tests for HousingRightsSDK legal-case creation."""

import importlib
import json
import os
from datetime import timedelta

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SEMPTIFY_ENV", "development")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-only-secret-key-for-sdk-legal-case-tests")

import httpx
import pytest
from fastapi import FastAPI

external_mappings_router = importlib.import_module("app.modules.external_mappings.router")
from app.core import security as security_mod
from app.core.user_context import StorageProvider, StoredSession, UserRole
from app.core.utc import utc_now
from app.core.vault_paths import VAULT_OVERLAY_REGISTRY
from app.sdk.phase2_sdk import create_housing_sdk
from app.services import external_mapping_store as store
from app.services.unified_overlay_manager import UnifiedOverlayManager


@pytest.fixture(autouse=True)
async def setup_test_database():
    """Shadow the canonical database-creating fixture; these tests use overlay storage only."""
    yield


class FakeStorageProvider:
    """In-memory cloud storage provider for overlay tests."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.folders: set[str] = set()

    async def upload_file(self, file_content: bytes, destination_path: str, filename: str, mime_type: str = "") -> None:
        full_path = f"{destination_path}/{filename}"
        self.files[full_path] = file_content

    async def download_file(self, file_path: str) -> bytes | None:
        return self.files.get(file_path)

    async def create_folder(self, folder_path: str) -> bool:
        self.folders.add(folder_path)
        return True

    async def delete_file(self, file_path: str) -> bool:
        return bool(self.files.pop(file_path, None))

    async def file_exists(self, file_path: str) -> bool:
        return file_path in self.files

    async def list_files(self, folder_path: str = "/", recursive: bool = False) -> list:
        prefix = folder_path.rstrip("/") + "/"
        return [path for path in self.files if path.startswith(prefix)]


def _make_session() -> StoredSession:
    return StoredSession(
        session_id="test-session",
        user_id="GUsdkcase1",
        provider=StorageProvider.GOOGLE_DRIVE.value,
        storage_user_id="GUsdkcase1",
        access_token="sdk-case-test-token",
        role=UserRole.TENANT.value,
        created_at=utc_now(),
        expires_at=utc_now() + timedelta(hours=1),
    )


def _external_mappings_app(monkeypatch):
    storage = FakeStorageProvider()
    session = _make_session()
    managers: dict[str, UnifiedOverlayManager] = {}

    def fake_get_provider(provider_value: str, access_token: str | None = None):
        return storage

    async def fake_overlay_manager(_storage, user_id: str):
        if user_id not in managers:
            managers[user_id] = UnifiedOverlayManager(storage, user_id)
        return managers[user_id]

    monkeypatch.setattr(store, "get_provider", fake_get_provider)
    monkeypatch.setattr(store, "get_unified_overlay_manager", fake_overlay_manager)
    monkeypatch.setattr(security_mod, "_get_redis", lambda: None)
    monkeypatch.setitem(security_mod.ACTIVE_SESSIONS, session.session_id, session)

    app = FastAPI()
    app.include_router(external_mappings_router.mappings_router)
    return app, storage, session


def _route_sdk_to_asgi_app(monkeypatch, app):
    transport = httpx.ASGITransport(app=app)
    real_async_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)


def _valid_case_data():
    return {
        "case_type": "eviction",
        "jurisdiction": "Minnesota",
        "parties": [
            {"role": "plaintiff", "name": "Acme Properties LLC"},
            {"role": "defendant", "name": "Jane Doe"},
        ],
        "case_number": "27-CV-26-12345",
        "court": "Hennepin County District Court",
        "case_title": "Acme Properties LLC v. Jane Doe",
        "hearing_date": "2026-07-20",
        "case_portal_url": "https://portal.example.test/cases/27-CV-26-12345",
        "semptify_complaint_id": "complaint-123",
        "semptify_timeline_event_ids": '["event-1"]',
    }


@pytest.mark.asyncio
async def test_create_legal_case_creates_real_court_case_overlay_path(monkeypatch):
    app, storage, _user = _external_mappings_app(monkeypatch)
    _route_sdk_to_asgi_app(monkeypatch, app)

    sdk = create_housing_sdk(api_base_url="http://testserver", api_key="")
    sdk.session = "test-session"
    case_data = _valid_case_data()

    result = await sdk.create_legal_case(case_data)

    assert result["success"] is True, result
    assert result["case_id"] == 1
    assert result["case_number"] == "27-CV-26-12345"
    assert result["legal_case"]["case_type"] == "eviction"
    assert result["legal_case"]["court_system"] == "mn_state"
    assert result["legal_case"]["court_name"] == "Hennepin County District Court"
    assert result["legal_case"]["plaintiff"] == "Acme Properties LLC"
    assert result["legal_case"]["defendant"] == "Jane Doe"
    assert result["legal_case"]["case_status"] == "pending"
    assert result["housing_rights_context"]["case_category"] == "housing_dispute"
    assert "housing_rights_context" not in case_data

    registry = json.loads(storage.files[VAULT_OVERLAY_REGISTRY].decode("utf-8"))
    overlays = list(registry.values())
    court_overlay = next(row for row in overlays if row["overlay_type"] == "court_case_mapping")
    general_overlay = next(row for row in overlays if row["overlay_type"] == "external_mapping")

    assert court_overlay["payload"]["record_id"] == 1
    assert court_overlay["payload"]["court_system"] == "mn_state"
    assert court_overlay["payload"]["case_number"] == "27-CV-26-12345"
    assert court_overlay["payload"]["case_type"] == "eviction"
    assert court_overlay["payload"]["case_title"] == "Acme Properties LLC v. Jane Doe"
    assert court_overlay["payload"]["court_name"] == "Hennepin County District Court"
    assert court_overlay["payload"]["plaintiff"] == "Acme Properties LLC"
    assert court_overlay["payload"]["defendant"] == "Jane Doe"
    assert court_overlay["payload"]["case_status"] == "pending"
    assert court_overlay["payload"]["hearing_date"].startswith("2026-07-20")
    assert court_overlay["payload"]["semptify_complaint_id"] == "complaint-123"
    assert court_overlay["payload"]["semptify_timeline_event_ids"] == '["event-1"]'

    assert general_overlay["payload"]["mapping_type"] == "court_case"
    assert general_overlay["payload"]["external_system"] == "mn_state"
    assert general_overlay["payload"]["external_id"] == "27-CV-26-12345"
    assert general_overlay["payload"]["semptify_entity_id"] == "complaint-123"
    assert general_overlay["payload"]["display_name"] == "Eviction Case 27-CV-26-12345"


@pytest.mark.asyncio
async def test_create_legal_case_requires_direct_case_fields_before_http(monkeypatch):
    requests = []

    class RecordingAsyncClient:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json=None, headers=None):
            requests.append({"url": url, "json": json, "headers": headers})
            return httpx.Response(500, json={"detail": "must not be called"})

    monkeypatch.setattr(httpx, "AsyncClient", RecordingAsyncClient)

    sdk = create_housing_sdk(api_base_url="http://testserver", api_key="")
    sdk.session = "test-session"
    result = await sdk.create_legal_case(
        {
            "case_type": "eviction",
            "jurisdiction": "Minnesota",
            "parties": {"plaintiff": "Acme Properties LLC", "defendant": "Jane Doe"},
        }
    )

    assert result["success"] is False
    assert "case_number" in result["error"]
    assert requests == []
