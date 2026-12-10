from unittest.mock import AsyncMock

import pytest

from app.core.vault_paths import SEMPTIFY_ROOT, VAULT_ROOT
from app.sdk.vault import TENANT_VAULT, VaultClient, VaultFolderSpec


class FakeStorageProvider:
    def __init__(self, exists_map):
        self.exists_map = exists_map
        self.file_exists = AsyncMock(side_effect=self._file_exists)

    async def _file_exists(self, path: str) -> bool:
        return self.exists_map.get(path, False)


@pytest.mark.anyio
async def test_vault_client_verify_folders_uses_file_exists(monkeypatch):
    storage = FakeStorageProvider(exists_map=dict.fromkeys(TENANT_VAULT.all_folders, True))

    def fake_get_provider(provider_name: str, access_token: str):
        return storage

    monkeypatch.setattr("app.services.storage.get_provider", fake_get_provider)

    client = VaultClient(
        provider="google_drive",
        access_token="mock-access-token",
        user_id="GUtest1234",
        folder_spec=TENANT_VAULT,
    )

    result = await client.verify_folders()

    assert result.all_ok is True
    assert len(result.folders) == len(TENANT_VAULT.all_folders)
    storage.file_exists.assert_awaited()


@pytest.mark.anyio
async def test_vault_client_verify_folders_reports_missing_folder(monkeypatch):
    all_folders = list(TENANT_VAULT.all_folders)
    missing_folder = all_folders[0]
    exists_map = {folder: folder != missing_folder for folder in all_folders}
    storage = FakeStorageProvider(exists_map=exists_map)

    def fake_get_provider(provider_name: str, access_token: str):
        return storage

    monkeypatch.setattr("app.services.storage.get_provider", fake_get_provider)

    client = VaultClient(
        provider="google_drive",
        access_token="mock-access-token",
        user_id="GUtest1234",
        folder_spec=TENANT_VAULT,
    )

    result = await client.verify_folders()

    assert result.all_ok is False
    assert any(folder.path == missing_folder and folder.status == "error" for folder in result.folders)
    assert any(folder.path != missing_folder and folder.status == "ok" for folder in result.folders)
    storage.file_exists.assert_awaited()


class StrictParentStorage:
    """Dropbox-like fake: a leaf cannot be created unless its parent exists."""

    def __init__(self):
        self.folders = set()
        self.calls = []

    async def create_folder(self, path: str) -> bool:
        self.calls.append(path)
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        if parent and parent not in self.folders:
            return False
        self.folders.add(path)
        return True


@pytest.mark.anyio
async def test_vault_client_create_folders_uses_parent_before_child_resolver(monkeypatch):
    storage = StrictParentStorage()
    spec = VaultFolderSpec(product_folders=(f"{VAULT_ROOT}/deep/nested",))

    def fake_get_provider(provider_name: str, access_token: str):
        return storage

    monkeypatch.setattr("app.services.storage.get_provider", fake_get_provider)
    client = VaultClient(
        provider="dropbox",
        access_token="mock-access-token",
        user_id="GUtest1234",
        folder_spec=spec,
        inter_call_delay=0,
    )

    result = await client.create_folders()

    assert result.all_ok is True
    leaf = f"{VAULT_ROOT}/deep/nested"
    parent = f"{VAULT_ROOT}/deep"
    assert leaf in storage.folders
    assert storage.calls.index(SEMPTIFY_ROOT) < storage.calls.index(VAULT_ROOT)
    assert storage.calls.index(parent) < storage.calls.index(leaf)


class ListCaptureStorage:
    def __init__(self):
        self.paths = []

    async def list_files(self, path: str):
        self.paths.append(path)
        return []


@pytest.mark.anyio
async def test_vault_client_list_files_accepts_canonical_absolute_path(monkeypatch):
    storage = ListCaptureStorage()

    def fake_get_provider(provider_name: str, access_token: str):
        return storage

    monkeypatch.setattr("app.services.storage.get_provider", fake_get_provider)
    client = VaultClient(
        provider="google_drive",
        access_token="mock-access-token",
        user_id="GUtest1234",
        folder_spec=TENANT_VAULT,
    )

    await client.list_files(f"{VAULT_ROOT}/documents")
    await client.list_files("documents")

    assert storage.paths == [f"{VAULT_ROOT}/documents", f"{VAULT_ROOT}/documents"]
