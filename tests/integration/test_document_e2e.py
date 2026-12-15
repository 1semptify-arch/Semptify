"""God-mode integration probe for the zero-possession document vault lifecycle.

The synthetic user has a Google Drive user-id prefix and every call passes the
dev god-mode token. That combination resolves to LocalDiskProvider rooted at
the test's SEMPTIFY_LOCAL_STORAGE_ROOT, so the probe exercises the real
owner-scoped vault paths without touching a cloud provider or a server-side
document manifest. Document metadata lives in the tenant-owned vault.db file.
"""

import hashlib
import json

import pytest

from app.core.vault_paths import VAULT_CERTIFICATES, VAULT_DB_FILE
from app.services.storage.local_disk import DEV_TOKEN

TEST_UID = "GUprobe001"

LEASE_TEXT = """RESIDENTIAL LEASE AGREEMENT

This lease is entered into on January 15, 2026 between Example Property
Management and Example Tenant for the rental premises identified as Unit 1.
Monthly rent: $950.00 due on the first day of each month.
Security deposit: $950.00.
Lease term begins February 1, 2026 and ends January 31, 2027.
"""

NOTICE_TEXT = """NOTICE TO VACATE

Date: February 10, 2026
To: Example Tenant
From: Example Property Management

This notice concerns the rental premises identified as Unit 1. The notice
period ends March 15, 2026.
"""


@pytest.mark.anyio
async def test_document_vault_lifecycle_uses_tenant_storage(godmode_vault):
    """Exercise upload, certification, retrieval, manifest mutation, and deletion."""
    service, root = godmode_vault
    lease_bytes = LEASE_TEXT.encode("utf-8")

    lease = await service.upload(
        user_id=TEST_UID,
        filename="lease.txt",
        content=lease_bytes,
        mime_type="text/plain",
        document_type="lease",
        description="Synthetic lease fixture",
        tags=["integration", "lease"],
        source_module="integration_probe",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
    )

    assert lease.vault_id.startswith("doc_")
    assert lease.user_id == TEST_UID
    assert lease.storage_provider == "google_drive"
    assert lease.sha256_hash == hashlib.sha256(lease_bytes).hexdigest()
    assert lease.is_certified

    lease_disk_path = root / lease.storage_path
    assert lease_disk_path.read_bytes() == lease_bytes

    certificate_path = root / VAULT_CERTIFICATES / f"{lease.certificate_id}.json"
    certificate = json.loads(certificate_path.read_text(encoding="utf-8"))
    assert certificate["vault_id"] == lease.vault_id
    assert certificate["sha256"] == lease.sha256_hash
    assert certificate["storage_path"] == lease.storage_path
    assert certificate["timestamp"]["document_hash"] == lease.sha256_hash

    assert (root / VAULT_DB_FILE).is_file()

    notice_bytes = NOTICE_TEXT.encode("utf-8")
    notice = await service.upload(
        user_id=TEST_UID,
        filename="notice.txt",
        content=notice_bytes,
        mime_type="text/plain",
        document_type="eviction_notice",
        description="Synthetic notice fixture",
        tags=["integration", "notice"],
        source_module="integration_probe",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
    )
    assert notice.vault_id != lease.vault_id

    roundtrip = await service.get_document_content(
        owner_user_id=TEST_UID,
        vault_id=notice.vault_id,
        access_token=DEV_TOKEN,
    )
    assert roundtrip == notice_bytes

    all_documents = await service.get_user_documents(TEST_UID, access_token=DEV_TOKEN)
    assert {doc.vault_id for doc in all_documents} == {lease.vault_id, notice.vault_id}

    processed_lease = await service.mark_processed(
        owner_user_id=TEST_UID,
        vault_id=lease.vault_id,
        access_token=DEV_TOKEN,
        storage_provider="google_drive",
    )
    assert processed_lease is not None
    assert processed_lease.processed is True
    assert await service.get_processed_count(TEST_UID, access_token=DEV_TOKEN) == 0

    verified_lease = await service.update_document(
        owner_user_id=TEST_UID,
        vault_id=lease.vault_id,
        access_token=DEV_TOKEN,
        storage_provider="google_drive",
        verification_state="verified",
    )
    assert verified_lease is not None
    assert verified_lease.verification_state == "verified"
    assert await service.get_processed_count(TEST_UID, access_token=DEV_TOKEN) == 1

    updated_notice = await service.update_document(
        owner_user_id=TEST_UID,
        vault_id=notice.vault_id,
        access_token=DEV_TOKEN,
        storage_provider="google_drive",
        document_type="notice_to_vacate",
        description="Updated synthetic notice fixture",
        tags=["integration", "notice", "updated"],
        event_date="2026-02-10",
        received_date="2026-02-11",
    )
    assert updated_notice is not None
    assert updated_notice.document_type == "notice_to_vacate"
    assert updated_notice.description == "Updated synthetic notice fixture"
    assert updated_notice.tags == ["integration", "notice", "updated"]
    assert updated_notice.event_date == "2026-02-10"
    assert updated_notice.received_date == "2026-02-11"

    deleted = await service.delete_document(
        owner_user_id=TEST_UID,
        vault_id=notice.vault_id,
        access_token=DEV_TOKEN,
    )
    assert deleted is True
    assert not (root / notice.storage_path).exists()
    assert (
        await service.get_document(
            owner_user_id=TEST_UID,
            vault_id=notice.vault_id,
            access_token=DEV_TOKEN,
        )
        is None
    )

    remaining_documents = await service.get_user_documents(TEST_UID, access_token=DEV_TOKEN)
    assert [doc.vault_id for doc in remaining_documents] == [lease.vault_id]
