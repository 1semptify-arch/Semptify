"""Regression tests for vault router ownership checks and deletion safety."""

import importlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fitz
import pytest
from sqlalchemy import select

import app.services.storage as storage_services
from app.core.cookie_auth import sign_user_id
from app.core.key_derivation import encrypt_value as _encrypt_string
from app.core.oauth_token_manager import OAuthToken, token_manager
from app.core.stateless_oauth import StatelessOAuthManager
from app.core.utc import utc_now
from app.core.vault_paths import VAULT_DOCUMENTS
from app.models.models import Session as SessionModel, StorageConfig, User, VaultIndexDB

vault_router = importlib.import_module("app.modules.vault.router")
vault_service_module = importlib.import_module("app.services.vault_upload_service")

OWNER_USER_ID = "GUowner123"
VICTIM_USER_ID = "GUvictim12"


def _vault_row(vault_id: str, user_id: str, filename: str) -> VaultIndexDB:
    safe_filename = f"{vault_id}.pdf"
    return VaultIndexDB(
        vault_id=vault_id,
        user_id=user_id,
        filename=filename,
        safe_filename=safe_filename,
        sha256_hash="a" * 64,
        file_size=128,
        mime_type="application/pdf",
        storage_path=f"{VAULT_DOCUMENTS}/{safe_filename}",
        provider_file_id=None,
        storage_provider="google_drive",
        document_type="lease",
        certificate_id=None,
        source_module="test",
    )


async def _ensure_user_row(db_session, *, user_id: str, role: str = "user") -> None:
    result = await db_session.execute(select(User).where(User.id == user_id))
    if result.scalar_one_or_none() is not None:
        return
    db_session.add(
        User(
            id=user_id,
            primary_provider="google_drive",
            storage_user_id=user_id,
            default_role=role,
        )
    )


async def _insert_vault_row(
    db_session, *, vault_id: str, user_id: str, filename: str, role: str = "user"
) -> VaultIndexDB:
    await _ensure_user_row(db_session, user_id=user_id, role=role)
    row = _vault_row(vault_id, user_id, filename)
    db_session.add(row)
    await db_session.commit()
    return row


async def _seed_connected_identity(db_session, *, user_id: str, role: str) -> None:
    await _ensure_user_row(db_session, user_id=user_id, role=role)
    db_session.add(
        SessionModel(
            user_id=user_id,
            provider="google_drive",
            access_token_encrypted=_encrypt_string("mock_access_token", user_id),
            refresh_token_encrypted=_encrypt_string("mock_refresh_token", user_id),
            authenticated_at=utc_now(),
            last_activity=utc_now(),
        )
    )
    db_session.add(
        StorageConfig(
            user_id=user_id,
            primary_provider="google_drive",
            connected_providers="google_drive",
        )
    )
    await db_session.commit()
    token_manager.store_token(
        user_id,
        OAuthToken(
            access_token="mock_access_token",
            refresh_token="mock_refresh_token",
            expires_at=None,
            provider="google_drive",
        ),
    )


def _patch_storage(monkeypatch, *, content: bytes = b"document-bytes", delete_result: bool = True):
    provider = SimpleNamespace(
        download_file=AsyncMock(return_value=content),
        delete_file=AsyncMock(return_value=delete_result),
    )
    monkeypatch.setattr(vault_router, "get_provider", lambda *args, **kwargs: provider)
    monkeypatch.setattr(vault_service_module, "get_provider", lambda *args, **kwargs: provider)
    return provider


@pytest.fixture(autouse=True)
def red_provider_validation(monkeypatch):
    """Use controlled RED-access provider confirmation instead of live OAuth network calls."""
    validation = AsyncMock(return_value=True)
    monkeypatch.setattr(StatelessOAuthManager, "validate_token_with_provider", validation)
    return validation


def _blank_pdf_bytes() -> bytes:
    pdf = fitz.open()
    try:
        pdf.new_page()
        return pdf.tobytes()
    finally:
        pdf.close()


