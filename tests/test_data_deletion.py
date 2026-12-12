"""Regression tests for real tenant document deletion."""

import hashlib
import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.data_deletion import DataDeletionManager, DeletionScope, DeletionStatus
from app.core.oauth_token_manager import OAuthToken, token_manager
from app.models.models import DocumentShare, User, VaultHashIndexDB, VaultIndexDB, VaultUserIndexDB

vault_service_module = importlib.import_module("app.services.vault_upload_service")

OWNER_USER_ID = "GUowner123"
VICTIM_USER_ID = "GUvictim12"


@pytest.fixture(autouse=True)
def reset_vault_service_singleton():
    vault_service_module._vault_service = None
    yield
    vault_service_module._vault_service = None


@pytest.fixture(autouse=True)
def isolate_audit_logger(monkeypatch):
    audit_module = importlib.import_module("app.core.audit_logger")
    fake_audit = SimpleNamespace(document_deleted=lambda **kwargs: None)
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: fake_audit)
    return fake_audit


@pytest.fixture(autouse=True)
def owner_storage_token():
    token_manager.store_token(
        OWNER_USER_ID,
        OAuthToken(
            access_token="mock_access_token",
            refresh_token="mock_refresh_token",
            expires_at=None,
            provider="google_drive",
        ),
    )
    yield
    token_manager.tokens.pop(OWNER_USER_ID, None)


async def _ensure_user(db_session, user_id: str) -> None:
    if await db_session.get(User, user_id) is None:
        db_session.add(
            User(
                id=user_id,
                primary_provider="google_drive",
                storage_user_id=user_id,
                default_role="user",
            )
        )


async def _insert_vault_document(
    db_session,
    *,
    vault_id: str,
    user_id: str,
    filename: str,
    include_share: bool = False,
    storage_provider: str = "google_drive",
    hash_material: str | None = None,
    include_hash_index: bool = True,
    hash_ref_count: int = 1,
) -> VaultIndexDB:
    await _ensure_user(db_session, user_id)
    safe_filename = f"{vault_id}.pdf"
    sha256_hash = hashlib.sha256((hash_material or vault_id).encode("utf-8")).hexdigest()
    row = VaultIndexDB(
        vault_id=vault_id,
        user_id=user_id,
        filename=filename,
        safe_filename=safe_filename,
        sha256_hash=sha256_hash,
        file_size=128,
        mime_type="application/pdf",
        storage_path=f"Semptify5.0/Vault/Documents/{safe_filename}",
        provider_file_id=None,
        storage_provider=storage_provider,
        document_type="lease",
        certificate_id=None,
        source_module="test",
    )
    db_session.add(row)
    db_session.add(VaultUserIndexDB(user_id=user_id, vault_id=vault_id))
    if include_hash_index:
        db_session.add(
            VaultHashIndexDB(
                sha256_hash=sha256_hash,
                vault_id=vault_id,
                user_id=user_id,
                ref_count=hash_ref_count,
            )
        )
    if include_share:
        db_session.add(
            DocumentShare(
                id=f"share-{vault_id}",
                owner_user_id=user_id,
                vault_id=vault_id,
                recipient_identifier="advocate@example.test",
                scope="view",
                share_token=f"token-{vault_id}",
            )
        )
    await db_session.commit()
    return row


def _patch_storage_provider(monkeypatch, delete_result=True):
    provider = SimpleNamespace(delete_file=AsyncMock(return_value=delete_result))
    monkeypatch.setattr(vault_service_module, "get_provider", lambda *args, **kwargs: provider)
    return provider


async def _get_row(db_session, model, key):
    result = await db_session.execute(select(model).where(model.vault_id == key))
    return result.scalar_one_or_none()


@pytest.mark.anyio
async def test_single_document_deletion_deletes_cloud_file_and_index_rows(db_session, monkeypatch):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-delete-ok",
        user_id=OWNER_USER_ID,
        filename="lease.pdf",
        include_share=True,
    )
    provider = _patch_storage_provider(monkeypatch, delete_result=True)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=row.vault_id,
        reason="tenant requested erasure",
    )

    assert await manager.execute_deletion(request_id) is True

    request = manager.get_deletion_request(request_id)
    assert request.status == DeletionStatus.COMPLETED
    provider.delete_file.assert_awaited_once_with(row.storage_path)
    assert await _get_row(db_session, VaultIndexDB, row.vault_id) is None
    assert await _get_row(db_session, VaultUserIndexDB, row.vault_id) is None
    assert await _get_row(db_session, VaultHashIndexDB, row.vault_id) is None
    assert await _get_row(db_session, DocumentShare, row.vault_id) is None
    assert await vault_service_module.get_vault_service().get_document(row.vault_id) is None


