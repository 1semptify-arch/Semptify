"""Regression coverage for the vault sidebar multipart upload contract."""

import importlib
import json
import os
from pathlib import Path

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
    assert payload["files"] == []
    assert len(payload["errors"]) == 2
    assert [error["filename"] for error in payload["errors"]] == ["blocked-one.exe", "blocked-two.exe"]
    assert all("not allowed" in error["error"] for error in payload["errors"])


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
