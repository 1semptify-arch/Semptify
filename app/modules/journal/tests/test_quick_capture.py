"""Quick-capture persistence tests.

The quick-capture form is the journal input vessel. Saving it must persist the
tenant's narrative as a journal entry and project the queryable timeline event
in the same tenant-vault mutation — otherwise the home/count surfaces can say
nothing was recorded even though the user saw a success message.
"""

import ast
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.user_context import StorageProvider, UserContext, UserRole
from app.modules.journal import service
from app.sdk.vault import ensure_remote, mutate_remote
from app.services import timeline_store
from tests.test_unified_overlay_manager import FakeStorageProvider


def _make_user(user_id: str, token: str) -> UserContext:
    return UserContext(
        user_id=user_id,
        provider=StorageProvider.GOOGLE_DRIVE,
        storage_user_id=f"drv_{user_id}",
        access_token=token,
        role=UserRole.USER,
    )


async def _seed_vault_documents(user: UserContext, document_ids: list[str]) -> None:
    """Create minimal document-index rows for capture attachment tests."""
    storage = service._get_storage(user)
    await ensure_remote(storage)
    now = datetime(2026, 12, 14, 8, 0, tzinfo=UTC).isoformat()

    def work(conn):
        for document_id in document_ids:
            conn.execute(
                "INSERT INTO documents "
                "(id, name, uploaded_at, storage_ref, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    document_id,
                    f"{document_id}.pdf",
                    now,
                    f"documents/{document_id}.pdf",
                    now,
                    now,
                ),
            )

    await mutate_remote(storage, work)


@pytest.fixture
def capture_storages(monkeypatch):
    """Map access_token -> one in-memory tenant vault per user."""
    stores: dict[str, FakeStorageProvider] = {}

    def fake_get_provider(provider_value: str, access_token: str | None = None):
        _ = provider_value
        return stores.setdefault(access_token or "default", FakeStorageProvider())

    async def no_legacy_timeline_events(user):
        return 0

    async def no_overlay_timeline_events(user):
        return 0

    async def no_legacy_journal_entries(user):
        return 0

    async def no_overlay_journal_entries(user):
        return 0

    monkeypatch.setattr(service, "get_provider", fake_get_provider)
    monkeypatch.setattr(timeline_store, "get_provider", fake_get_provider)
    monkeypatch.setattr(timeline_store, "migrate_legacy_events", no_legacy_timeline_events)
    monkeypatch.setattr(timeline_store, "migrate_overlay_events", no_overlay_timeline_events)
    monkeypatch.setattr(service, "migrate_legacy_entries", no_legacy_journal_entries)
    monkeypatch.setattr(service, "migrate_overlay_entries", no_overlay_journal_entries)
    return stores


@pytest.mark.anyio
async def test_quick_capture_persists_journal_entry_and_timeline_projection(capture_storages):
    user = _make_user("GUcapture01", "tok-capture")
    occurred = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
    attachments = ["doc_capture_pdf01", "doc_capture_photo1"]
    await _seed_vault_documents(user, attachments)

    result = await service.create_capture_entry(
        user,
        capture_type="notice",
        title="Notice Event",
        content="A notice was taped to the door.",
        occurred_at=occurred,
        is_urgent=True,
        involved_party="property manager",
        location="front door",
        attached_document_ids=attachments,
    )

    assert result.journal_entry_id.startswith("jrn_")
    assert result.timeline_event_id.startswith("tevt_")

    entries, journal_total = await service.list_entries(user)
    assert journal_total == 1
    journal = entries[0].payload
    assert journal["id"] == result.journal_entry_id
    assert journal["entry_type"] == "notice"
    assert journal["title"] == "Notice Event"
    assert journal["content"] == "A notice was taped to the door."
    assert journal["occurred_at"] == occurred.isoformat()
    assert journal["is_urgent"] is True
    assert journal["involved_party"] == "property manager"
    assert journal["document_link"] == attachments[0]
    assert journal["source"] == "quick_capture"

    events = await timeline_store.list_events(user)
    assert len(events) == 1
    event = events[0]
    assert event.id == result.timeline_event_id
    assert event.event_type == "notice"
    assert event.title == "Notice Event"
    assert event.description == journal["content"]
    assert event.event_date == occurred
    assert event.urgency == "high"
    assert event.who_involved == "property manager"
    assert event.location == "front door"
    assert json.loads(event.attached_document_ids) == attachments
    assert json.loads(event.tags) == ["quick_capture", "notice"]


@pytest.mark.anyio
async def test_quick_capture_without_attachments_has_no_document_link(capture_storages):
    user = _make_user("GUcapture02", "tok-capture-no-docs")

    result = await service.create_capture_entry(
        user,
        capture_type="conversation",
        title="Conversation Event",
        content="We spoke about the repair.",
        occurred_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        is_urgent=False,
        involved_party=None,
        location=None,
        attached_document_ids=[],
    )

    entries, journal_total = await service.list_entries(user)
    assert journal_total == 1
    assert entries[0].payload["document_link"] is None

    events = await timeline_store.list_events(user)
    assert len(events) == 1
    assert events[0].id == result.timeline_event_id
    assert events[0].attached_document_ids is None