@pytest.mark.anyio
async def test_deletion_removes_only_the_deleted_legacy_backup_entry(db_session, monkeypatch, tmp_path):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-delete-legacy",
        user_id=OWNER_USER_ID,
        filename="legacy.pdf",
    )
    service = vault_service_module.get_vault_service()
    vault_document = vault_service_module.VaultDocument
    unrelated = vault_document(
        vault_id="legacy-unrelated",
        user_id=VICTIM_USER_ID,
        filename="unrelated.pdf",
        safe_filename="unrelated.pdf",
        sha256_hash=hashlib.sha256(b"unrelated").hexdigest(),
        file_size=1,
        mime_type="application/pdf",
        document_type="lease",
        description=None,
        tags=[],
        storage_path="Semptify5.0/Vault/Documents/unrelated.pdf",
        storage_provider="google_drive",
    )
    deleted_entry = vault_document(
        vault_id=row.vault_id,
        user_id=OWNER_USER_ID,
        filename=row.filename,
        safe_filename=row.safe_filename,
        sha256_hash=row.sha256_hash,
        file_size=row.file_size,
        mime_type=row.mime_type,
        document_type=row.document_type,
        description=None,
        tags=[],
        storage_path=row.storage_path,
        storage_provider=row.storage_provider,
    )
    (tmp_path / "vault_index.json").write_text(
        json.dumps({"documents": {unrelated.vault_id: unrelated.to_dict(), row.vault_id: deleted_entry.to_dict()}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(service.index, "data_dir", tmp_path)
    _patch_storage_provider(monkeypatch, delete_result=True)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=row.vault_id,
    )

    assert await manager.execute_deletion(request_id) is True

    backup = json.loads((tmp_path / "vault_index.json").read_text(encoding="utf-8"))
    assert unrelated.vault_id in backup["documents"]
    assert row.vault_id not in backup["documents"]


@pytest.mark.anyio
async def test_deletion_repoints_shared_hash_index_to_surviving_document(db_session, monkeypatch):
    first = await _insert_vault_document(
        db_session,
        vault_id="doc-hash-first",
        user_id=OWNER_USER_ID,
        filename="first.pdf",
        hash_material="same-content",
        hash_ref_count=2,
    )
    second = await _insert_vault_document(
        db_session,
        vault_id="doc-hash-second",
        user_id=OWNER_USER_ID,
        filename="second.pdf",
        hash_material="same-content",
        include_hash_index=False,
    )
    _patch_storage_provider(monkeypatch, delete_result=True)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=first.vault_id,
    )

    assert await manager.execute_deletion(request_id) is True

    assert await _get_row(db_session, VaultIndexDB, first.vault_id) is None
    assert await _get_row(db_session, VaultIndexDB, second.vault_id) is not None
    hash_result = await db_session.execute(
        select(VaultHashIndexDB).where(VaultHashIndexDB.sha256_hash == first.sha256_hash)
    )
    hash_index = hash_result.scalar_one()
    assert hash_index.vault_id == second.vault_id
    assert hash_index.user_id == OWNER_USER_ID
    assert hash_index.ref_count == 1


@pytest.mark.anyio
async def test_local_document_deletion_removes_file_without_cloud_token(db_session, monkeypatch, tmp_path):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-delete-local",
        user_id=OWNER_USER_ID,
        filename="local.pdf",
        storage_provider="local",
    )
    service = vault_service_module.get_vault_service()
    monkeypatch.setattr(service, "_local_dir", tmp_path)
    local_file = tmp_path / row.storage_path
    local_file.parent.mkdir(parents=True, exist_ok=True)
    local_file.write_bytes(b"local document")
    token_manager.tokens.pop(OWNER_USER_ID, None)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=row.vault_id,
    )

    assert await manager.execute_deletion(request_id) is True

    assert not local_file.exists()
    assert await _get_row(db_session, VaultIndexDB, row.vault_id) is None


@pytest.mark.anyio
async def test_single_document_deletion_cannot_delete_foreign_document(db_session, monkeypatch):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-foreign-erasure",
        user_id=VICTIM_USER_ID,
        filename="victim-lease.pdf",
    )
    provider = _patch_storage_provider(monkeypatch, delete_result=True)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=row.vault_id,
    )

    assert await manager.execute_deletion(request_id) is False

    request = manager.get_deletion_request(request_id)
    assert request.status == DeletionStatus.FAILED
    assert any("not_found_or_forbidden" in entry for entry in request.audit_log)
    provider.delete_file.assert_not_called()
    assert await _get_row(db_session, VaultIndexDB, row.vault_id) is not None


@pytest.mark.anyio
async def test_unconfirmed_cloud_delete_fails_precisely_and_preserves_index(db_session, monkeypatch):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-delete-unconfirmed",
        user_id=OWNER_USER_ID,
        filename="unconfirmed.pdf",
    )
    provider = _patch_storage_provider(monkeypatch, delete_result=False)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=row.vault_id,
    )

    assert await manager.execute_deletion(request_id) is False

    request = manager.get_deletion_request(request_id)
    assert request.status == DeletionStatus.FAILED
    assert any("storage_delete_unconfirmed" in entry for entry in request.audit_log)
    provider.delete_file.assert_awaited_once_with(row.storage_path)
    assert await _get_row(db_session, VaultIndexDB, row.vault_id) is not None


