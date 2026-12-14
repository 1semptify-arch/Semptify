"""Regression tests for cloud-sync document upload storage-contract use."""

import json
import os

os.environ["TESTING"] = "true"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

import pytest

from app.core.utc import utc_now
from app.modules.cloud_sync.service import UserCloudSync
from app.services.storage.base import StorageFile, StorageProvider
from app.services.storage.local_disk import LocalDiskProvider

CONTENT = b"lease pdf bytes"
DOCUMENTS_FOLDER = ".semptify/documents"
DOCUMENT_PATH = f"{DOCUMENTS_FOLDER}/lease.pdf"
INDEX_PATH = f"{DOCUMENTS_FOLDER}/index.json"


class FakeStorageProvider(StorageProvider):
    """In-memory provider implementing the canonical StorageProvider contract."""

    supports_file_id_download = True

    def __init__(self, fail_upload_filenames=(), fail_folder_paths=()):
        self.fail_upload_filenames = set(fail_upload_filenames)
        self.fail_folder_paths = set(fail_folder_paths)
        self.files = {}
        self.identities = {}
        self.upload_calls = []
        self.download_calls = []
        self.create_folder_calls = []

    @property
    def provider_name(self) -> str:
        return "fake"

    async def is_connected(self) -> bool:
        return True

    async def upload_file(
        self,
        file_content: bytes,
        destination_path: str,
        filename: str,
        mime_type: str | None = None,
    ) -> StorageFile:
        self.upload_calls.append(
            {
                "file_content": file_content,
                "destination_path": destination_path,
                "filename": filename,
                "mime_type": mime_type,
            }
        )
        if filename in self.fail_upload_filenames:
            raise RuntimeError(f"upload failed for {filename}")

        path = f"{destination_path}/{filename}" if destination_path else filename
        storage_file = StorageFile(
            id=f"provider-{len(self.upload_calls)}",
            name=filename,
            path=path,
            size=len(file_content),
            mime_type=mime_type or "application/octet-stream",
            modified_at=utc_now(),
        )
        self.files[path] = file_content
        self.identities[path] = storage_file
        return storage_file

    async def download_file(self, file_path: str) -> bytes:
        self.download_calls.append(file_path)
        if file_path.startswith("id:"):
            provider_id = file_path.removeprefix("id:")
            match = next((sf for sf in self.identities.values() if sf.id == provider_id), None)
            if match is None:
                raise FileNotFoundError(file_path)
            file_path = match.path
        if file_path not in self.files:
            raise FileNotFoundError(file_path)
        return self.files[file_path]

    async def delete_file(self, file_path: str) -> bool:
        return self.files.pop(file_path, None) is not None

    async def list_files(self, folder_path: str = "/", recursive: bool = False) -> list[StorageFile]:
        return list(self.identities.values())

    async def file_exists(self, file_path: str) -> bool:
        return file_path in self.files

    async def create_folder(self, folder_path: str) -> bool:
        self.create_folder_calls.append(folder_path)
        return folder_path not in self.fail_folder_paths


@pytest.mark.asyncio
async def test_upload_document_uses_provider_contract_and_persists_returned_identity():
    storage = FakeStorageProvider()
    sync = UserCloudSync(storage, "GUowner123")
    metadata = {
        "document_type": "lease",
        "mime_type": "application/pdf",
        "id": "attacker-id",
        "cloud_id": "attacker-cloud-id",
        "filename": "attacker.pdf",
        "path": "attacker/path.pdf",
        "size": 1,
        "uploaded_at": "attacker-timestamp",
    }

    result = await sync.upload_document("lease.pdf", CONTENT, metadata)

    assert result == "provider-1"
    assert storage.create_folder_calls[0] == DOCUMENTS_FOLDER
    assert storage.upload_calls[0] == {
        "file_content": CONTENT,
        "destination_path": DOCUMENTS_FOLDER,
        "filename": "lease.pdf",
        "mime_type": "application/pdf",
    }
    assert storage.files[DOCUMENT_PATH] == CONTENT

    index_call = storage.upload_calls[-1]
    assert index_call["destination_path"] == DOCUMENTS_FOLDER
    assert index_call["filename"] == "index.json"
    assert index_call["mime_type"] == "application/json"

    index = json.loads(storage.files[INDEX_PATH].decode("utf-8"))
    assert index["count"] == 1
    entry = index["documents"][0]
    assert entry["id"] == "provider-1"
    assert entry["cloud_id"] == "provider-1"
    assert entry["filename"] == "lease.pdf"
    assert entry["path"] == DOCUMENT_PATH
    assert entry["size"] == len(CONTENT)
    assert entry["mime_type"] == "application/pdf"
    assert entry["document_type"] == "lease"
    assert entry["uploaded_at"] != "attacker-timestamp"


@pytest.mark.asyncio
async def test_upload_document_folder_failure_returns_none_before_provider_write():
    storage = FakeStorageProvider(fail_folder_paths={DOCUMENTS_FOLDER})
    sync = UserCloudSync(storage, "GUowner123")

    result = await sync.upload_document("lease.pdf", CONTENT, {"mime_type": "application/pdf"})

    assert result is None
    assert storage.upload_calls == []
    assert INDEX_PATH not in storage.files


@pytest.mark.asyncio
async def test_upload_document_provider_failure_returns_none_without_index_write():
    storage = FakeStorageProvider(fail_upload_filenames={"lease.pdf"})
    sync = UserCloudSync(storage, "GUowner123")

    result = await sync.upload_document("lease.pdf", CONTENT, {"mime_type": "application/pdf"})

    assert result is None
    assert [call["filename"] for call in storage.upload_calls] == ["lease.pdf"]
    assert INDEX_PATH not in storage.files


@pytest.mark.asyncio
async def test_upload_document_index_failure_returns_none_instead_of_false_success():
    storage = FakeStorageProvider(fail_upload_filenames={"index.json"})
    sync = UserCloudSync(storage, "GUowner123")

    result = await sync.upload_document("lease.pdf", CONTENT, {"mime_type": "application/pdf"})

    assert result is None
    assert [call["filename"] for call in storage.upload_calls] == ["lease.pdf", "index.json"]
    assert INDEX_PATH not in storage.files


@pytest.mark.asyncio
async def test_uploaded_provider_identity_is_used_for_later_download():
    storage = FakeStorageProvider()
    sync = UserCloudSync(storage, "GUowner123")

    file_id = await sync.upload_document("lease.pdf", CONTENT, {"mime_type": "application/pdf"})
    storage.download_calls.clear()

    content = await sync.download_document(file_id)

    assert content == CONTENT
    assert storage.download_calls[-1] == "id:provider-1"


@pytest.mark.asyncio
async def test_upload_document_round_trips_through_real_local_disk_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path))
    storage = LocalDiskProvider()
    sync = UserCloudSync(storage, "GUowner123")

    file_id = await sync.upload_document("lease.pdf", CONTENT, {"mime_type": "application/pdf"})
    content = await sync.download_document(file_id)

    assert file_id == "/.semptify/documents/lease.pdf"
    assert content == CONTENT
    assert (tmp_path / ".semptify" / "documents" / "lease.pdf").read_bytes() == CONTENT
    assert (tmp_path / ".semptify" / "documents" / "index.json").exists()
