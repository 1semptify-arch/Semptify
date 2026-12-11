"""Lane-one first-read HTTP tests (2026-12-10).

End-to-end through the real FastAPI routes with the dev god-mode local-disk
storage backend: upload -> first-read -> poll -> ready -> confirm. Asserts:

- the overlay roundtrip writes through the local provider;
- a second first-read call starts nothing new (idempotent);
- no DocumentPipelineIndex row is created anywhere in the flow;
- the read payload stays inside the descriptive allow-list;
- the confirm step persists review state through the existing endpoint.
"""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

LEASE_TEXT = (
    "LEASE AGREEMENT\n\n"
    "This lease is entered into on January 15, 2026 between landlord "
    "John Smith and tenant Jane Doe for the property at 123 Main Street.\n"
    "Monthly rent: $950.00 due on the first of each month.\n"
    "Security deposit: $950.00.\n"
)


@pytest.fixture
async def godmode_client(tmp_path, monkeypatch):
    """Authenticated client whose storage backend is the dev local-disk provider."""
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.cookie_auth import sign_user_id
    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as _encrypt_string
    from app.core.oauth_token_manager import OAuthToken, token_manager
    from app.core.utc import utc_now
    from app.main import app
    from app.models.models import Session as SessionModel, StorageConfig, User
    from app.services.storage.local_disk import DEV_TOKEN

    test_uid = "GUlaneone1"
    engine = get_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(
            User(
                id=test_uid,
                primary_provider="google_drive",
                storage_user_id=test_uid,
                default_role="user",
            )
        )
        session.add(
            SessionModel(
                user_id=test_uid,
                provider="google_drive",
                access_token_encrypted=_encrypt_string(DEV_TOKEN, test_uid),
                refresh_token_encrypted=_encrypt_string("mock_refresh", test_uid),
                authenticated_at=utc_now(),
                last_activity=utc_now(),
            )
        )
        session.add(
            StorageConfig(
                user_id=test_uid,
                primary_provider="google_drive",
                connected_providers="google_drive",
            )
        )
        await session.commit()

    token_manager.store_token(
        test_uid,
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
        cookies={"semptify_uid": sign_user_id(test_uid)},
    ) as ac:
        ac.test_uid = test_uid  # type: ignore[attr-defined]
        yield ac


@pytest.mark.anyio
async def test_first_read_end_to_end(godmode_client, tmp_path, monkeypatch):
    client = godmode_client
    user_id = client.test_uid

    # Upload a document the way onboarding does — through VaultUploadService.
    # storage_provider="local" routes bytes to the isolated vault dir; overlay
    # operations go through the god-mode LocalDiskProvider (separate root).
    import app.services.vault_upload_service as vus
    from app.services.vault_upload_service import VaultDocumentIndex, VaultUploadService

    service = VaultUploadService()
    service.index = VaultDocumentIndex(data_dir=str(tmp_path / "vault_index"))
    service._local_dir = tmp_path / "vault_storage"
    service._local_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(vus, "_vault_service", service)

    from app.services.storage.local_disk import DEV_TOKEN

    doc = await service.upload(
        user_id=user_id,
        filename="lease.txt",
        content=LEASE_TEXT.encode(),
        mime_type="text/plain",
        storage_provider="local",
        access_token=DEV_TOKEN,
        source_module="test",
    )

    # 1. Trigger the read — first call starts extraction (pending or ready).
    r1 = await client.post(f"/api/dc/document/{doc.vault_id}/first-read")
    assert r1.status_code == 200, r1.text
    assert r1.json()["status"] in ("pending", "ready")

    # 2. Poll until ready (extraction of a small text file is fast).
    read_data = None
    for _ in range(30):
        rr = await client.get(f"/api/dc/document/{doc.vault_id}/read")
        assert rr.status_code == 200, rr.text
        body = rr.json()
        if body["status"] == "ready":
            read_data = body
            break
        await asyncio.sleep(0.2)
    assert read_data is not None, "read never became ready"

    # 3. The read is descriptive and inside the allow-list.
    from app.modules.document_center.public import DESCRIPTIVE_ALLOWLIST

    read = read_data["read"]
    assert set(read.keys()) <= set(DESCRIPTIVE_ALLOWLIST)
    assert "CRITICAL" not in (read.get("summary") or "")
    assert any(a["amount"] == 950.0 for a in read["amounts"])
    assert read_data["confirmed"] is False

    # 4. Idempotency — a second call must not start new work.
    from app.modules.document_center.public import _IN_FLIGHT

    r2 = await client.post(f"/api/dc/document/{doc.vault_id}/first-read")
    assert r2.status_code == 200
    assert r2.json()["status"] == "ready"
    task = _IN_FLIGHT.get(doc.vault_id)
    assert task is None or task.done()

    # 5. No pipeline rows anywhere in this flow.
    from sqlalchemy import select

    from app.core.database import get_db_session
    from app.models.models import DocumentPipelineIndex

    async with get_db_session() as db:
        rows = (await db.execute(select(DocumentPipelineIndex))).scalars().all()
    assert len(rows) == 0

    # 6. Confirm through the existing review-state endpoint — the MD1 gate flips.
    rc = await client.post(
        f"/api/dc/document/{doc.vault_id}/review-state",
        json={"manual_status": "verified"},
    )
    assert rc.status_code == 200, rc.text

    rr2 = await client.get(f"/api/dc/document/{doc.vault_id}/read")
    assert rr2.json()["confirmed"] is True


