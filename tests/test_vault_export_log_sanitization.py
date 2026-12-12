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
from fastapi import HTTPException

from app.core.log_redaction import safe_exception_log_details
from app.core.vault_paths import VAULT_CERTIFICATES

# importlib.import_module returns the module object. `from app.modules.vault
# import router` resolves the package attribute, which is the APIRouter.
vault_router = importlib.import_module("app.modules.vault.router")

SENSITIVE_FILENAME = "secret tenant lease.txt"
SENSITIVE_CERTIFICATE_NAME = "certificate for secret tenant lease.json"
PROVIDER_HOST = "storage-provider.invalid"
DOCUMENT_STORAGE_PATH = "Semptify5.0/Vault/documents/doc_valid.txt"
RAW_LIST_ERROR = (
    f"provider path /private/tenant/{SENSITIVE_FILENAME} host={PROVIDER_HOST} "
    "failure-marker=RAW-LIST-SECRET"
)
RAW_CERT_ERROR = (
    f"certificate backend read /private/tenant/{SENSITIVE_FILENAME} host={PROVIDER_HOST} "
    "failure-marker=RAW-CERT-SECRET"
)
RAW_DOWNLOAD_ERROR = (
    f"download failed for {DOCUMENT_STORAGE_PATH} host={PROVIDER_HOST} "
    "failure-marker=RAW-DOWNLOAD-SECRET"
)
RAW_SENTINELS = (
    "RAW-LIST-SECRET",
    "RAW-CERT-SECRET",
    "RAW-DOWNLOAD-SECRET",
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """These direct unit tests do not use the global database fixture."""
    yield


def _user():
    return SimpleNamespace(user_id="GUtest1234", provider="google_drive", access_token="token")


def _patch_storage(monkeypatch, storage):
    monkeypatch.setattr(vault_router, "get_provider", lambda provider, access_token: storage)


def _certificate(**overrides):
    cert = {
        "document_id": "doc_valid123",
        "original_filename": "ordinary.txt",
        "storage_path": DOCUMENT_STORAGE_PATH,
        "mime_type": "text/plain",
        "uploaded_at": "2026-01-01T00:00:00+00:00",
        "file_size": 11,
    }
    cert.update(overrides)
    return cert


def _assert_no_sensitive_log_material(log_text: str) -> None:
    for raw_value in (SENSITIVE_FILENAME, SENSITIVE_CERTIFICATE_NAME, PROVIDER_HOST, DOCUMENT_STORAGE_PATH, *RAW_SENTINELS):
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
async def test_export_certificate_list_failure_is_sanitized_and_response_stays_generic(monkeypatch, caplog):
    class ListFailingStorage:
        async def list_files(self, path):
            assert path == VAULT_CERTIFICATES
            raise RuntimeError(RAW_LIST_ERROR)

    _patch_storage(monkeypatch, ListFailingStorage())

    with caplog.at_level(logging.ERROR, logger="app.modules.vault.router"):
        with pytest.raises(HTTPException) as exc_info:
            await vault_router.export_vault_zip(user=_user(), settings=SimpleNamespace(), db=object())

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Could not list vault documents."

    log_text = caplog.text
    _assert_no_sensitive_log_material(log_text)
    assert "export: failed to list certificates" in log_text
    assert "exception_type=RuntimeError" in log_text
    assert "error_id=err_" in log_text


@pytest.mark.asyncio
async def test_export_certificate_download_failure_omits_certificate_filename_and_export_continues(monkeypatch, caplog):
    class CertSkippingStorage:
        async def list_files(self, path):
            assert path == VAULT_CERTIFICATES
            return [SimpleNamespace(name=SENSITIVE_CERTIFICATE_NAME), SimpleNamespace(name="valid.json")]

        async def download_file(self, path):
            if path.endswith(SENSITIVE_CERTIFICATE_NAME):
                raise TimeoutError(RAW_CERT_ERROR)
            if path.endswith("/valid.json"):
                return json.dumps(_certificate()).encode("utf-8")
            if path == DOCUMENT_STORAGE_PATH:
                return b"document data"
            raise AssertionError(f"unexpected download path: {path}")

    _patch_storage(monkeypatch, CertSkippingStorage())

    with caplog.at_level(logging.WARNING, logger="app.modules.vault.router"):
        response = await vault_router.export_vault_zip(user=_user(), settings=SimpleNamespace(), db=object())

    assert response.status_code == 200
    assert response.media_type == "application/zip"
    assert response.headers["X-Export-Count"] == "1"

    body = await _streaming_body(response)
    members, manifest = _zip_members(body)
    assert members == {"ordinary.txt", "manifest.json"}
    assert manifest["total_documents"] == 1
    assert manifest["included"] == 1
    assert manifest["failed"] == 0
    assert manifest["documents"][0]["status"] == "included"

    log_text = caplog.text
    _assert_no_sensitive_log_material(log_text)
    assert "export: skipping certificate" in log_text
    assert "exception_type=TimeoutError" in log_text
    assert "error_id=err_" in log_text


@pytest.mark.asyncio
async def test_export_document_download_failure_is_sanitized_and_manifest_marks_failure(monkeypatch, caplog):
    class DocumentDownloadFailingStorage:
        async def list_files(self, path):
            assert path == VAULT_CERTIFICATES
            return [SimpleNamespace(name="valid.json")]

        async def download_file(self, path):
            if path.endswith("/valid.json"):
                return json.dumps(_certificate()).encode("utf-8")
            if path == DOCUMENT_STORAGE_PATH:
                raise OSError(RAW_DOWNLOAD_ERROR)
            raise AssertionError(f"unexpected download path: {path}")

    _patch_storage(monkeypatch, DocumentDownloadFailingStorage())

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
    assert manifest["documents"][0]["document_id"] == "doc_valid123"
    assert manifest["documents"][0]["status"] == "failed_to_download"

    log_text = caplog.text
    _assert_no_sensitive_log_material(log_text)
    assert "export: could not download doc_valid123" in log_text
    assert "exception_type=OSError" in log_text
    assert "error_id=err_" in log_text
