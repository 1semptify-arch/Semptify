"""Provider-native download id semantics for vault storage."""

import json
import os
from urllib.parse import unquote

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import httpx
import pytest

import app.services.vault_upload_service as vault_upload_service_module
from app.services.storage import canonical_file_id_reference
from app.services.storage.dropbox import DropboxProvider
from app.services.storage.google_drive import GoogleDriveProvider
from app.services.storage.local_disk import LocalDiskProvider
from app.services.storage.onedrive import OneDriveProvider
from app.services.storage.utils import download_prefer_id
from app.services.vault_upload_service import VaultDocument, VaultUploadService

OWNER = "GUowner123"
VAULT_ID = "vault-doc-1"
STORAGE_PATH = "Semptify5.0/Vault/documents/vault-doc-1.txt"
CONTENT = b"downloaded document bytes"


@pytest.fixture
def http_requests(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=CONTENT)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return requests


class RecordingStorage:
    def __init__(self, supports_ids: bool, fail_references=()):
        self.supports_file_id_download = supports_ids
        self.fail_references = set(fail_references)
        self.calls = []

    async def download_file(self, reference: str) -> bytes:
        self.calls.append(reference)
        if reference in self.fail_references:
            raise RuntimeError("provider reference not found")
        return CONTENT


def _vault_doc(provider_file_id: str | None, storage_provider: str = "dropbox") -> VaultDocument:
    return VaultDocument(
        vault_id=VAULT_ID,
        user_id=OWNER,
        filename="probe.txt",
        safe_filename="vault-doc-1.txt",
        sha256_hash="0" * 64,
        file_size=len(CONTENT),
        mime_type="text/plain",
        document_type=None,
        description=None,
        tags=[],
        storage_path=STORAGE_PATH,
        storage_provider=storage_provider,
        provider_file_id=provider_file_id,
    )


def _service_returning_doc(monkeypatch, doc: VaultDocument, storage) -> VaultUploadService:
    service = VaultUploadService()

    async def fake_get(owner_user_id, vault_id, **_kwargs):
        assert owner_user_id == OWNER
        assert vault_id == doc.vault_id
        return doc

    monkeypatch.setattr(service.index, "get", fake_get)
    monkeypatch.setattr(
        vault_upload_service_module,
        "get_provider",
        lambda _provider_name, **_kwargs: storage,
    )
    return service


def test_canonical_file_id_reference_avoids_double_prefixing():
    assert canonical_file_id_reference("gdrive-file-id") == "id:gdrive-file-id"
    assert canonical_file_id_reference("id:dropbox-native-id") == "id:dropbox-native-id"
    assert canonical_file_id_reference("") == ""


def test_provider_file_id_capability_declarations():
    assert GoogleDriveProvider.supports_file_id_download is True
    assert DropboxProvider.supports_file_id_download is True
    assert OneDriveProvider.supports_file_id_download is False
    assert LocalDiskProvider.supports_file_id_download is False


@pytest.mark.asyncio
async def test_google_drive_downloads_direct_file_id_in_one_request(http_requests):
    provider = GoogleDriveProvider(access_token="token")

    result = await provider.download_file("id:google-file-123")

    assert result == CONTENT
    assert len(http_requests) == 1
    request = http_requests[0]
    assert request.method == "GET"
    assert request.url.path == "/drive/v3/files/google-file-123"
    assert request.url.params["alt"] == "media"


@pytest.mark.asyncio
async def test_dropbox_downloads_native_file_id_without_leading_slash(http_requests):
    provider = DropboxProvider(access_token="token")

    result = await provider.download_file("id:dropbox-native-id")

    assert result == CONTENT
    assert len(http_requests) == 1
    request = http_requests[0]
    assert request.method == "POST"
    assert json.loads(request.headers["Dropbox-API-Arg"]) == {"path": "id:dropbox-native-id"}