@pytest.mark.anyio
async def test_owner_can_download_own_vault_document(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-owner-dl",
        user_id=OWNER_USER_ID,
        filename="owner-lease.pdf",
    )
    provider = _patch_storage(monkeypatch, content=b"owner-document-bytes")

    response = await authenticated_client.get(f"/api/vault/{row.vault_id}/download")

    assert response.status_code == 200
    assert response.content == b"owner-document-bytes"
    provider.download_file.assert_awaited_once_with(row.storage_path)


@pytest.mark.anyio
async def test_owner_can_preview_own_vault_pdf(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-owner-preview",
        user_id=OWNER_USER_ID,
        filename="owner-preview.pdf",
    )
    provider = _patch_storage(monkeypatch, content=_blank_pdf_bytes())

    response = await authenticated_client.get(f"/api/vault/{row.vault_id}/preview.png?page=1")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/png")
    assert response.headers["x-page-count"] == "1"
    provider.download_file.assert_awaited_once_with(row.storage_path)


@pytest.mark.anyio
async def test_foreign_vault_document_cannot_download(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-foreign-dl",
        user_id=VICTIM_USER_ID,
        filename="victim-lease.pdf",
    )
    provider = _patch_storage(monkeypatch, content=b"victim-document-bytes")

    response = await authenticated_client.get(f"/api/vault/{row.vault_id}/download")

    assert response.status_code == 404
    assert response.content != b"victim-document-bytes"
    provider.download_file.assert_not_called()


@pytest.mark.anyio
async def test_foreign_vault_document_cannot_use_preview_cache(authenticated_client, db_session):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-foreign-preview",
        user_id=VICTIM_USER_ID,
        filename="victim-preview.pdf",
    )
    attacker_cache_key = f"{OWNER_USER_ID}:{row.vault_id}"
    vault_router._preview_bytes_cache[attacker_cache_key] = (time.monotonic(), _blank_pdf_bytes())
    try:
        response = await authenticated_client.get(f"/api/vault/{row.vault_id}/preview.png")
    finally:
        vault_router._preview_bytes_cache.pop(attacker_cache_key, None)

    assert response.status_code == 404


@pytest.mark.anyio
async def test_foreign_vault_document_certificate_metadata_not_exposed(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-foreign-cert",
        user_id=VICTIM_USER_ID,
        filename="victim-private-name.pdf",
    )
    provider = _patch_storage(monkeypatch)

    response = await authenticated_client.get(f"/api/vault/{row.vault_id}/certificate")

    assert response.status_code == 404
    assert "victim-private-name.pdf" not in response.text
    provider.download_file.assert_not_called()


@pytest.mark.anyio
async def test_foreign_vault_document_cannot_delete_index_row(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-foreign-delete",
        user_id=VICTIM_USER_ID,
        filename="victim-delete.pdf",
    )
    provider = _patch_storage(monkeypatch)

    response = await authenticated_client.delete(f"/api/vault/{row.vault_id}")

    assert response.status_code == 404
    provider.delete_file.assert_not_called()
    result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
    assert result.scalar_one_or_none() is not None


@pytest.mark.anyio
async def test_professional_roles_cannot_delete_owned_vault_documents(client, db_session, monkeypatch):
    provider = _patch_storage(monkeypatch, delete_result=True)
    cases = [
        ("GVadvocate", "advocate", "doc-advocate-delete"),
        ("GLlegal123", "legal", "doc-legal-delete"),
    ]

    try:
        for user_id, role, vault_id in cases:
            client.cookies.clear()
            await _seed_connected_identity(db_session, user_id=user_id, role=role)
            row = await _insert_vault_row(
                db_session,
                vault_id=vault_id,
                user_id=user_id,
                filename=f"{role}-owned-delete.pdf",
                role=role,
            )

            response = await client.delete(
                f"/api/vault/{row.vault_id}",
                cookies={"semptify_uid": sign_user_id(user_id)},
            )

            assert response.status_code == 403
            assert response.json()["error"] == "vault_delete_tenant_only"
            assert row.filename not in response.text
            assert row.vault_id not in response.text
            provider.delete_file.assert_not_called()
            result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
            assert result.scalar_one_or_none() is not None
    finally:
        client.cookies.clear()
        for user_id, _role, _vault_id in cases:
            token_manager.remove_token(user_id)


