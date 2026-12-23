"""Regression coverage for the vault sidebar multipart upload contract."""

import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SEMPTIFY_ENV", "development")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_vault_sidebar_contract.db")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

vault_router = importlib.import_module("app.modules.vault.router")
from app.core.database import get_db
from app.core.security import yellow_access
from app.core.user_context import StorageProvider, UserContext, UserRole


@pytest.fixture(autouse=True)
async def setup_test_database():
    """Shadow the canonical database-creating fixture; these are parsing tests."""
    yield


def _fake_user() -> UserContext:
    return UserContext(
        user_id="GUcontract1",
        provider=StorageProvider.GOOGLE_DRIVE,
        storage_user_id="GUcontract1",
        access_token="contract-test-token",
        role=UserRole.TENANT,
    )


async def _fake_db():
    yield None


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(vault_router.router, prefix="/api/vault")

    capability_gate = vault_router.router.dependencies[0].dependency
    app.dependency_overrides[capability_gate] = lambda: None
    app.dependency_overrides[yellow_access] = _fake_user
    app.dependency_overrides[get_db] = _fake_db

    return TestClient(app)


class _FakeVaultService:
    async def upload(self, **kwargs):
        return SimpleNamespace(
            vault_id="doc_contract",
            certificate_id="cert_contract",
            sha256_hash="sha256-contract",
            storage_path="Semptify5.0/Vault/documents/doc_contract.txt",
            uploaded_at="2026-12-13T00:00:00+00:00",
        )


def test_sidebar_component_multipart_contract_uses_repeated_files_field():
    component_path = (
        Path(__file__).resolve().parents[1]
        / "design-system"
        / "components"
        / "function-groups"
        / "vault"
        / "vault-sidebar-clean.html"
    )
    text = component_path.read_text(encoding="utf-8")
    upload_start = text.index("function handleVaultUpload")
    upload_end = text.index("function searchVault", upload_start)
    upload_js = text[upload_start:upload_end]

    assert "formData.append('files', file);" in upload_js
    assert "formData.append(`file_${index}`, file);" not in upload_js
    assert "formData.append('metadata'" in upload_js


def test_sidebar_component_upload_outcome_is_count_based_not_success_flag_based():
    component_path = (
        Path(__file__).resolve().parents[1]
        / "design-system"
        / "components"
        / "function-groups"
        / "vault"
        / "vault-sidebar-clean.html"
    )
    text = component_path.read_text(encoding="utf-8")
    upload_start = text.index("function handleVaultUpload")
    upload_end = text.index("function searchVault", upload_start)
    upload_js = text[upload_start:upload_end]

    assert "Upload successful!" not in upload_js
    assert "if (data.success)" not in upload_js
    assert "uploadedCount" in upload_js
    assert "errorCount" in upload_js
    assert "failedCount" in upload_js
    assert "'warning'" in upload_js
    assert "No files were uploaded" in upload_js


def test_sidebar_file_row_icons_do_not_use_malformed_svg_data():
    component_path = (
        Path(__file__).resolve().parents[1]
        / "design-system"
        / "components"
        / "function-groups"
        / "vault"
        / "vault-sidebar-clean.html"
    )
    text = component_path.read_text(encoding="utf-8")
    icons_start = text.index("function getFileIcon")
    icons_end = text.index("function formatFileSize", icons_start)
    icons_js = text[icons_start:icons_end]

    assert "M14 2H6a2 2 0 0 0-2v16a2 2 0 0 2-2V8z" not in icons_js
    assert "M12 1a3 3 0 0 0-3 3v10a3 3 0 0 3-3H12z" not in icons_js
    assert "23 7 16 12 23 7 23 7 16 12 23 7" not in icons_js
    assert "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" in icons_js
    assert "M9 18V5l12-2v13" in icons_js
    assert "23 7 16 12 23 17 23 7" in icons_js


def test_sidebar_file_row_icons_are_size_constrained():
    component_path = (
        Path(__file__).resolve().parents[1]
        / "design-system"
        / "components"
        / "function-groups"
        / "vault"
        / "vault-sidebar-clean.html"
    )
    text = component_path.read_text(encoding="utf-8")

    assert ".file-icon {" in text
    assert "width: 32px;" in text
    assert "height: 32px;" in text
    assert ".file-icon svg {" in text
    assert "width: 100%;" in text
    assert "height: 100%;" in text


def test_repeated_files_field_reaches_sidebar_upload_handler():
    """Repeated `files` parts parse into the endpoint instead of returning 422."""
    with _client() as client:
        response = client.post(
            "/api/vault/sidebar/upload",
            files=[
                ("files", ("blocked-one.exe", b"not-valid", "application/octet-stream")),
                ("files", ("blocked-two.exe", b"not-valid", "application/octet-stream")),
            ],
            data={"metadata": json.dumps({"source": "vault_sidebar"})},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["success"] is False
    assert payload["message"] == "No files were uploaded"
    assert payload["files"] == []
    assert len(payload["errors"]) == 2
    assert [error["file_index"] for error in payload["errors"]] == [0, 1]
    assert all("not allowed" in error["error"] for error in payload["errors"])
    assert all("filename" not in error for error in payload["errors"])


def test_mixed_upload_outcome_is_partial_not_success(monkeypatch):
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: _FakeVaultService())
    with _client() as client:
        response = client.post(
            "/api/vault/sidebar/upload",
            files=[
                ("files", ("notes.txt", b"plain text", "text/plain")),
                ("files", ("blocked.exe", b"not-valid", "application/octet-stream")),
            ],
            data={"metadata": json.dumps({"source": "vault_sidebar"})},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["success"] is False
    assert payload["message"] == "Uploaded 1 of 2 files; 1 could not be uploaded"
    assert len(payload["files"]) == 1
    assert len(payload["errors"]) == 1


def test_upload_success_requires_every_selected_file_to_be_stored(monkeypatch):
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: _FakeVaultService())
    with _client() as client:
        response = client.post(
            "/api/vault/sidebar/upload",
            files=[("files", ("notes.txt", b"plain text", "text/plain"))],
            data={"metadata": json.dumps({"source": "vault_sidebar"})},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["success"] is True
    assert payload["message"] == "Uploaded 1 file to vault"
    assert len(payload["files"]) == 1
    assert "errors" not in payload


def test_indexed_file_fields_do_not_satisfy_sidebar_upload_contract():
    """Negative control: the old file_0/file_1 shape still fails request parsing."""
    with _client() as client:
        response = client.post(
            "/api/vault/sidebar/upload",
            files=[
                ("file_0", ("blocked-one.exe", b"not-valid", "application/octet-stream")),
                ("file_1", ("blocked-two.exe", b"not-valid", "application/octet-stream")),
            ],
            data={"metadata": json.dumps({"source": "vault_sidebar"})},
        )

    assert response.status_code == 422
    missing = [error for error in response.json()["detail"] if error.get("type") == "missing"]
    assert any(error.get("loc") == ["body", "files"] for error in missing)
