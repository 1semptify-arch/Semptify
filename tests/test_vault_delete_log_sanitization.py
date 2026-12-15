"""Regression coverage for vault cloud-delete exception log sanitization."""

import importlib
import logging

import pytest

vus = importlib.import_module("app.services.vault_upload_service")

OWNER = "GUowner123"
VAULT_ID = "doc_delete123"
SENSITIVE_FILENAME = "secret tenant lease.txt"
PROVIDER_PATH = f"/private/tenant/{SENSITIVE_FILENAME}"
OAUTH_TOKEN = "ya29.oauth-token"
HOST_DETAIL = "storage-node-17.internal.example"
RAW_DELETE_ERROR = f"delete failed path={PROVIDER_PATH} access_token={OAUTH_TOKEN} host={HOST_DETAIL}"
RAW_VERIFY_INNER_ERROR = f"inner verifier read path={PROVIDER_PATH} refresh_token={OAUTH_TOKEN}"
RAW_VERIFY_ERROR = f"verify failed path={PROVIDER_PATH} access_token={OAUTH_TOKEN} host={HOST_DETAIL}"
SENSITIVE_MARKERS = (
    SENSITIVE_FILENAME,
    PROVIDER_PATH,
    OAUTH_TOKEN,
    HOST_DETAIL,
    RAW_DELETE_ERROR,
    RAW_VERIFY_INNER_ERROR,
    RAW_VERIFY_ERROR,
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """These direct service tests use recording fakes instead of the database."""
    yield


class RecordingIndex:
    def __init__(self, document):
        self.document = document
        self.get_calls = []
        self.delete_calls = []

    async def get(self, owner_user_id, vault_id, **kwargs):
        self.get_calls.append((owner_user_id, vault_id, kwargs))
        return self.document

    async def delete(self, owner_user_id, vault_id, **kwargs):
        self.delete_calls.append((owner_user_id, vault_id, kwargs))
        return True


class DeleteFailingStorage:
    def __init__(self):
        self.delete_calls = []

    async def delete_file(self, path):
        self.delete_calls.append(path)
        exc = RuntimeError(RAW_DELETE_ERROR)
        exc.status_code = 503
        raise exc


class VerificationFailingStorage:
    def __init__(self):
        self.delete_calls = []
        self.exists_calls = []

    async def delete_file(self, path):
        self.delete_calls.append(path)
        return True

    async def file_exists(self, path):
        self.exists_calls.append(path)
        try:
            raise ValueError(RAW_VERIFY_INNER_ERROR)
        except ValueError as cause:
            exc = OSError(RAW_VERIFY_ERROR)
            exc.status_code = 502
            raise exc from cause


def _cloud_document():
    return vus.VaultDocument(
        vault_id=VAULT_ID,
        user_id=OWNER,
        filename=SENSITIVE_FILENAME,
        safe_filename=f"{VAULT_ID}.txt",
        sha256_hash="a" * 64,
        file_size=128,
        mime_type="text/plain",
        document_type="lease",
        description=None,
        tags=[],
        storage_path="Semptify5.0/Vault/documents/doc_delete123.txt",
        storage_provider="google_drive",
    )


def _service_with_index(document):
    service = vus.VaultUploadService()
    index = RecordingIndex(document)
    service.index = index
    return service, index


def _patch_provider(monkeypatch, storage):
    monkeypatch.setattr(vus, "get_provider", lambda provider, access_token: storage)


def _assert_no_sensitive_log_material(log_text):
    for marker in SENSITIVE_MARKERS:
        assert marker not in log_text
    assert "Traceback" not in log_text
    assert "traceback" not in log_text


def _formatted_caplog_text(caplog):
    # record.getMessage() eagerly applies printf-style args; caplog.text covers
    # handler formatting. Together they catch both raw positional interpolation
    # and formatter-rendered output without depending on one capture path alone.
    return "\n".join(record.getMessage() for record in caplog.records) + "\n" + caplog.text


@pytest.mark.asyncio
async def test_cloud_delete_exception_is_sanitized_and_manifest_survives(monkeypatch, caplog):
    document = _cloud_document()
    service, index = _service_with_index(document)
    storage = DeleteFailingStorage()
    _patch_provider(monkeypatch, storage)

    with caplog.at_level(logging.WARNING, logger="app.services.vault_upload_service"):
        result = await service.delete_document(OWNER, VAULT_ID, access_token="token")

    assert result is False
    assert storage.delete_calls == [document.storage_path]
    assert index.delete_calls == []

    log_text = _formatted_caplog_text(caplog)
    _assert_no_sensitive_log_material(log_text)
    assert f"cloud delete failed for vault_id={VAULT_ID}" in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=RuntimeError" in log_text
    assert "http_status=503" in log_text


@pytest.mark.asyncio
async def test_cloud_delete_verification_exception_is_sanitized_and_manifest_survives(monkeypatch, caplog):
    document = _cloud_document()
    service, index = _service_with_index(document)
    storage = VerificationFailingStorage()
    _patch_provider(monkeypatch, storage)

    with caplog.at_level(logging.WARNING, logger="app.services.vault_upload_service"):
        result = await service.delete_document(OWNER, VAULT_ID, access_token="token")

    assert result is False
    assert storage.delete_calls == [document.storage_path]
    assert storage.exists_calls == [document.storage_path]
    assert index.delete_calls == []

    log_text = _formatted_caplog_text(caplog)
    _assert_no_sensitive_log_material(log_text)
    assert f"cloud delete verification errored for vault_id={VAULT_ID}" in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=OSError" in log_text
    assert "cause_type=ValueError" in log_text
    assert "http_status=502" in log_text
