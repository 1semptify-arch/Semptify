"""Integration smoke test for Document Center gap fills.

Verifies:
- Review state persistence (GET/POST /api/dc/document/{id}/review-state)
- Manual verification status drives /api/dc/list
- Real share creation and listing

Zero-possession rewrite (2026-12-12): the server-side vault_index table is
gone, so documents are seeded the way they really arrive — uploaded through
VaultUploadService into the god-mode local-disk vault. Every provider call
resolves to SEMPTIFY_LOCAL_STORAGE_ROOT via DEV_TOKEN, so writes and reads
share one tree.
"""

import logging

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.cookie_auth import sign_user_id

TEST_UID = "GUtest1234"

LEASE_TEXT = (
    "LEASE AGREEMENT\n\n"
    "This lease is entered into on January 15, 2026 between landlord "
    "John Smith and tenant Jane Doe for the property at 123 Main Street.\n"
    "Monthly rent: $950.00 due on the first of each month.\n"
)


@pytest.fixture
async def godmode_client(tmp_path, monkeypatch):
    """Authenticated client whose vault lives in the god-mode local-disk root."""
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as _encrypt_string
    from app.core.oauth_token_manager import OAuthToken, token_manager
    from app.core.utc import utc_now
    from app.main import app
    from app.models.models import Session as SessionModel, StorageConfig, User
    from app.services.storage.local_disk import DEV_TOKEN

    engine = get_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(
            User(
                id=TEST_UID,
                primary_provider="google_drive",
                storage_user_id=TEST_UID,
                default_role="user",
            )
        )
        session.add(
            SessionModel(
                user_id=TEST_UID,
                provider="google_drive",
                access_token_encrypted=_encrypt_string(DEV_TOKEN, TEST_UID),
                refresh_token_encrypted=_encrypt_string("mock_refresh", TEST_UID),
                authenticated_at=utc_now(),
                last_activity=utc_now(),
            )
        )
        session.add(
            StorageConfig(
                user_id=TEST_UID,
                primary_provider="google_drive",
                connected_providers="google_drive",
            )
        )
        await session.commit()

    token_manager.store_token(
        TEST_UID,
        OAuthToken(
            access_token=DEV_TOKEN,
            refresh_token="mock_refresh",
            expires_at=None,
            provider="google_drive",
        ),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={"semptify_uid": sign_user_id(TEST_UID)},
    ) as ac:
        yield ac
        token_manager.tokens.pop(TEST_UID, None)


async def _upload_lease(monkeypatch) -> str:
    """Upload the lease through the real service; return the vault_id."""
    import app.services.vault_upload_service as vus
    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.vault_upload_service import VaultUploadService

    service = VaultUploadService()
    monkeypatch.setattr(vus, "_vault_service", service)
    doc = await service.upload(
        user_id=TEST_UID,
        filename="lease.txt",
        content=LEASE_TEXT.encode(),
        mime_type="text/plain",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
        source_module="test",
    )
    return doc.vault_id


@pytest.mark.anyio
async def test_dc_review_state_and_share(godmode_client, monkeypatch):
    """Persist field confirm/correct state, manual status, and read it back."""
    client = godmode_client
    vault_id = await _upload_lease(monkeypatch)

    # List shows the stored file in the pending lane — its required fields
    # have not been answered, so it is not a filed document yet (F1.4).
    r = await client.get("/api/dc/list")
    assert r.status_code == 200
    data = r.json()
    assert any(
        d["id"] == vault_id and d["verification_state"] == "unverified"
        for d in data["pending_documents"]
    )
    assert not any(d["id"] == vault_id for d in data["documents"])
    assert "processed_document_count" in data

    # Review state starts empty
    r = await client.get(f"/api/dc/document/{vault_id}/review-state")
    assert r.status_code == 200
    assert r.json()["effective_status"] == "unverified"

    # Save review state
    r = await client.post(
        f"/api/dc/document/{vault_id}/review-state",
        json={
            "manual_status": "verified",
            "field_confirm_state": {"landlord_name": "confirmed"},
        },
    )
    assert r.status_code == 200
    assert r.json()["effective_status"] == "verified"

    # List reflects verified status — the explicit manual status files the
    # document (the tenant deliberately marked it, so it leaves pending).
    r = await client.get("/api/dc/list")
    assert r.status_code == 200
    assert any(
        d["id"] == vault_id and d["verification_state"] == "verified"
        for d in r.json()["documents"]
    )

    # Re-fetch review state
    r = await client.get(f"/api/dc/document/{vault_id}/review-state")
    assert r.status_code == 200
    assert r.json()["manual_status"] == "verified"
    assert r.json()["field_confirm_state"]["landlord_name"] == "confirmed"


@pytest.mark.anyio
async def test_dc_set_document_type_success_survives_eager_log_formatting(godmode_client, monkeypatch):
    """A success-path log record must remain printf-valid for real log consumers."""
    import importlib

    from app.core.log_redaction import install_log_redaction

    dc_router = importlib.import_module("app.modules.document_center.router")
    install_log_redaction()

    class EagerFormattingHandler(logging.Handler):
        """Minimal stand-in for log pipelines that format before catching errors."""

        def emit(self, record):
            self.format(record)

    handler = EagerFormattingHandler()
    dc_logger = dc_router.logger
    old_level = dc_logger.level
    dc_logger.addHandler(handler)
    dc_logger.setLevel(logging.INFO)
    try:
        client = godmode_client
        vault_id = await _upload_lease(monkeypatch)

        response = await client.post(
            f"/api/dc/document/{vault_id}/type",
            json={"document_type": "lease"},
        )
    finally:
        dc_logger.removeHandler(handler)
        dc_logger.setLevel(old_level)

    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert response.json()["document_type"] == "lease"


@pytest.mark.anyio
async def test_dc_share_create_and_list(godmode_client, monkeypatch):
    """Create and list a real share — DOCUMENT_SHARE overlays in the god-mode vault."""
    client = godmode_client
    vault_id = await _upload_lease(monkeypatch)

    # Create a real share
    r = await client.post(
        f"/api/dc/document/{vault_id}/share",
        json={"recipient": "advocate@example.com", "scope": "view"},
    )
    assert r.status_code == 200, r.text
    token = r.json()["share_token"]
    assert token

    # List shares
    r = await client.get(f"/api/dc/document/{vault_id}/shares")
    assert r.status_code == 200
    assert any(s["share_token"] == token for s in r.json()["shares"])