@pytest.mark.asyncio
async def test_dropbox_path_download_still_normalizes_to_dropbox_path(http_requests):
    provider = DropboxProvider(access_token="token")

    result = await provider.download_file(STORAGE_PATH)

    assert result == CONTENT
    assert len(http_requests) == 1
    assert json.loads(http_requests[0].headers["Dropbox-API-Arg"]) == {"path": f"/{STORAGE_PATH}"}


@pytest.mark.asyncio
async def test_onedrive_rejects_id_reference_without_network_and_downloads_by_path(http_requests):
    provider = OneDriveProvider(access_token="token")

    with pytest.raises(ValueError, match="require a path"):
        await provider.download_file("id:onedrive-item-id")
    assert http_requests == []

    result = await provider.download_file(STORAGE_PATH)

    assert result == CONTENT
    assert len(http_requests) == 1
    assert unquote(http_requests[0].url.path) == f"/v1.0/me/drive/special/approot:/{STORAGE_PATH}:/content"


@pytest.mark.asyncio
async def test_vault_download_uses_dropbox_native_id_once_without_double_prefix(monkeypatch):
    doc = _vault_doc("id:dropbox-native-id")
    storage = RecordingStorage(supports_ids=True)
    service = _service_returning_doc(monkeypatch, doc, storage)

    result = await service.get_document_content(OWNER, VAULT_ID, access_token="token")

    assert result == CONTENT
    assert storage.calls == ["id:dropbox-native-id"]


@pytest.mark.asyncio
async def test_vault_download_falls_back_to_path_after_supported_id_failure(monkeypatch):
    doc = _vault_doc("google-file-123", storage_provider="google_drive")
    storage = RecordingStorage(supports_ids=True, fail_references={"id:google-file-123"})
    service = _service_returning_doc(monkeypatch, doc, storage)

    result = await service.get_document_content(OWNER, VAULT_ID, access_token="token")

    assert result == CONTENT
    assert storage.calls == ["id:google-file-123", STORAGE_PATH]


@pytest.mark.asyncio
async def test_vault_download_never_sends_id_reference_to_path_only_provider(monkeypatch, http_requests):
    doc = _vault_doc("onedrive-item-id", storage_provider="onedrive")
    provider = OneDriveProvider(access_token="token")
    calls = []
    real_download = provider.download_file

    async def spy_download(reference: str) -> bytes:
        calls.append(reference)
        return await real_download(reference)

    monkeypatch.setattr(provider, "download_file", spy_download)
    service = _service_returning_doc(monkeypatch, doc, provider)

    result = await service.get_document_content(OWNER, VAULT_ID, access_token="token")

    assert result == CONTENT
    assert calls == [STORAGE_PATH]
    assert len(http_requests) == 1
    assert unquote(http_requests[0].url.path) == f"/v1.0/me/drive/special/approot:/{STORAGE_PATH}:/content"


@pytest.mark.asyncio
async def test_download_prefer_id_uses_canonical_id_without_double_prefix():
    storage = RecordingStorage(supports_ids=True)

    result = await download_prefer_id(storage, STORAGE_PATH, provider_file_id="id:dropbox-native-id")

    assert result == CONTENT
    assert storage.calls == ["id:dropbox-native-id"]


@pytest.mark.asyncio
async def test_download_prefer_id_falls_back_to_path_after_supported_id_failure():
    storage = RecordingStorage(supports_ids=True, fail_references={"id:google-file-123"})

    result = await download_prefer_id(storage, STORAGE_PATH, provider_file_id="google-file-123")

    assert result == CONTENT
    assert storage.calls == ["id:google-file-123", STORAGE_PATH]


@pytest.mark.asyncio
async def test_download_prefer_id_skips_id_attempt_for_path_only_provider():
    storage = RecordingStorage(supports_ids=False)

    result = await download_prefer_id(storage, STORAGE_PATH, provider_file_id="onedrive-item-id")

    assert result == CONTENT
    assert storage.calls == [STORAGE_PATH]