@pytest.mark.anyio
async def test_quick_capture_rejects_missing_attachment_without_partial_rows(capture_storages):
    user = _make_user("GUcapture03", "tok-capture-missing-doc")

    with pytest.raises(ValueError, match="not found in your vault"):
        await service.create_capture_entry(
            user,
            capture_type="notice",
            title="Notice Event",
            content="A notice was taped to the door.",
            occurred_at=datetime(2026, 12, 14, 9, 30, tzinfo=UTC),
            is_urgent=False,
            involved_party=None,
            location=None,
            attached_document_ids=["doc_missing001"],
        )

    entries, journal_total = await service.list_entries(user)
    assert journal_total == 0
    assert entries == []
    assert await timeline_store.list_events(user) == []


@pytest.mark.anyio
async def test_quick_capture_rejects_naive_occurred_at_before_storage():
    with pytest.raises(ValueError, match="timezone-aware"):
        await service.create_capture_entry(
            None,
            capture_type="notice",
            title="Notice Event",
            content="A notice was taped to the door.",
            occurred_at=datetime(2026, 12, 14, 9, 30),
            is_urgent=False,
            involved_party=None,
            location=None,
            attached_document_ids=[],
        )


@pytest.mark.anyio
async def test_quick_capture_rolls_back_journal_when_timeline_insert_fails(capture_storages, monkeypatch):
    """A failure after the journal insert must roll back the whole vault mutation."""
    user = _make_user("GUcaptureRollback", "tok-capture-rollback")
    real_build_event_insert = timeline_store.build_event_insert

    def conflicting_build_event_insert(*args, **kwargs):
        _event_id, values, now = real_build_event_insert(*args, **kwargs)
        return "tevt_capture_conflict", values, now

    monkeypatch.setattr(timeline_store, "build_event_insert", conflicting_build_event_insert)
    await timeline_store.create_event(
        user,
        event_type="notice",
        title="Existing timeline event",
        event_date=datetime(2026, 12, 14, 8, 30, tzinfo=UTC),
    )

    with pytest.raises(RuntimeError, match="Could not confirm quick capture save"):
        await service.create_capture_entry(
            user,
            capture_type="notice",
            title="Notice Event",
            content="A notice was taped to the door.",
            occurred_at=datetime(2026, 12, 14, 9, 30, tzinfo=UTC),
            is_urgent=False,
            involved_party=None,
            location=None,
            attached_document_ids=[],
        )

    entries, journal_total = await service.list_entries(user)
    assert journal_total == 0
    assert entries == []
    events = await timeline_store.list_events(user)
    assert len(events) == 1
    assert events[0].title == "Existing timeline event"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("alias", "canonical_type", "timeline_type"),
    [
        ("maintenance", "repair", "maintenance"),
        ("communication", "conversation", "communication"),
        ("issue", "other", "other"),
    ],
)
async def test_quick_capture_accepts_legacy_home_shortcut_type(
    capture_storages,
    alias,
    canonical_type,
    timeline_type,
):
    user = _make_user("GUcapture04", f"tok-capture-alias-{alias}")

    await service.create_capture_entry(
        user,
        capture_type=alias,
        title="Legacy Alias Event",
        content="The heater is not working.",
        occurred_at=datetime(2026, 12, 14, 11, 0, tzinfo=UTC),
        is_urgent=False,
        involved_party=None,
        location=None,
        attached_document_ids=[],
    )

    entries, journal_total = await service.list_entries(user)
    assert journal_total == 1
    assert entries[0].payload["entry_type"] == canonical_type
    events = await timeline_store.list_events(user)
    assert len(events) == 1
    assert events[0].event_type == timeline_type


def test_tenant_capture_route_uses_compound_capture_writer():
    """The HTTP route must use the atomic journal+timeline writer.

    This AST check avoids booting the whole app while still preventing a drift
    back to the old timeline-only write that left journal/count surfaces empty.
    """
    main_path = Path(__file__).resolve().parents[3] / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))
    route = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "tenant_capture_post"
    )
    called_names = {
        node.func.id
        for node in ast.walk(route)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "create_capture_entry" in called_names
    assert "create_event" not in called_names

    response_keys = {
        key.value
        for node in ast.walk(route)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)
        for key in node.value.keys
        if isinstance(key, ast.Constant)
    }
    assert "journal_entry_id" in response_keys
    assert "timeline_event_id" in response_keys
    assert "attached_document_count" in response_keys


def test_tenant_capture_success_door_uses_navigation_ssot():
    """The success state must route forward through registered navigation stages."""
    template_path = Path(__file__).resolve().parents[3] / "templates" / "pages" / "tenant_capture.html"
    source = template_path.read_text(encoding="utf-8")
    assert "navigation.get_stage('tenant_journal').path" in source
    assert "navigation.get_stage('document_center').path" in source
    assert 'href="/tenant/home"' not in source
    assert 'href="/tenant/start"' not in source
    assert 'input[name="attached_document_ids"][data-picked-upload]' in source
    assert "input.dataset.pickedUpload = 'true'" in source
    assert "pickedUploadIds.get(file)" in source
    assert "pickedUploadIds.set(file, docId)" in source
    assert "data.vault_id || data.id" not in source
    assert 'name="occurred_at"' in source
    assert "localDateTime.toISOString()" in source
