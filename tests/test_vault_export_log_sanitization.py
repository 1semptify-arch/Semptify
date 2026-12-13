"""Regression coverage for vault export exception log sanitization."""

import importlib
import io
import json
import logging
import os
import zipfile
from types import SimpleNamespace

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.log_redaction import safe_exception_log_details

# importlib.import_module returns the module object. `from app.modules.vault
# import router` resolves the package attribute, which is the APIRouter.
vault_router = importlib.import_module("app.modules.vault.router")

SENSITIVE_FILENAME = "secret tenant lease.txt"
PROVIDER_HOST = "storage-provider.invalid"
DOCUMENT_STORAGE_PATH = "Semptify5.0/Vault/documents/doc_valid.txt"
RAW_LIST_ERROR = (
    f"provider path /private/tenant/{SENSITIVE_FILENAME} host={PROVIDER_HOST} "
    "failure-marker=RAW-LIST-SECRET"
)
RAW_DOWNLOAD_ERROR = (
    f"download failed for {DOCUMENT_STORAGE_PATH} host={PROVIDER_HOST} "
    "failure-marker=RAW-DOWNLOAD-SECRET"
)
RAW_SENTINELS = (
    "RAW-LIST-SECRET",
    "RAW-DOWNLOAD-SECRET",
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """These direct unit tests do not use the global database fixture."""
    yield


def _user():
    return SimpleNamespace(user_id="GUtest1234", provider="google_drive", access_token="token")


def _patch_vault_service(monkeypatch, service):
    monkeypatch.setattr(vault_router, "HAS_VAULT_SERVICE", True)
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: service)


def _forbid_legacy_certificate_storage(monkeypatch):
    def forbidden_get_provider(*args, **kwargs):
        raise AssertionError("export used the pre-teardown certificate storage seam")

    monkeypatch.setattr(vault_router, "get_provider", forbidden_get_provider)


def _build_export_test_app():
    from app.core.config import get_settings
    from app.core.database import get_db
    from app.core.security import yellow_access

    app = FastAPI()
    app.include_router(vault_router.router, prefix="/api/vault")

    async def fake_db():
        yield None

    app.dependency_overrides[get_settings] = lambda: SimpleNamespace()
    app.dependency_overrides[yellow_access] = _user
    app.dependency_overrides[get_db] = fake_db
    return app


def _vault_doc(vault_id="doc_valid123", filename="ordinary.txt", storage_path=DOCUMENT_STORAGE_PATH, **overrides):
    values = {
        "vault_id": vault_id,
        "filename": filename,
        "storage_path": storage_path,
        "mime_type": "text/plain",
        "uploaded_at": "2026-01-01T00:00:00+00:00",
        "file_size": 11,
        "document_type": "other",
        "certificate_id": f"cert_{vault_id}",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _assert_no_sensitive_log_material(log_text: str) -> None:
    for raw_value in (SENSITIVE_FILENAME, PROVIDER_HOST, DOCUMENT_STORAGE_PATH, *RAW_SENTINELS):
        assert raw_value not in log_text
    assert "Traceback" not in log_text
    assert "traceback" not in log_text


async def _streaming_body(response) -> bytes:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)
    return b"".join(chunks)


def _zip_members(body: bytes) -> tuple[set[str], dict]:
    with zipfile.ZipFile(io.BytesIO(body)) as zf:
        return set(zf.namelist()), json.loads(zf.read("manifest.json").decode("utf-8"))


def test_safe_exception_log_details_excludes_exception_messages():
    inner_message = "inner failure-marker=RAW-INNER-SECRET path=/private/inner"
    outer_message = "outer failure-marker=RAW-OUTER-SECRET path=/private/outer"

    try:
        try:
            raise ValueError(inner_message)
        except ValueError as inner:
            raise RuntimeError(outer_message) from inner
    except RuntimeError as exc:
        exc.status_code = 503
        details = safe_exception_log_details(exc)

    assert inner_message not in details
    assert outer_message not in details
    assert "RAW-INNER-SECRET" not in details
    assert "RAW-OUTER-SECRET" not in details
    assert "exception_type=RuntimeError" in details
    assert "cause_type=ValueError" in details
    assert "http_status=503" in details
    assert "error_id=err_" in details


