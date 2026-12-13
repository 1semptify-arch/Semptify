"""Regression coverage for the capture upload-zone multipart contract."""

import importlib
import json
import os
from pathlib import Path

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SEMPTIFY_ENV", "development")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_capture_upload_contract.db")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

components_router = importlib.import_module("app.modules.components.router")
from app.core.database import get_db
from app.core.security import get_optional_user_id


@pytest.fixture(autouse=True)
async def setup_test_database():
    """Shadow the canonical database-creating fixture; these are parsing tests."""
    yield


async def _fake_db():
    yield None


def _client(user_id: str | None = "GUcontract1") -> TestClient:
    app = FastAPI()
    app.include_router(components_router.router)

    app.dependency_overrides[get_optional_user_id] = lambda: user_id
    app.dependency_overrides[get_db] = _fake_db

    return TestClient(app)


def test_capture_component_multipart_contract_uses_repeated_files_field():
    component_path = (
        Path(__file__).resolve().parents[1]
        / "design-system"
        / "components"
        / "function-groups"
        / "capture"
        / "upload-zone.html"
    )
    text = component_path.read_text(encoding="utf-8")
    upload_start = text.index("async function uploadFiles")
    upload_end = text.index("function updateWorkspaceStage", upload_start)
    upload_js = text[upload_start:upload_end]

    assert "formData.append('files', file);" in upload_js
    assert "formData.append(`file_${index}`, file);" not in upload_js
    assert "formData.append('metadata'" in upload_js


def test_repeated_files_field_reaches_capture_upload_handler():
    """Repeated `files` parts parse into the endpoint instead of returning 422."""
    with _client() as client:
        response = client.post(
            "/api/components/capture/upload",
            files=[
                ("files", ("lease-note.txt", b"first text", "text/plain")),
                ("files", ("repair-photo.txt", b"second text", "text/plain")),
            ],
            data={"metadata": json.dumps({"component_id": "capture_test", "role": "tenant", "files": []})},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["success"] is True
    assert payload["files_processed"] == 2
    assert [file["name"] for file in payload["processed_files"]] == ["lease-note.txt", "repair-photo.txt"]
    assert payload["provider"] == "google_drive"


def test_repeated_files_field_reaches_storage_failure_path_when_unauthenticated():
    """The endpoint's real failure branch runs after multipart parsing, not before it."""
    with _client(user_id=None) as client:
        response = client.post(
            "/api/components/capture/upload",
            files=[("files", ("lease-note.txt", b"first text", "text/plain"))],
            data={"metadata": json.dumps({"component_id": "capture_test", "role": "tenant", "files": []})},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["success"] is False
    assert payload["redirect_to"] == "/storage/providers"
    assert "Storage not connected" in payload["message"]


def test_indexed_file_fields_do_not_satisfy_capture_upload_contract():
    """Negative control: the old file_0/file_1 shape still fails request parsing."""
    with _client() as client:
        response = client.post(
            "/api/components/capture/upload",
            files=[
                ("file_0", ("lease-note.txt", b"first text", "text/plain")),
                ("file_1", ("repair-photo.txt", b"second text", "text/plain")),
            ],
            data={"metadata": json.dumps({"component_id": "capture_test", "role": "tenant", "files": []})},
        )

    assert response.status_code == 422
    missing = [error for error in response.json()["detail"] if error.get("type") == "missing"]
    assert any(error.get("loc") == ["body", "files"] for error in missing)
