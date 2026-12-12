"""Regression tests for sanitized shared storage error responses."""

import importlib
import json
import os
import traceback
from types import SimpleNamespace

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("SEMPTIFY_ENV", "development")

import pytest  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402

from app.core.error_handling import semptify_exception_handler  # noqa: E402
from app.core.request_utils import raise_for_storage_error  # noqa: E402


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these tests use dependency overrides instead."""
    yield


PROVIDER_SECRET = (
    "ya29.oauth-token secret-path=/Semptify5.0/private/eviction-notice.pdf "
    "host=www.googleapis.com file_id=abc123"
)
SECRET_PARTS = (
    "ya29.oauth-token",
    "/Semptify5.0/private/eviction-notice.pdf",
    "www.googleapis.com",
    "file_id=abc123",
)


def _assert_no_provider_secret(text: str) -> None:
    assert PROVIDER_SECRET not in text
    for part in SECRET_PARTS:
        assert part not in text


@pytest.mark.parametrize(
    ("raw_message", "default_detail", "expected_status", "expected_detail"),
    [
        (
            "401 Unauthorized: " + PROVIDER_SECRET,
            "Upload failed",
            401,
            "Your storage connection needs to be renewed. Please reconnect and try again.",
        ),
        (
            "403 Forbidden: " + PROVIDER_SECRET,
            "Upload failed",
            403,
            "Your storage didn't allow that action. Reconnect your storage or check its permissions, then try again.",
        ),
        (
            "provider timeout: " + PROVIDER_SECRET,
            "Upload failed",
            500,
            "Upload failed",
        ),
    ],
)
def test_storage_error_detail_never_contains_raw_provider_text(
    raw_message,
    default_detail,
    expected_status,
    expected_detail,
):
    with pytest.raises(HTTPException) as exc_info:
        raise_for_storage_error(RuntimeError(raw_message), default_detail=default_detail)

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail == expected_detail
    _assert_no_provider_secret(str(exc_info.value.detail))
    _assert_no_provider_secret(str(exc_info.value))


def test_default_storage_error_detail_is_user_safe():
    with pytest.raises(HTTPException) as exc_info:
        raise_for_storage_error(RuntimeError("provider timeout: " + PROVIDER_SECRET))

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Something went wrong with your storage. Please try again."
    _assert_no_provider_secret(str(exc_info.value.detail))


@pytest.mark.parametrize(
    ("raw_message", "expected_status"),
    [
        ("401 Unauthorized: access token expired", 401),
        ("403 access denied for this file", 403),
        ("Forbidden: access denied for this file", 403),
        ("access token expired", 401),
        ("provider timeout", 500),
    ],
)
def test_storage_error_status_precedence(raw_message, expected_status):
    with pytest.raises(HTTPException) as exc_info:
        raise_for_storage_error(RuntimeError(raw_message))

    assert exc_info.value.status_code == expected_status


def test_storage_error_does_not_chain_raw_provider_exception():
    with pytest.raises(HTTPException) as exc_info:
        try:
            raise RuntimeError("provider timeout: " + PROVIDER_SECRET)
        except Exception as exc:
            raise_for_storage_error(exc, default_detail="Upload failed")

    rendered_traceback = "".join(
        traceback.format_exception(type(exc_info.value), exc_info.value, exc_info.value.__traceback__)
    )
    _assert_no_provider_secret(rendered_traceback)


def _build_vault_test_app(vault_router):
    app = FastAPI()
    app.add_exception_handler(StarletteHTTPException, semptify_exception_handler)
    app.include_router(vault_router.router, prefix="/api/vault")

    from app.core.config import get_settings
    from app.core.database import get_db
    from app.core.security import yellow_access
    from app.core.user_context import StorageProvider, UserContext, UserRole

    def fake_settings():
        return SimpleNamespace(
            max_upload_size_mb=50,
            allowed_extensions="pdf,txt",
            rate_limit_window=60,
            rate_limit_max_requests=100,
        )

    def fake_user():
        return UserContext(
            user_id="GUtest1234",
            provider=StorageProvider.GOOGLE_DRIVE,
            storage_user_id="storage-user",
            access_token="valid-test-token",
            role=UserRole.TENANT,
        )

    async def fake_db():
        yield None

    app.dependency_overrides[get_settings] = fake_settings
    app.dependency_overrides[yellow_access] = fake_user
    app.dependency_overrides[get_db] = fake_db
    return app


def test_vault_upload_http_response_never_contains_raw_provider_text(monkeypatch):
    vault_router = importlib.import_module("app.modules.vault.router")

    class FailingVaultService:
        async def upload(self, **kwargs):
            raise RuntimeError("provider timeout: " + PROVIDER_SECRET)

    monkeypatch.setattr(vault_router, "HAS_VAULT_SERVICE", True)
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: FailingVaultService())
    app = _build_vault_test_app(vault_router)

    with TestClient(app) as client:
        response = client.post(
            "/api/vault/upload",
            files={"file": ("lease.pdf", b"pdf-bytes", "application/pdf")},
            data={"access_token": "valid-test-token"},
        )

    assert response.status_code == 500
    body = response.json()
    serialized = json.dumps(body)
    assert body["detail"] == "Upload failed"
    assert body["error"]["message"] == "Upload failed"
    _assert_no_provider_secret(serialized)


def test_vault_upload_http_response_classifies_access_denied_as_permission(monkeypatch):
    vault_router = importlib.import_module("app.modules.vault.router")

    class PermissionDeniedVaultService:
        async def upload(self, **kwargs):
            raise RuntimeError("403 access denied: " + PROVIDER_SECRET)

    monkeypatch.setattr(vault_router, "HAS_VAULT_SERVICE", True)
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: PermissionDeniedVaultService())
    app = _build_vault_test_app(vault_router)

    with TestClient(app) as client:
        response = client.post(
            "/api/vault/upload",
            files={"file": ("lease.pdf", b"pdf-bytes", "application/pdf")},
            data={"access_token": "valid-test-token"},
        )

    assert response.status_code == 403
    body = response.json()
    serialized = json.dumps(body)
    expected_detail = "Your storage didn't allow that action. Reconnect your storage or check its permissions, then try again."
    assert body["detail"] == expected_detail
    assert body["error"]["message"] == expected_detail
    _assert_no_provider_secret(serialized)


def test_vault_sidebar_upload_error_response_never_contains_raw_provider_text(monkeypatch):
    vault_router = importlib.import_module("app.modules.vault.router")

    class FailingStorage:
        def __init__(self):
            self.upload_calls = []

        async def upload_file(self, **kwargs):
            self.upload_calls.append(kwargs)
            raise RuntimeError("provider timeout: " + PROVIDER_SECRET)

    failing_storage = FailingStorage()
    folder_calls = []

    async def fake_ensure_vault_folders(storage, provider):
        folder_calls.append((storage, provider))

    monkeypatch.setattr(vault_router, "HAS_VAULT_SERVICE", True)
    monkeypatch.setattr(vault_router, "get_provider", lambda provider, access_token: failing_storage)
    monkeypatch.setattr(vault_router, "ensure_vault_folders", fake_ensure_vault_folders)

    import app.core.file_validator as file_validator

    monkeypatch.setattr(
        file_validator,
        "validate_upload_file",
        lambda content, filename, size: SimpleNamespace(is_valid=True, file_type="pdf"),
    )

    app = _build_vault_test_app(vault_router)
    with TestClient(app) as client:
        response = client.post(
            "/api/vault/sidebar/upload",
            files={"files": ("lease.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
            data={"metadata": json.dumps({"access_token": "valid-test-token"})},
        )

    assert response.status_code == 200
    assert len(folder_calls) == 1
    assert len(failing_storage.upload_calls) == 1
    body = response.json()
    assert body["errors"]
    assert body["errors"][0]["error_type"] == "HTTPException"
    _assert_no_provider_secret(json.dumps(body))
