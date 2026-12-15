import pytest

from app.core.vault_paths import SYSTEM_FOLDER, VAULT_ROOT
from app.sdk.external.context import ExternalModuleContext
from app.sdk.external.permissions import PermissionDeniedError, PermissionSet
from app.sdk.external.vault_client import VaultClient as ExternalVaultClient
from app.sdk.vault import TENANT_VAULT


class RecordingStorageProvider:
    def __init__(self):
        self.files = {}
        self.folders = set()
        self.uploads = []
        self.downloads = []
        self.deletes = []

    async def create_folder(self, folder_path: str) -> bool:
        self.folders.add(folder_path)
        return True

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        full_path = f"{destination_path}/{filename}"
        self.files[full_path] = file_content
        self.uploads.append(
            {
                "content": file_content,
                "destination_path": destination_path,
                "filename": filename,
                "mime_type": mime_type,
            }
        )
        return {"path": full_path, "size": len(file_content)}

    async def download_file(self, file_path: str) -> bytes:
        self.downloads.append(file_path)
        return self.files[file_path]

    async def delete_file(self, file_path: str) -> bool:
        self.deletes.append(file_path)
        return self.files.pop(file_path, None) is not None


def _context(*permissions: str) -> ExternalModuleContext:
    return ExternalModuleContext(
        module_name="contract-test-module",
        vendor="contract-test-vendor",
        user_id="GUtest1234",
        permissions=PermissionSet(permissions),
    )


def _client(monkeypatch, storage: RecordingStorageProvider, permissions=("vault.read", "vault.write")):
    def fake_get_provider(provider_name: str, access_token: str):
        return storage

    monkeypatch.setattr("app.services.storage.get_provider", fake_get_provider)
    return ExternalVaultClient(
        ctx=_context(*permissions),
        provider="google_drive",
        access_token="mock-access-token",
        folder_spec=TENANT_VAULT,
    )


@pytest.mark.anyio
async def test_external_vault_file_round_trip_uses_internal_subfolder_filename_contract(monkeypatch):
    storage = RecordingStorageProvider()
    client = _client(monkeypatch, storage)
    content = b"tenant-controlled test bytes"
    canonical_path = f"{VAULT_ROOT}/documents/nested/note.txt"

    upload_result = await client.upload_file("documents/nested/note.txt", content)

    assert upload_result["path"] == canonical_path
    assert storage.uploads == [
        {
            "content": content,
            "destination_path": f"{VAULT_ROOT}/documents/nested",
            "filename": "note.txt",
            "mime_type": None,
        }
    ]
    assert storage.files[canonical_path] == content

    assert await client.read_file("documents/nested/note.txt") == content
    assert storage.downloads == [canonical_path]

    assert await client.delete_file("documents/nested/note.txt") is True
    assert storage.deletes == [canonical_path]
    assert canonical_path not in storage.files


@pytest.mark.anyio
async def test_external_vault_file_path_accepts_canonical_absolute_vault_path(monkeypatch):
    storage = RecordingStorageProvider()
    client = _client(monkeypatch, storage)
    content = b"canonical path bytes"
    relative_path = "documents/canonical.txt"
    canonical_path = f"{VAULT_ROOT}/{relative_path}"

    await client.upload_file(canonical_path, content)

    assert storage.uploads[0]["destination_path"] == f"{VAULT_ROOT}/documents"
    assert storage.uploads[0]["filename"] == "canonical.txt"
    assert await client.read_file(f"/{canonical_path}") == content
    assert storage.downloads == [canonical_path]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "file_path,expected_error",
    [
        ("", ValueError),
        ("../documents/note.txt", ValueError),
        ("documents/../certificates/note.txt", ValueError),
        (f"{SYSTEM_FOLDER}/auth/token.enc", PermissionError),
        ("Semptify5.0/Rehome.html", PermissionError),
        ("Semptify5.0/Vault/../.semptify/vault.db", PermissionError),
    ],
)
async def test_external_vault_file_path_rejects_invalid_or_outside_vault_paths(monkeypatch, file_path, expected_error):
    storage = RecordingStorageProvider()
    client = _client(monkeypatch, storage)

    with pytest.raises(expected_error):
        await client.read_file(file_path)
    with pytest.raises(expected_error):
        await client.upload_file(file_path, b"content")
    with pytest.raises(expected_error):
        await client.delete_file(file_path)

    assert storage.uploads == []
    assert storage.downloads == []
    assert storage.deletes == []


@pytest.mark.anyio
async def test_external_vault_permissions_are_enforced_before_storage_access(monkeypatch):
    storage = RecordingStorageProvider()
    client = _client(monkeypatch, storage, permissions=())

    with pytest.raises(PermissionDeniedError, match="Permission denied"):
        await client.read_file("documents/note.txt")
    with pytest.raises(PermissionDeniedError, match="Permission denied"):
        await client.upload_file("documents/note.txt", b"content")
    with pytest.raises(PermissionDeniedError, match="Permission denied"):
        await client.delete_file("documents/note.txt")

    assert storage.uploads == []
    assert storage.downloads == []
    assert storage.deletes == []