@pytest.mark.anyio
async def test_first_read_auth_and_ownership(godmode_client):
    client = godmode_client

    # Unauthenticated — no cookie jar on a bare client.
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as bare:
        r = await bare.post("/api/dc/document/doc_whatever/first-read")
        assert r.status_code == 401
        r = await bare.get("/api/dc/document/doc_whatever/read")
        assert r.status_code == 401

    # Unknown document for the authenticated user.
    r = await client.post("/api/dc/document/doc_nonexistent/first-read")
    assert r.status_code == 404


@pytest.mark.anyio
async def test_first_read_attempt_cap_statuses(godmode_client, tmp_path, monkeypatch):
    """GET /read and POST /first-read both expose the terminal failed status at the cap."""
    client = godmode_client
    user_id = client.test_uid

    import app.services.vault_upload_service as vus
    from app.services.vault_upload_service import VaultDocumentIndex, VaultUploadService

    service = VaultUploadService()
    service.index = VaultDocumentIndex(data_dir=str(tmp_path / "vault_index"))
    service._local_dir = tmp_path / "vault_storage"
    service._local_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(vus, "_vault_service", service)

    from app.services.storage.local_disk import DEV_TOKEN

    doc = await service.upload(
        user_id=user_id,
        filename="scan.png",
        content=b"not-a-real-image",
        mime_type="image/png",
        storage_provider="local",
        access_token=DEV_TOKEN,
        source_module="test",
    )

    import app.modules.document_center.public as public

    public._EXTRACTION_ATTEMPTS[doc.vault_id] = public.MAX_EXTRACTION_ATTEMPTS
    try:
        rr = await client.get(f"/api/dc/document/{doc.vault_id}/read")
        assert rr.status_code == 200, rr.text
        assert rr.json()["status"] == "failed"
        assert rr.json()["attempts"] == public.MAX_EXTRACTION_ATTEMPTS

        rp = await client.post(f"/api/dc/document/{doc.vault_id}/first-read")
        assert rp.status_code == 200, rp.text
        assert rp.json()["status"] == "failed"
        assert doc.vault_id not in public._IN_FLIGHT
    finally:
        public._EXTRACTION_ATTEMPTS.pop(doc.vault_id, None)
        public._IN_FLIGHT.pop(doc.vault_id, None)


@pytest.mark.anyio
async def test_read_page_route_exists(godmode_client):
    """/dc/read/{vault_id} is registered on the pages router."""
    from app.modules.document_center.router import pages_router

    paths = [r.path for r in pages_router.routes]
    assert "/dc/read/{vault_id}" in paths
