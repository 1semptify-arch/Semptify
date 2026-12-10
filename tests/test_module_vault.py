"""Tests for app.services.module_vault — module-declared vault folders (F-001).

Mirrors sandbox/vault_lazy_proto/test_sim.py against the real service with
the suite's FakeStorageProvider.
"""

import json

import pytest

from app.services.module_vault import (
    ModuleFolderRegistry,
    ensure_module_folders,
    resolve_module_path,
)
from tests.test_unified_overlay_manager import FakeStorageProvider

V = "Semptify5.0/Vault"


@pytest.fixture
def provider():
    return FakeStorageProvider()


@pytest.mark.asyncio
async def test_folders_created_on_first_use(provider):
    result = await ensure_module_folders(provider, "crm")
    assert result.ok
    assert f"{V}/crm" in provider.folders
    assert f"{V}/crm/exports" in provider.folders
    assert f"{V}/crm/imports" in provider.folders
    # never-enabled module stays absent
    assert f"{V}/letters" not in provider.folders


class StrictParentStorage(FakeStorageProvider):
    """Dropbox-like fake: a leaf cannot be created unless its parent exists."""

    def __init__(self):
        super().__init__()
        self.create_calls = []

    async def create_folder(self, folder_path: str) -> bool:
        self.create_calls.append(folder_path)
        parent = folder_path.rsplit("/", 1)[0] if "/" in folder_path else ""
        if parent and parent not in self.folders:
            return False
        self.folders.add(folder_path)
        return True


@pytest.mark.asyncio
async def test_module_folders_created_parent_before_child():
    provider = StrictParentStorage()
    result = await ensure_module_folders(provider, "crm")

    assert result.ok
    assert f"{V}/crm/exports" in provider.folders
    assert provider.create_calls.index("Semptify5.0") < provider.create_calls.index(V)
    assert provider.create_calls.index(f"{V}/crm") < provider.create_calls.index(f"{V}/crm/exports")


@pytest.mark.asyncio
async def test_manifest_stamped_in_leaves(provider):
    await ensure_module_folders(provider, "crm")
    for leaf in ("crm", "crm/exports", "crm/imports"):
        path = f"{V}/{leaf}/semptify.crm.manifest.json"
        assert path in provider.files
        doc = json.loads(provider.files[path])
        assert doc["semptify_storage"] == 1
        assert doc["module"] == "crm"
        assert doc["scope"] == "drive.file"


@pytest.mark.asyncio
async def test_idempotent_no_duplicate_stamps(provider):
    await ensure_module_folders(provider, "crm")
    uploads_before = len(provider.upload_log)
    await ensure_module_folders(provider, "crm")
    assert len(provider.upload_log) == uploads_before


@pytest.mark.asyncio
async def test_module_trees_compose(provider):
    await ensure_module_folders(provider, "crm")
    await ensure_module_folders(provider, "letters")
    assert f"{V}/crm/exports" in provider.folders
    assert f"{V}/letters/sent" in provider.folders


@pytest.mark.asyncio
async def test_unknown_module_fails_closed(provider):
    with pytest.raises(KeyError):
        await ensure_module_folders(provider, "ghost")


def test_nested_path_resolves():
    assert resolve_module_path("crm", "crm/exports") == f"{V}/crm/exports"


def test_cross_module_path_rejected():
    with pytest.raises(ValueError, match="subtree"):
        resolve_module_path("evil", "crm/stolen")


def test_has_declaration():
    registry = ModuleFolderRegistry()
    assert registry.has_declaration("crm")
    assert not registry.has_declaration("ghost")


def test_registry_rejects_bad_config(tmp_path):
    (tmp_path / "bad.json").write_text('{"folder_tree": "notalist"}')
    with pytest.raises(ValueError):
        ModuleFolderRegistry(tmp_path).declaration("bad")
