"""Focused god-mode probe for vault dedupe persistence.

"Local" in this file means the dev god-mode LocalDiskProvider backing a
cloud-provider user id inside an isolated SEMPTIFY_LOCAL_STORAGE_ROOT. It does
not mean the explicit server-local provider mode or the removed pre-teardown
server-side vault/user/hash index tables.
"""

import pytest

from app.core.vault_paths import VAULT_DB_FILE
from app.services.storage.local_disk import DEV_TOKEN
from app.services.vault_upload_service import VaultUploadService

TEST_UID = "GUprobe002"
CONTENT = b"god-mode vault duplicate probe\n"


@pytest.mark.anyio
async def test_duplicate_upload_is_resolved_through_tenant_vault_db(godmode_vault):
    first_service, root = godmode_vault

    first = await first_service.upload(
        user_id=TEST_UID,
        filename="probe.txt",
        content=CONTENT,
        mime_type="text/plain",
        source_module="integration_probe",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
    )
    assert (root / first.storage_path).is_file()
    assert (root / VAULT_DB_FILE).is_file()

    independent_service = VaultUploadService()
    duplicate = await independent_service.upload(
        user_id=TEST_UID,
        filename="probe-duplicate-name.txt",
        content=CONTENT,
        mime_type="text/plain",
        source_module="integration_probe",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
    )

    assert duplicate.vault_id == first.vault_id
    assert duplicate.storage_path == first.storage_path
    assert duplicate.sha256_hash == first.sha256_hash

    documents = await independent_service.get_user_documents(TEST_UID, access_token=DEV_TOKEN)
    assert [doc.vault_id for doc in documents] == [first.vault_id]
