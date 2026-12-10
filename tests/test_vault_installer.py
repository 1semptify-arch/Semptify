import pytest

from app.core.vault_paths import (
    VAULT_CERTIFICATES,
    VAULT_DOCUMENTS,
    VAULT_TIMELINE_EVENTS_FILE,
)
from app.modules.vault_installer.installer import VaultInstaller


def test_vault_installer_additional_folders_are_canonical():
    installer = VaultInstaller(provider_name="google_drive", access_token="tok", user_id="UID123")

    # The installer uses TENANT_VAULT folder spec. Only documents and certificates
    # are created at onboarding time; overlay, timeline, and filedored folders are
    # created on-demand when those features are first used.
    assert installer.vault_client.folder_spec.product_folders == (
        VAULT_DOCUMENTS,
        VAULT_CERTIFICATES,
    )


def test_vault_installer_folder_spec_has_no_duplicate_folders():
    installer = VaultInstaller(provider_name="google_drive", access_token="tok", user_id="UID123")
    all_folders = installer.vault_client.folder_spec.all_folders

    assert len(set(all_folders)) == len(all_folders)


class FakeUploadStorage:
    def __init__(self):
        self.folders = set()
        self.uploads = []

    async def create_folder(self, folder_path: str) -> bool:
        self.folders.add(folder_path)
        return True

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        path = f"{destination_path}/{filename}"
        self.uploads.append(path)
        return {"path": path, "size": len(file_content), "mime_type": mime_type}


@pytest.mark.asyncio
async def test_installer_data_files_do_not_seed_cloud_timeline(monkeypatch):
    storage = FakeUploadStorage()

    def fake_get_provider(provider_name: str, access_token: str):
        return storage

    monkeypatch.setattr("app.services.storage.get_provider", fake_get_provider)
    installer = VaultInstaller(provider_name="google_drive", access_token="tok", user_id="UID123")
    results = {"files_created": [], "errors": []}

    await installer._create_data_files(results)

    assert not results["errors"]
    assert f"{VAULT_DOCUMENTS}/index.json" in storage.uploads
    assert VAULT_TIMELINE_EVENTS_FILE not in storage.uploads
    assert not any(path.endswith("/events.json") for path in results["files_created"])