@pytest.mark.anyio
async def test_delete_requires_red_provider_confirmation(
    authenticated_client, db_session, monkeypatch, red_provider_validation
):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-owner-delete-red",
        user_id=OWNER_USER_ID,
        filename="owner-delete-red.pdf",
    )
    provider = _patch_storage(monkeypatch, delete_result=True)
    red_provider_validation.return_value = False

    response = await authenticated_client.delete(f"/api/vault/{row.vault_id}")

    assert response.status_code == 401
    assert response.json()["level"] == "red"
    provider.delete_file.assert_not_called()
    result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
    assert result.scalar_one_or_none() is not None

    red_provider_validation.return_value = True

    response = await authenticated_client.delete(f"/api/vault/{row.vault_id}")

    assert response.status_code == 204
    provider.delete_file.assert_awaited_once_with(row.storage_path)
    result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
    assert result.scalar_one_or_none() is None


@pytest.mark.anyio
async def test_delete_fails_closed_when_red_validation_unavailable(
    authenticated_client, db_session, monkeypatch, red_provider_validation
):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-owner-delete-validation-error",
        user_id=OWNER_USER_ID,
        filename="owner-delete-validation-error.pdf",
    )
    provider = _patch_storage(monkeypatch, delete_result=True)

    def _broken_storage_factory(*args, **kwargs):
        raise RuntimeError("storage factory unavailable")

    monkeypatch.setattr(storage_services, "get_provider", _broken_storage_factory)

    response = await authenticated_client.delete(f"/api/vault/{row.vault_id}")

    assert response.status_code == 503
    assert response.json()["error"] == "storage_validation_unavailable"
    red_provider_validation.assert_not_called()
    provider.delete_file.assert_not_called()
    result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
    assert result.scalar_one_or_none() is not None


@pytest.mark.anyio
async def test_owner_delete_failure_preserves_index_row(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-owner-delete-fails",
        user_id=OWNER_USER_ID,
        filename="owner-delete-fails.pdf",
    )
    provider = _patch_storage(monkeypatch, delete_result=False)

    response = await authenticated_client.delete(f"/api/vault/{row.vault_id}")

    assert response.status_code == 502
    provider.delete_file.assert_awaited_once_with(row.storage_path)
    result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
    assert result.scalar_one_or_none() is not None


@pytest.mark.anyio
async def test_owner_delete_exception_preserves_index_row(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-owner-delete-error",
        user_id=OWNER_USER_ID,
        filename="owner-delete-error.pdf",
    )
    provider = _patch_storage(monkeypatch)
    provider.delete_file.side_effect = RuntimeError("provider unavailable")

    response = await authenticated_client.delete(f"/api/vault/{row.vault_id}")

    assert response.status_code == 500
    provider.delete_file.assert_awaited_once_with(row.storage_path)
    result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
    assert result.scalar_one_or_none() is not None


@pytest.mark.anyio
async def test_owner_delete_success_removes_index_row(authenticated_client, db_session, monkeypatch):
    row = await _insert_vault_row(
        db_session,
        vault_id="doc-owner-delete-ok",
        user_id=OWNER_USER_ID,
        filename="owner-delete-ok.pdf",
    )
    provider = _patch_storage(monkeypatch, delete_result=True)

    response = await authenticated_client.delete(f"/api/vault/{row.vault_id}")

    assert response.status_code == 204
    provider.delete_file.assert_awaited_once_with(row.storage_path)
    result = await db_session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == row.vault_id))
    assert result.scalar_one_or_none() is None
