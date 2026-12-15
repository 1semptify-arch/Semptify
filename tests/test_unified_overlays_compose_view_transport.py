"""Transport contract tests for POST /api/unified-overlays/compose-view."""

import importlib
import os
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "compose-view-transport-test-secret-key-1234567890")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import yellow_access
from app.models.unified_overlay_models import DocumentViewRequest, DocumentViewResponse

overlay_router_module = importlib.import_module("app.modules.unified_overlays.router")

COMPOSE_VIEW_PATH = "/api/unified-overlays/compose-view"


class RecordingOverlayManager:
    """Manager double that records the exact normalized service call."""

    def __init__(self):
        self.calls: list[dict] = []

    async def compose_document_view(
        self,
        document_id: str,
        overlay_ids: list[str],
        apply_redactions: bool = True,
    ) -> DocumentViewResponse:
        self.calls.append(
            {
                "document_id": document_id,
                "overlay_ids": overlay_ids,
                "apply_redactions": apply_redactions,
            }
        )
        return DocumentViewResponse(
            success=True,
            document_id=document_id,
            applied_overlays=overlay_ids,
            message="composed",
        )


@pytest.fixture
def compose_client(monkeypatch: pytest.MonkeyPatch):
    manager = RecordingOverlayManager()

    async def fake_storage_client(user, db, settings):
        return object()

    async def fake_manager(storage, user_id):
        return manager

    monkeypatch.setattr(overlay_router_module, "get_storage_client", fake_storage_client)
    monkeypatch.setattr(overlay_router_module, "get_unified_overlay_manager", fake_manager)

    app = FastAPI()
    app.include_router(overlay_router_module.router)

    async def fake_yellow_access():
        return SimpleNamespace(user_id="GUtest1234")

    async def fake_db():
        yield None

    app.dependency_overrides[yellow_access] = fake_yellow_access
    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_settings] = lambda: object()

    with TestClient(app) as client:
        yield client, manager


def test_model_shaped_body_is_canonical_transport(compose_client):
    client, manager = compose_client

    response = client.post(
        COMPOSE_VIEW_PATH,
        json={
            "document_id": "doc-1",
            "overlay_ids": ["ovl-1", "ovl-2"],
            "apply_redactions": False,
        },
    )

    assert response.status_code == 200, response.text
    assert manager.calls == [
        {
            "document_id": "doc-1",
            "overlay_ids": ["ovl-1", "ovl-2"],
            "apply_redactions": False,
        }
    ]


@pytest.mark.parametrize(
    ("query", "expected_apply_redactions"),
    [
        ("apply_redactions=false", False),
        ("", True),
    ],
)
def test_legacy_bare_list_body_with_query_transport_still_supported(
    compose_client,
    query: str,
    expected_apply_redactions: bool,
):
    client, manager = compose_client
    separator = "&" if query else ""
    response = client.post(
        f"{COMPOSE_VIEW_PATH}?document_id=doc-legacy{separator}{query}",
        json=["ovl-legacy"],
    )

    assert response.status_code == 200, response.text
    assert manager.calls == [
        {
            "document_id": "doc-legacy",
            "overlay_ids": ["ovl-legacy"],
            "apply_redactions": expected_apply_redactions,
        }
    ]


@pytest.mark.parametrize(
    "query",
    [
        "document_id=doc-1",
        "apply_redactions=false",
    ],
)
def test_model_body_rejects_mixed_legacy_query_transport(compose_client, query: str):
    client, manager = compose_client

    response = client.post(
        f"{COMPOSE_VIEW_PATH}?{query}",
        json={
            "document_id": "doc-1",
            "overlay_ids": ["ovl-1"],
            "apply_redactions": True,
        },
    )

    assert response.status_code == 422, response.text
    assert manager.calls == []


def test_model_body_rejects_watermark_text_as_unsupported(compose_client):
    client, manager = compose_client

    response = client.post(
        COMPOSE_VIEW_PATH,
        json={
            "document_id": "doc-1",
            "overlay_ids": ["ovl-1"],
            "watermark_text": "tenant copy",
        },
    )

    assert response.status_code == 422, response.text
    assert any(
        error.get("type") == "extra_forbidden" and error.get("loc", [])[-1] == "watermark_text"
        for error in response.json()["detail"]
    )
    assert manager.calls == []


def test_legacy_query_rejects_watermark_text_as_unsupported(compose_client):
    client, manager = compose_client

    response = client.post(
        f"{COMPOSE_VIEW_PATH}?document_id=doc-legacy&watermark_text=tenant-copy",
        json=["ovl-legacy"],
    )

    assert response.status_code == 422, response.text
    assert "watermark rendering is not implemented" in response.text
    assert manager.calls == []


def test_document_view_request_has_no_watermark_input():
    assert "watermark_text" not in DocumentViewRequest.model_fields


def test_legacy_bare_list_requires_document_id_query_parameter(compose_client):
    client, manager = compose_client

    response = client.post(COMPOSE_VIEW_PATH, json=["ovl-legacy"])

    assert response.status_code == 422, response.text
    assert manager.calls == []


def test_openapi_documents_canonical_and_legacy_body_shapes(compose_client):
    client, _manager = compose_client

    spec = client.get("/openapi.json").json()
    body_schema = spec["paths"][COMPOSE_VIEW_PATH]["post"]["requestBody"]["content"]["application/json"]["schema"]

    assert "anyOf" in body_schema
    assert any(item.get("$ref", "").endswith("/DocumentViewRequest") for item in body_schema["anyOf"])
    assert any(item.get("type") == "array" for item in body_schema["anyOf"])

    parameter_names = {
        parameter["name"]
        for parameter in spec["paths"][COMPOSE_VIEW_PATH]["post"].get("parameters", [])
    }
    assert "watermark_text" not in parameter_names
