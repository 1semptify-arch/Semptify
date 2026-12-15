from pathlib import Path

import pytest

from app.services.vault_upload_service import VaultDocumentIndex, VaultUploadService

TEST_UID = "GUtest1234"


def _isolated_vault_service(tmp_path, monkeypatch) -> VaultUploadService:
    """Fresh service whose reads/writes share one god-mode tree.

    Zero-possession: the manifest lives in vault.db inside the tenant's vault,
    so the upload provider must match the user-prefix provider — DEV_TOKEN
    maps every provider to the god-mode LocalDiskProvider rooted at
    SEMPTIFY_LOCAL_STORAGE_ROOT. (storage_provider="local" for a cloud-
    prefixed user writes the manifest server-local while reads resolve the
    god-mode root — never consistent.)
    """
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))
    return VaultUploadService()


@pytest.mark.anyio
async def test_upload_creates_overlay_manifest(tmp_path, monkeypatch):
    service = _isolated_vault_service(tmp_path, monkeypatch)
    overlays = []

    async def fake_overlay(doc, overlay_type, payload, metadata=None, **kwargs):
        overlays.append(
            {
                "vault_id": doc.vault_id,
                "overlay_type": overlay_type,
                "payload": payload,
                "metadata": metadata,
            }
        )

    monkeypatch.setattr(service, "_create_unified_overlay", fake_overlay)

    from app.services.storage.local_disk import DEV_TOKEN

    doc = await service.upload(
        user_id=TEST_UID,
        filename="lease.pdf",
        content=b"pdf-bytes",
        mime_type="application/pdf",
        source_module="documents",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
    )

    assert doc is not None
    assert overlays
    assert overlays[0]["overlay_type"] == "vault_upload_manifest"
    assert overlays[0]["payload"]["content_hash"]


@pytest.mark.anyio
async def test_mark_processed_and_update_type_emit_overlay_records(tmp_path, monkeypatch):
    service = _isolated_vault_service(tmp_path, monkeypatch)
    overlays = []

    async def fake_overlay(doc, overlay_type, payload, metadata=None, **kwargs):
        overlays.append(
            {
                "vault_id": doc.vault_id,
                "overlay_type": overlay_type,
                "payload": payload,
                "metadata": metadata,
            }
        )

    monkeypatch.setattr(service, "_create_unified_overlay", fake_overlay)

    from app.services.storage.local_disk import DEV_TOKEN

    doc = await service.upload(
        user_id=TEST_UID,
        filename="notice.txt",
        content=b"notice data",
        mime_type="text/plain",
        source_module="intake",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
    )

    await service.mark_processed(
        TEST_UID, doc.vault_id, extracted_data={"entities": ["tenant"]}, access_token=DEV_TOKEN
    )
    # eviction_notice is one of the 12 canonical DOCUMENT_TYPES union values.
    await service.update_document_type(TEST_UID, doc.vault_id, "eviction_notice", access_token=DEV_TOKEN)

    overlay_types = [item["overlay_type"] for item in overlays]
    assert "document_extraction" in overlay_types
    assert "document_classification" in overlay_types


@pytest.mark.anyio
async def test_vault_index_rejects_immutable_field_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))
    service = VaultUploadService()
    index = service.index

    from app.services.vault_upload_service import VaultDocument

    doc = VaultDocument(
        vault_id="v1",
        user_id="GUtest1234",
        filename="lease.pdf",
        safe_filename="v1.pdf",
        sha256_hash="abc",
        file_size=10,
        mime_type="application/pdf",
        document_type="lease",
        description=None,
        tags=[],
        storage_path=str(Path("x") / "v1.pdf"),
        storage_provider="local",
        certificate_id="c1",
        uploaded_at="2026-04-05T00:00:00+00:00",
    )
    from app.services.storage.local_disk import DEV_TOKEN

    doc.storage_provider = "google_drive"
    await index.add(doc, access_token=DEV_TOKEN)

    with pytest.raises(ValueError):
        await index.update(TEST_UID, "v1", sha256_hash="different", access_token=DEV_TOKEN)


@pytest.mark.anyio
async def test_upload_rejects_disallowed_extension(tmp_path, monkeypatch):
    service = _isolated_vault_service(tmp_path, monkeypatch)

    with pytest.raises(ValueError):
        await service.upload(
            user_id=TEST_UID,
            filename="malware.exe",
            content=b"bad",
            mime_type="application/octet-stream",
            source_module="documents",
            storage_provider="google_drive",
        )
