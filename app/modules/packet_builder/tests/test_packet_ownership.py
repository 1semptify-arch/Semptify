"""Regression coverage for packet ownership enforcement."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.overlay_types import OverlayType
from app.core.security import yellow_access
from app.core.user_context import StorageProvider, UserContext, UserRole
from app.modules.packet_builder import service
from app.modules.packet_builder.router import router as packet_router

OWNER_USER_ID = "GUowner123"
OTHER_USER_ID = "GUother456"
PACKET_ID = "pkt_ownership_test"


def _packet_spec(user_id: str | None = OWNER_USER_ID) -> dict:
    spec = {
        "packet_id": PACKET_ID,
        "name": "ownership-check",
        "user_id": user_id,
        "mode": "clean",
        "include_highlights": True,
        "include_notes": True,
        "include_footnotes": True,
        "source": {"vault_ids": ["vault_doc_1"], "case_id": None, "folder_id": None},
        "documents": [
            {
                "label": "doc_1",
                "vault_id": "vault_doc_1",
                "filename": "notice.txt",
                "safe_filename": "notice.txt",
                "mime_type": "text/plain",
                "storage_path": "/vault/notice.txt",
            }
        ],
        "document_overlays": [{"annotations": [], "metadata": [], "legend": []}],
        "created_at": "2026-12-13T00:00:00+00:00",
        "item_count": 1,
    }
    if user_id is None:
        spec.pop("user_id")
    return spec


class _StaticOverlayManager:
    """Minimal overlay manager double backed by one stored packet payload."""

    def __init__(self, payload: dict):
        self.payload = payload

    async def get_overlays(self, document_id: str):
        overlays = []
        if document_id == PACKET_ID:
            overlays.append(
                SimpleNamespace(
                    overlay_type=OverlayType.EVIDENCE_BUNDLE_QUERY,
                    payload=self.payload,
                )
            )
        return SimpleNamespace(overlays=overlays)


def _use_overlay_payload(monkeypatch: pytest.MonkeyPatch, payload: dict) -> None:
    manager = _StaticOverlayManager(payload)

    async def _manager_for_user(_user_id: str):
        return manager

    monkeypatch.setattr(service, "_get_overlay_manager", _manager_for_user)


def _use_memory_fallback(monkeypatch: pytest.MonkeyPatch, payload: dict) -> None:
    monkeypatch.setattr(service, "_get_overlay_manager", AsyncMock(return_value=None))
    monkeypatch.setitem(service._PACKET_STORE, PACKET_ID, payload)


def _client_for(user_id: str) -> TestClient:
    app = FastAPI()
    app.include_router(packet_router)

    capability_gate = packet_router.dependencies[0].dependency
    app.dependency_overrides[capability_gate] = lambda: True
    user = UserContext(
        user_id=user_id,
        provider=StorageProvider.GOOGLE_DRIVE,
        storage_user_id=user_id,
        access_token="test-access-token",
        role=UserRole.TENANT,
    )
    app.dependency_overrides[yellow_access] = lambda: user
    return TestClient(app)


@pytest.mark.anyio
async def test_overlay_packet_owner_can_load_spec(monkeypatch: pytest.MonkeyPatch):
    payload = _packet_spec()
    _use_overlay_payload(monkeypatch, payload)

    loaded = await service._load_packet_spec(PACKET_ID, OWNER_USER_ID)

    assert loaded is not None
    assert loaded["packet_id"] == PACKET_ID
    assert loaded["user_id"] == OWNER_USER_ID


@pytest.mark.anyio
async def test_overlay_packet_rejects_different_user(monkeypatch: pytest.MonkeyPatch):
    _use_overlay_payload(monkeypatch, _packet_spec())

    assert await service._load_packet_spec(PACKET_ID, OTHER_USER_ID) is None


@pytest.mark.anyio
async def test_overlay_packet_without_owner_fails_closed(monkeypatch: pytest.MonkeyPatch):
    _use_overlay_payload(monkeypatch, _packet_spec(user_id=None))

    assert await service._load_packet_spec(PACKET_ID, OWNER_USER_ID) is None


@pytest.mark.anyio
async def test_memory_fallback_owner_can_load_spec(monkeypatch: pytest.MonkeyPatch):
    _use_memory_fallback(monkeypatch, _packet_spec())

    loaded = await service._load_packet_spec(PACKET_ID, OWNER_USER_ID)

    assert loaded is not None
    assert loaded["packet_id"] == PACKET_ID
    assert loaded["user_id"] == OWNER_USER_ID


@pytest.mark.anyio
async def test_memory_fallback_rejects_different_user(monkeypatch: pytest.MonkeyPatch):
    _use_memory_fallback(monkeypatch, _packet_spec())

    assert await service._load_packet_spec(PACKET_ID, OTHER_USER_ID) is None


@pytest.mark.anyio
async def test_memory_fallback_without_owner_fails_closed(monkeypatch: pytest.MonkeyPatch):
    _use_memory_fallback(monkeypatch, _packet_spec(user_id=None))

    assert await service._load_packet_spec(PACKET_ID, OWNER_USER_ID) is None


@pytest.mark.parametrize("backend", ["overlay", "memory"])
def test_owner_can_read_metadata_and_download_pdf(monkeypatch: pytest.MonkeyPatch, backend: str):
    payload = _packet_spec()
    if backend == "overlay":
        _use_overlay_payload(monkeypatch, payload)
    else:
        _use_memory_fallback(monkeypatch, payload)

    client = _client_for(OWNER_USER_ID)
    metadata_response = client.get(f"/api/packet-builder/packets/{PACKET_ID}")
    download_response = client.get(f"/api/packet-builder/packets/{PACKET_ID}/download", params={"format": "pdf"})

    assert metadata_response.status_code == 200
    assert metadata_response.json()["packet_id"] == PACKET_ID
    assert download_response.status_code == 200
    assert download_response.headers["content-type"].startswith("application/pdf")
    assert download_response.content.startswith(b"%PDF")


@pytest.mark.parametrize("backend", ["overlay", "memory"])
def test_different_authenticated_user_gets_404(monkeypatch: pytest.MonkeyPatch, backend: str):
    payload = _packet_spec()
    if backend == "overlay":
        _use_overlay_payload(monkeypatch, payload)
    else:
        _use_memory_fallback(monkeypatch, payload)

    client = _client_for(OTHER_USER_ID)
    metadata_response = client.get(f"/api/packet-builder/packets/{PACKET_ID}")
    download_response = client.get(f"/api/packet-builder/packets/{PACKET_ID}/download", params={"format": "pdf"})

    assert metadata_response.status_code == 404
    assert download_response.status_code == 404