@pytest.mark.asyncio
async def test_export_manifest_list_failure_is_sanitized_and_response_stays_generic(monkeypatch, caplog):
    class ListFailingVaultService:
        async def get_user_documents(self, user_id, *, access_token=None):
            assert user_id == "GUtest1234"
            assert access_token == "token"
            raise RuntimeError(RAW_LIST_ERROR)

    _patch_vault_service(monkeypatch, ListFailingVaultService())
    _forbid_legacy_certificate_storage(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="app.modules.vault.router"):
        with pytest.raises(HTTPException) as exc_info:
            await vault_router.export_vault_zip(user=_user(), settings=SimpleNamespace(), db=object())

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Could not list vault documents."

    log_text = caplog.text
    _assert_no_sensitive_log_material(log_text)
    assert "export: failed to list vault documents" in log_text
    assert "exception_type=RuntimeError" in log_text
    assert "error_id=err_" in log_text


@pytest.mark.asyncio
async def test_export_document_download_failure_is_sanitized_and_manifest_marks_failure(monkeypatch, caplog):
    bad_doc = _vault_doc(
        vault_id="doc_bad1234",
        filename=SENSITIVE_FILENAME,
        storage_path=DOCUMENT_STORAGE_PATH,
    )

    class DownloadFailingVaultService:
        async def get_user_documents(self, user_id, *, access_token=None):
            assert user_id == "GUtest1234"
            assert access_token == "token"
            return [bad_doc]

        async def get_document_content(self, owner_user_id, vault_id, access_token=None):
            assert (owner_user_id, vault_id, access_token) == ("GUtest1234", bad_doc.vault_id, "token")
            raise OSError(RAW_DOWNLOAD_ERROR)

    _patch_vault_service(monkeypatch, DownloadFailingVaultService())
    _forbid_legacy_certificate_storage(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="app.modules.vault.router"):
        response = await vault_router.export_vault_zip(user=_user(), settings=SimpleNamespace(), db=object())

    assert response.status_code == 200
    assert response.media_type == "application/zip"
    assert response.headers["X-Export-Count"] == "1"

    body = await _streaming_body(response)
    members, manifest = _zip_members(body)
    assert members == {"manifest.json"}
    assert manifest["total_documents"] == 1
    assert manifest["included"] == 0
    assert manifest["failed"] == 1
    assert manifest["documents"][0]["document_id"] == bad_doc.vault_id
    assert manifest["documents"][0]["status"] == "failed_to_download"
    assert manifest["documents"][0]["storage_path_present"] is True

    log_text = caplog.text
    _assert_no_sensitive_log_material(log_text)
    assert "export: could not download doc_bad1234" in log_text
    assert "exception_type=OSError" in log_text
    assert "error_id=err_" in log_text


@pytest.mark.asyncio
async def test_export_document_download_failure_is_sanitized_and_export_continues(monkeypatch, caplog):
    good_doc = _vault_doc(
        vault_id="doc_good1234",
        filename="ordinary.txt",
        storage_path="Semptify5.0/Vault/documents/doc_good1234.txt",
    )
    bad_doc = _vault_doc(
        vault_id="doc_bad1234",
        filename=SENSITIVE_FILENAME,
        storage_path=DOCUMENT_STORAGE_PATH,
    )

    class MixedDownloadVaultService:
        def __init__(self):
            self.content_calls = []

        async def get_user_documents(self, user_id, *, access_token=None):
            assert user_id == "GUtest1234"
            assert access_token == "token"
            return [good_doc, bad_doc]

        async def get_document_content(self, owner_user_id, vault_id, access_token=None):
            self.content_calls.append((owner_user_id, vault_id, access_token))
            if vault_id == bad_doc.vault_id:
                raise OSError(RAW_DOWNLOAD_ERROR)
            return b"document data"

    service = MixedDownloadVaultService()
    _patch_vault_service(monkeypatch, service)
    _forbid_legacy_certificate_storage(monkeypatch)

    app = _build_export_test_app()
    with caplog.at_level(logging.WARNING, logger="app.modules.vault.router"):
        with TestClient(app) as client:
            response = client.get("/api/vault/export")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["X-Export-Count"] == "2"
    assert service.content_calls == [
        ("GUtest1234", good_doc.vault_id, "token"),
        ("GUtest1234", bad_doc.vault_id, "token"),
    ]

    members, manifest = _zip_members(response.content)
    assert members == {"ordinary.txt", "manifest.json"}
    assert manifest["total_documents"] == 2
    assert manifest["included"] == 1
    assert manifest["failed"] == 1

    entries = {entry["document_id"]: entry for entry in manifest["documents"]}
    assert entries[good_doc.vault_id]["status"] == "included"
    assert entries[bad_doc.vault_id]["status"] == "failed_to_download"
    assert entries[bad_doc.vault_id]["storage_path_present"] is True

    log_text = caplog.text
    _assert_no_sensitive_log_material(log_text)
    assert "export: could not download doc_bad1234" in log_text
    assert "exception_type=OSError" in log_text
    assert "error_id=err_" in log_text
