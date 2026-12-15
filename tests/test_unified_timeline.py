"""Tests for eviction_timeline integration into the unified timeline.

Eviction timeline events are vault-backed overlays; these tests patch the
store reader with in-memory views and exercise the timeline mapping,
filtering, and rendering end-to-end.
"""

from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.utc import utc_now
from app.services import eviction_timeline_store

_TEST_EVENTS: list[SimpleNamespace] = []


def _make_event(user_id: str, **overrides) -> SimpleNamespace:
    """Build an eviction-timeline view with the store's attribute surface."""
    now = utc_now()
    base = {
        "id": str(uuid4()),
        "user_id": user_id,
        "subject_id": None,
        "event_type": "notice",
        "event_date": now,
        "source": "manual",
        "source_document_id": None,
        "content_overlay_id": None,
        "jurisdiction": "MN",
        "created_at": now,
        "updated_at": now,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _patch_eviction_store(monkeypatch):
    """Serve _TEST_EVENTS through the vault-store reader the timeline uses."""
    _TEST_EVENTS.clear()

    async def _list(user_id: str):
        return [e for e in _TEST_EVENTS if e.user_id == user_id]

    monkeypatch.setattr(eviction_timeline_store, "list_events_for_user_id", _list)
    yield
    _TEST_EVENTS.clear()


@pytest.mark.anyio
async def test_legacy_vault_item_filter_returns_empty_noop(authenticated_client):
    """The retired SQL vault-item type remains accepted but reads nothing."""
    response = await authenticated_client.post(
        "/api/timeline/unified",
        json={"item_types": ["vault_item"]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["items"] == []
    assert data["total"] == 0


@pytest.mark.anyio
async def test_eviction_timeline_in_unified_timeline(authenticated_client):
    """An eviction timeline event appears in the unified timeline with correct mapping."""
    user_id = "GUowner123"  # matches authenticated_client fixture
    _TEST_EVENTS.append(
        _make_event(
            user_id,
            event_type="court_filing",
            event_date=utc_now() - timedelta(days=10),
            source="court",
            source_document_id="doc-123",
            content_overlay_id="overlay-456",
        )
    )

    response = await authenticated_client.post(
        "/api/timeline/unified",
        json={"item_types": ["timeline_event"]},
    )
    assert response.status_code == 200
    data = response.json()
    items = [i for i in data["items"] if i["item_subtype"] == "court_filing"]
    assert len(items) == 1

    item = items[0]
    assert item["item_type"] == "timeline_event"
    assert item["title"] == "Court Filing"
    assert item["item_subtype"] == "court_filing"
    assert item["source"] == "upload"
    assert item["is_evidence"] is True
    assert item["is_deadline"] is False
    assert item["urgency"] == "normal"
    assert item["document_id"] == "doc-123"
    assert item["overlay_id"] == "overlay-456"
    assert item["metadata"]["jurisdiction"] == "MN"
    assert item["metadata"]["content_overlay_id"] == "overlay-456"


@pytest.mark.anyio
async def test_eviction_timeline_deadline_and_manual_source(authenticated_client):
    """Deadline keyword and manual source are mapped correctly."""
    user_id = "GUowner123"
    _TEST_EVENTS.append(
        _make_event(
            user_id,
            event_type="response_deadline",
            event_date=utc_now() - timedelta(days=5),
            source="manual",
            subject_id="sub-789",
        )
    )

    response = await authenticated_client.post(
        "/api/timeline/unified",
        json={"item_types": ["timeline_event"]},
    )
    assert response.status_code == 200
    data = response.json()
    items = [i for i in data["items"] if i["item_subtype"] == "response_deadline"]
    assert len(items) == 1

    item = items[0]
    assert item["title"] == "Response Deadline"
    assert item["source"] == "manual"
    assert item["is_evidence"] is False
    assert item["is_deadline"] is True
    assert item["urgency"] == "high"
    assert item["metadata"]["subject_id"] == "sub-789"


@pytest.mark.anyio
async def test_eviction_timeline_evidence_filter(authenticated_client):
    """Evidence-only filter excludes non-eviction-keyword eviction events."""
    user_id = "GUowner123"
    _TEST_EVENTS.append(
        _make_event(
            user_id,
            event_type="judgment",
            event_date=utc_now() - timedelta(days=2),
            source="document",
        )
    )
    _TEST_EVENTS.append(
        _make_event(
            user_id,
            event_type="payment_plan",
            event_date=utc_now() - timedelta(days=1),
            source="manual",
        )
    )

    response = await authenticated_client.post(
        "/api/timeline/unified",
        json={"item_types": ["timeline_event"], "evidence_only": True},
    )
    assert response.status_code == 200
    data = response.json()
    subtypes = {i["item_subtype"] for i in data["items"]}
    assert "judgment" in subtypes
    assert "payment_plan" not in subtypes


@pytest.mark.anyio
async def test_unified_timeline_date_only_bounds_are_inclusive_and_timezone_safe(authenticated_client):
    """HTML date inputs produce YYYY-MM-DD bounds; they must include that whole UTC day."""
    user_id = "GUowner123"
    day = utc_now().date()
    event_date = datetime.combine(day, time(hour=12), tzinfo=UTC)
    event = _make_event(
        user_id,
        event_type="notice",
        event_date=event_date,
        source="manual",
    )
    _TEST_EVENTS.append(event)

    response = await authenticated_client.post(
        "/api/timeline/unified",
        json={
            "item_types": ["timeline_event"],
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["date_range"]["start"] == datetime.combine(day, time.min, tzinfo=UTC).isoformat()
    assert data["date_range"]["end"] == datetime.combine(day, time.max, tzinfo=UTC).isoformat()
    assert event.id in {item["id"] for item in data["items"]}


@pytest.mark.anyio
async def test_tenant_timeline_renders_eviction_event(authenticated_client):
    """/tenant/timeline (UI Composer) renders an eviction-sourced event."""
    user_id = "GUowner123"
    _TEST_EVENTS.append(
        _make_event(
            user_id,
            event_type="court_filing",
            event_date=utc_now() - timedelta(days=10),
            source="court",
            source_document_id="doc-123",
        )
    )

    response = await authenticated_client.get("/tenant/timeline")
    assert response.status_code == 200
    text = response.text
    assert "Court Filing" in text
    assert "▸ Record" in text  # evidence items render the exact pre-court record label (b74ed582 copy)


@pytest.mark.anyio
async def test_legacy_timeline_page_loads_with_eviction_event(authenticated_client):
    """/timeline (legacy list page) loads and contains the unified timeline script."""
    user_id = "GUowner123"
    _TEST_EVENTS.append(
        _make_event(
            user_id,
            event_type="response_deadline",
            event_date=utc_now() - timedelta(days=5),
            source="manual",
        )
    )

    response = await authenticated_client.get("/timeline")
    assert response.status_code == 200
    text = response.text
    assert "Timeline" in text
    assert "typeIcon" in text
    assert "is_deadline" in text or "is_evidence" in text


@pytest.fixture
async def godmode_timeline_client(tmp_path, monkeypatch):
    """GUowner123 client whose vault lives in the god-mode local-disk root —
    zero-possession seeding goes through the real VaultUploadService."""
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))

    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.cookie_auth import sign_user_id
    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as _encrypt_string
    from app.core.oauth_token_manager import OAuthToken, token_manager
    from app.main import app
    from app.models.models import Session as SessionModel, StorageConfig, User
    from app.services.storage.local_disk import DEV_TOKEN

    user_id = "GUowner123"
    engine = get_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(
            User(
                id=user_id,
                primary_provider="google_drive",
                storage_user_id=user_id,
                default_role="user",
            )
        )
        session.add(
            SessionModel(
                user_id=user_id,
                provider="google_drive",
                access_token_encrypted=_encrypt_string(DEV_TOKEN, user_id),
                refresh_token_encrypted=_encrypt_string("mock_refresh", user_id),
                authenticated_at=utc_now(),
                last_activity=utc_now(),
            )
        )
        session.add(
            StorageConfig(
                user_id=user_id,
                primary_provider="google_drive",
                connected_providers="google_drive",
            )
        )
        from app.core.capabilities import seed_capability_defaults

        await seed_capability_defaults(user_id, "user", session)
        await session.commit()

    token_manager.store_token(
        user_id,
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
        cookies={"semptify_uid": sign_user_id(user_id)},
    ) as ac:
        yield ac
        token_manager.tokens.pop(user_id, None)


@pytest.mark.anyio
async def test_vault_document_appears_in_unified_timeline(godmode_timeline_client, monkeypatch):
    """A vault document appears in the unified timeline using event_date.

    Zero-possession: the document is seeded by uploading through the real
    VaultUploadService into the god-mode vault; there is no server-side
    manifest table to insert into anymore.
    """
    user_id = "GUowner123"

    import app.services.vault_upload_service as vus
    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.vault_upload_service import VaultUploadService

    service = VaultUploadService()
    monkeypatch.setattr(vus, "_vault_service", service)

    event_date = utc_now() - timedelta(days=10)
    doc = await service.upload(
        user_id=user_id,
        filename="notice_to_quit.pdf",
        content=b"%PDF-1.4 test notice bytes",
        mime_type="application/pdf",
        document_type="eviction_notice",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
        source_module="test",
    )
    # event_date/received_date are tenant-editable manifest fields — set them
    # through the canonical update path.
    await service.update_document(
        user_id,
        doc.vault_id,
        event_date=event_date.isoformat(),
        received_date=event_date.isoformat(),
        access_token=DEV_TOKEN,
        storage_provider="google_drive",
    )

    response = await godmode_timeline_client.post(
        "/api/timeline/unified",
        json={"item_types": ["document"]},
    )
    assert response.status_code == 200
    data = response.json()
    assert any(i["title"] == "notice_to_quit.pdf" for i in data["items"])

    item = next(i for i in data["items"] if i["title"] == "notice_to_quit.pdf")
    assert item["event_date"] == event_date.isoformat()
    assert item["record_date"] == event_date.isoformat()
    assert item["source"] == "vault"
    assert item["is_evidence"] is True