@pytest.mark.anyio
async def test_missing_cloud_token_fails_precisely_without_provider_call(db_session, monkeypatch):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-delete-no-token",
        user_id=OWNER_USER_ID,
        filename="no-token.pdf",
    )
    provider = _patch_storage_provider(monkeypatch, delete_result=True)
    token_manager.tokens.pop(OWNER_USER_ID, None)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=row.vault_id,
    )

    assert await manager.execute_deletion(request_id) is False

    request = manager.get_deletion_request(request_id)
    assert request.status == DeletionStatus.FAILED
    assert any("missing_access_token" in entry for entry in request.audit_log)
    provider.delete_file.assert_not_called()
    assert await _get_row(db_session, VaultIndexDB, row.vault_id) is not None


@pytest.mark.anyio
async def test_provider_exception_fails_precisely_and_preserves_index(db_session, monkeypatch):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-delete-provider-error",
        user_id=OWNER_USER_ID,
        filename="provider-error.pdf",
    )
    provider = _patch_storage_provider(monkeypatch, delete_result=True)
    provider.delete_file.side_effect = RuntimeError("provider unavailable")

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(
        OWNER_USER_ID,
        DeletionScope.SINGLE_DOCUMENT,
        target_id=row.vault_id,
    )

    assert await manager.execute_deletion(request_id) is False

    request = manager.get_deletion_request(request_id)
    assert request.status == DeletionStatus.FAILED
    assert any("storage_delete_error" in entry for entry in request.audit_log)
    assert await _get_row(db_session, VaultIndexDB, row.vault_id) is not None


@pytest.mark.anyio
async def test_all_documents_deletion_deletes_only_owner_docs_and_reports_partial_failure(db_session, monkeypatch):
    ok_row = await _insert_vault_document(
        db_session,
        vault_id="doc-all-ok",
        user_id=OWNER_USER_ID,
        filename="ok.pdf",
    )
    failed_row = await _insert_vault_document(
        db_session,
        vault_id="doc-all-fails",
        user_id=OWNER_USER_ID,
        filename="fails.pdf",
    )
    victim_row = await _insert_vault_document(
        db_session,
        vault_id="doc-all-victim",
        user_id=VICTIM_USER_ID,
        filename="victim.pdf",
    )

    provider = SimpleNamespace(delete_file=AsyncMock(side_effect=lambda path: path != failed_row.storage_path))
    monkeypatch.setattr(vault_service_module, "get_provider", lambda *args, **kwargs: provider)

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(OWNER_USER_ID, DeletionScope.ALL_DOCUMENTS)

    assert await manager.execute_deletion(request_id) is False

    request = manager.get_deletion_request(request_id)
    assert request.status == DeletionStatus.FAILED
    assert provider.delete_file.await_count == 2
    attempted_paths = {call.args[0] for call in provider.delete_file.await_args_list}
    assert attempted_paths == {ok_row.storage_path, failed_row.storage_path}
    assert victim_row.storage_path not in attempted_paths
    assert await _get_row(db_session, VaultIndexDB, ok_row.vault_id) is None
    assert await _get_row(db_session, VaultIndexDB, failed_row.vault_id) is not None
    assert await _get_row(db_session, VaultIndexDB, victim_row.vault_id) is not None
    assert any(failed_row.vault_id in entry and "storage_delete_unconfirmed" in entry for entry in request.audit_log)
    assert any("1 failed" in entry for entry in request.audit_log)


@pytest.mark.anyio
async def test_document_listing_failure_is_reported_instead_of_treated_as_empty(db_session, monkeypatch):
    service = vault_service_module.get_vault_service()
    monkeypatch.setattr(
        service,
        "get_user_documents",
        AsyncMock(side_effect=RuntimeError("vault index unavailable")),
    )

    manager = DataDeletionManager()
    request_id = manager.create_deletion_request(OWNER_USER_ID, DeletionScope.ALL_DOCUMENTS)

    assert await manager.execute_deletion(request_id) is False

    request = manager.get_deletion_request(request_id)
    assert request.status == DeletionStatus.FAILED
    assert any("list" in entry.lower() and "vault index unavailable" in entry for entry in request.audit_log)


@pytest.mark.anyio
async def test_gdpr_deletion_request_executes_real_document_deletion(db_session, monkeypatch):
    row = await _insert_vault_document(
        db_session,
        vault_id="doc-gdpr-delete",
        user_id=OWNER_USER_ID,
        filename="gdpr.pdf",
    )
    provider = _patch_storage_provider(monkeypatch, delete_result=True)

    from app.core.gdpr_compliance import GDPRComplianceManager

    manager = GDPRComplianceManager()
    request_id = manager.create_data_request(OWNER_USER_ID, "deletion", "system", "test")

    assert await manager.process_data_request(request_id) is True

    request = manager.get_data_request(request_id)
    assert request.status == "completed"
    provider.delete_file.assert_awaited_once_with(row.storage_path)
    assert await _get_row(db_session, VaultIndexDB, row.vault_id) is None
