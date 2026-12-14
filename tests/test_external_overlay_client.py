"""Regression coverage for the external OverlayClient contract wiring."""

import ast
from pathlib import Path

import pytest

from app.sdk.external.context import ExternalModuleContext
from app.sdk.external.overlay_client import OverlayClient
from app.sdk.external.permissions import Permission, PermissionDeniedError, PermissionSet


@pytest.fixture
async def setup_test_database():
    """Skip the heavyweight DB schema fixture; these tests use only vault storage."""
    yield


def _ctx(permissions: list[str]) -> ExternalModuleContext:
    return ExternalModuleContext(
        module_name="overlay-contract-test",
        vendor="semptify-test",
        user_id="GUtest1234",
        permissions=PermissionSet(permissions),
    )


@pytest.fixture
def overlay_client(tmp_path, monkeypatch) -> OverlayClient:
    """Client backed by the real overlay manager on an isolated local vault tree."""
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))
    from app.services.storage.local_disk import DEV_TOKEN

    return OverlayClient(
        ctx=_ctx([Permission.OVERLAY_READ.value, Permission.OVERLAY_WRITE.value]),
        provider="google_drive",
        access_token=DEV_TOKEN,
    )


def test_overlay_client_imports_no_phantom_module_level_overlay_functions():
    repo_root = Path(__file__).resolve().parents[1]
    source = (repo_root / "app/sdk/external/overlay_client.py").read_text(encoding="utf-8")
    imported_names = {
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module == "app.services.unified_overlay_manager"
        for alias in node.names
    }

    assert imported_names == {"get_unified_overlay_manager"}
    assert {"get_overlays", "create_overlay", "update_overlay", "delete_overlay"}.isdisjoint(imported_names)


@pytest.mark.anyio
async def test_create_overlay_round_trips_through_real_manager(overlay_client):
    created = await overlay_client.create_overlay(
        overlay_type="note",
        document_id="doc-create",
        vault_path="Semptify5.0/Vault/documents/lease.pdf",
        payload={"content": "initial note"},
        metadata={"source": "external-sdk-test"},
    )

    assert created["success"] is True
    assert created["overlay_id"].startswith("ovl")
    assert created["overlay_type"] == "note"


@pytest.mark.anyio
async def test_list_overlays_round_trips_and_applies_type_filter(overlay_client):
    note = await overlay_client.create_overlay(
        overlay_type="note",
        document_id="doc-list",
        vault_path="Semptify5.0/Vault/documents/lease.pdf",
        payload={"content": "note overlay"},
    )
    await overlay_client.create_overlay(
        overlay_type="highlight",
        document_id="doc-list",
        vault_path="Semptify5.0/Vault/documents/lease.pdf",
        payload={"text": "highlight overlay"},
    )

    overlays = await overlay_client.list_overlays(overlay_type="note", document_id="doc-list")

    assert len(overlays) == 1
    assert overlays[0]["overlay_id"] == note["overlay_id"]
    assert overlays[0]["overlay_type"] == "note"
    assert overlays[0]["payload"] == {"content": "note overlay"}


@pytest.mark.anyio
async def test_update_overlay_round_trips_through_real_manager(overlay_client):
    created = await overlay_client.create_overlay(
        overlay_type="note",
        document_id="doc-update",
        vault_path="Semptify5.0/Vault/documents/lease.pdf",
        payload={"content": "before update"},
    )

    updated = await overlay_client.update_overlay(created["overlay_id"], {"content": "after update"})

    assert updated == {"success": True, "overlay_id": created["overlay_id"]}
    overlays = await overlay_client.list_overlays(document_id="doc-update")
    assert overlays[0]["payload"] == {"content": "after update"}


@pytest.mark.anyio
async def test_delete_overlay_round_trips_through_real_manager(overlay_client):
    created = await overlay_client.create_overlay(
        overlay_type="note",
        document_id="doc-delete",
        vault_path="Semptify5.0/Vault/documents/lease.pdf",
        payload={"content": "delete me"},
    )

    deleted = await overlay_client.delete_overlay(created["overlay_id"])

    assert deleted is True
    assert await overlay_client.list_overlays(document_id="doc-delete") == []


@pytest.mark.anyio
async def test_write_permission_is_enforced_before_service_access(tmp_path, monkeypatch):
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))
    from app.services.storage.local_disk import DEV_TOKEN

    client = OverlayClient(
        ctx=_ctx([Permission.OVERLAY_READ.value]),
        provider="google_drive",
        access_token=DEV_TOKEN,
    )

    with pytest.raises(PermissionDeniedError):
        await client.create_overlay(
            overlay_type="note",
            document_id="doc-denied",
            vault_path="Semptify5.0/Vault/documents/lease.pdf",
            payload={"content": "must not persist"},
        )

    assert not (tmp_path / "local_cloud").exists()
