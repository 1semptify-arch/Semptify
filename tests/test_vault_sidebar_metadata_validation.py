"""Regression coverage for vault sidebar metadata validation."""

import importlib
import json
import os
from types import SimpleNamespace

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SEMPTIFY_ENV", "development")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_vault_sidebar_metadata.db")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

vault_router = importlib.import_module("app.modules.vault.router")
from app.core.database import get_db
from app.core.security import yellow_access
from app.core.user_context import StorageProvider, UserContext, UserRole


@pytest.fixture(autouse=True)
async def setup_test_database():
    """Shadow the canonical database-creating fixture; these validation tests use no database."""
    yield


def _fake_user() -> UserContext:
    return UserContext(
        user_id="GUmetadata1",
        provider=StorageProvider.GOOGLE_DRIVE,
        storage_user_id="GUmetadata1",
        access_token="metadata-test-token",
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


def _post_metadata(client: TestClient, metadata: str):
    return client.post(
        "/api/vault/sidebar/upload",
        files={"files": ("note.txt", b"note bytes", "text/plain")},
        data={"metadata": metadata},
    )


@pytest.mark.parametrize("metadata", ["[]", json.dumps("text"), "123", "null", "true"])
def test_valid_json_non_object_metadata_returns_400_validation_response(metadata, monkeypatch):
    def fail_if_file_validation_runs(*args, **kwargs):
        raise AssertionError("file validation must not run for malformed metadata")

    monkeypatch.setattr("app.core.file_validator.validate_upload_file", fail_if_file_validation_runs)

    with _client() as client:
        response = _post_metadata(client, metadata)

    assert response.status_code == 400
    assert response.json() == {
        "success": False,
        "error": "metadata_must_be_object",
        "message": "Upload metadata must be a JSON object.",
        "files": [],
    }


def test_invalid_json_metadata_response_remains_legacy_contract():
    with _client() as client:
        response = _post_metadata(client, "not-json")

    assert response.status_code == 200
    assert response.json() == {"success": False, "message": "Invalid metadata format", "files": []}


def test_valid_object_metadata_still_reaches_file_validation(monkeypatch):
    monkeypatch.setattr(
        "app.core.file_validator.validate_upload_file",
        lambda *args, **kwargs: SimpleNamespace(
            is_valid=False,
            error_message="File type is not supported",
            security_risk="unsupported_type",
            recommended_action="Use a supported file format",
        ),
    )

    with _client() as client:
        response = _post_metadata(client, json.dumps({"source": "vault_sidebar"}))

    assert response.status_code == 200
    payload = response.json()
    # Honest outcome contract: the only file failed validation, so nothing
    # uploaded and success is False; the per-file error is still reported.
    assert payload["success"] is False
    assert payload["files"] == []
    assert len(payload["errors"]) == 1
    assert payload["errors"][0]["error"] == "File type is not supported"
