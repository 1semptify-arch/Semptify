"""Phase 0 freeze regression tests for mesh, positronic brain, telemetry, and event receipts."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from unittest.mock import patch

import pytest

from app.core.event_bus import EventBus, EventType
from app.core.runtime_profile import get_active_profile
from app.core.telemetry_hooks import TelemetryEmitter


@pytest.fixture(scope="function", autouse=True)
async def setup_test_database():
    """These are pure in-memory unit tests — shadow the conftest autouse
    create_all fixture so they do not pay (or hard-block on) per-test DB setup."""
    yield


def _isolated_bus() -> EventBus:
    bus = object.__new__(EventBus)
    bus._subscribers = {}
    bus._async_subscribers = {}
    bus._websocket_connections = {}
    bus._event_history = []
    bus._max_history = 1000
    bus._background_tasks = set()
    return bus


@pytest.mark.parametrize("profile_name", ["render_mvp", "render_balanced"])
def test_production_profiles_freeze_control_plane(profile_name):
    with patch.dict(os.environ, {"LOAD_PROFILE": profile_name}):
        profile = get_active_profile()

    assert profile.positronic_brain is False
    assert profile.mesh_network is False
    assert profile.telemetry_hooks is False
    assert profile.module_hub is True
    assert profile.embedding_model is True


@pytest.mark.asyncio
async def test_event_payload_is_scrubbed_and_history_is_receipt_only():
    bus = _isolated_bus()
    secret_name = "eviction_notice_jane_doe_CONFIDENTIAL.pdf"
    secret_content = "tenant-specific extracted document content"

    event = await bus.publish(
        EventType.DOCUMENT_ADDED,
        {
            "document_id": "doc_test1",
            "vault_id": "vault_test1",
            "user_id": "GUtest0001",
            "document_type": "eviction_notice",
            "status": "classified",
            "filename": secret_name,
            "storage_path": "/tenant/private/path.pdf",
            "summary": secret_content,
            "nested": {"content": secret_content},
            "count": 3,
        },
        source="test",
        user_id="GUtest0001",
    )

    live_serialized = json.dumps(event.to_dict(), default=str)
    assert secret_name not in live_serialized
    assert secret_content not in live_serialized
    assert "filename" not in event.data
    assert "storage_path" not in event.data
    assert event.data["nested"] == {}

    history = bus.get_history(user_id="GUtest0001")
    assert len(history) == 1
    assert history[0] is not event
    assert history[0].data == {
        "document_id": "doc_test1",
        "vault_id": "vault_test1",
        "user_id": "GUtest0001",
        "document_type": "eviction_notice",
        "status": "classified",
    }
    assert secret_name not in json.dumps(history[0].to_dict(), default=str)
    assert secret_content not in json.dumps(history[0].to_dict(), default=str)


@pytest.mark.asyncio
async def test_publish_tracks_fire_and_forget_tasks_until_completion():
    bus = _isolated_bus()
    started = asyncio.Event()
    release = asyncio.Event()

    async def subscriber(_event):
        started.set()
        await release.wait()

    bus.subscribe_async(EventType.DOCUMENT_ADDED, subscriber)
    await bus.publish(EventType.DOCUMENT_ADDED, {"document_id": "doc_task"}, user_id="GUtest0001")

    await asyncio.wait_for(started.wait(), timeout=1)
    assert len(bus._background_tasks) == 1

    release.set()
    for _ in range(20):
        if not bus._background_tasks:
            break
        await asyncio.sleep(0.01)
    assert bus._background_tasks == set()


@pytest.mark.asyncio
async def test_drain_background_tasks_waits_for_follow_on_events():
    bus = _isolated_bus()
    follow_on_ran = asyncio.Event()

    async def first_subscriber(_event):
        await bus.publish(EventType.UI_REFRESH_NEEDED, {"section": "documents"}, user_id="GUtest0001")

    async def follow_on_subscriber(_event):
        follow_on_ran.set()

    bus.subscribe_async(EventType.DOCUMENT_ADDED, first_subscriber)
    bus.subscribe_async(EventType.UI_REFRESH_NEEDED, follow_on_subscriber)
    await bus.publish(EventType.DOCUMENT_ADDED, {"document_id": "doc_drain"}, user_id="GUtest0001")

    cancelled = await bus.drain_background_tasks(timeout=1)

    assert cancelled == 0
    assert follow_on_ran.is_set()
    assert bus._background_tasks == set()


@pytest.mark.asyncio
async def test_drain_background_tasks_cancels_after_timeout():
    bus = _isolated_bus()
    never = asyncio.Event()

    async def subscriber(_event):
        await never.wait()

    bus.subscribe_async(EventType.DOCUMENT_ADDED, subscriber)
    await bus.publish(EventType.DOCUMENT_ADDED, {"document_id": "doc_timeout"}, user_id="GUtest0001")

    cancelled = await bus.drain_background_tasks(timeout=0.01)

    assert cancelled == 1
    assert bus._background_tasks == set()


@pytest.mark.asyncio
async def test_event_bus_has_no_broadcast_websocket_path():
    bus = _isolated_bus()

    class WS:
        def __init__(self):
            self.sent = []

        async def send_text(self, message):
            self.sent.append(message)

    broadcast_ws = WS()
    user_ws = WS()
    bus.register_websocket(broadcast_ws, "broadcast")
    bus.register_websocket(user_ws, "GUtest0001")

    await bus.publish(EventType.DOCUMENT_ADDED, {"document_id": "doc_ws"}, user_id="GUtest0001")

    assert broadcast_ws.sent == []
    assert len(user_ws.sent) == 1
    assert "broadcast" not in bus._websocket_connections


def test_production_telemetry_emitter_records_nothing_and_metadata_is_scrubbed_when_enabled():
    with patch.dict(os.environ, {"LOAD_PROFILE": "render_mvp"}):
        emitter = TelemetryEmitter()
        assert emitter.emit("vault_upload_complete", "vault", "GUtest0001", {"filename": "secret.pdf"}) is None
        assert emitter.get_buffer_stats()["buffered"] == 0

    with patch.dict(os.environ, {"LOAD_PROFILE": "full"}):
        emitter = TelemetryEmitter()
        event = emitter.emit("vault_upload_complete", "vault", "GUtest0001", {"filename": "secret.pdf", "action": "upload"})
        assert event is not None
        assert event.metadata == {"action": "upload"}


@pytest.mark.asyncio
async def test_positronic_brain_is_frozen_by_inactive_profile():
    from app.services.positronic_brain import BrainEvent
    from app.services.positronic_brain import EventType as BrainEventType
    from app.services.positronic_brain import ModuleType, get_brain

    brain = get_brain()
    old_history = list(brain.event_history)
    old_state = copy.deepcopy(brain.shared_state)
    old_workflows = copy.deepcopy(brain.active_workflows)

    try:
        with patch.dict(os.environ, {"LOAD_PROFILE": "render_mvp"}):
            brain.event_history.clear()
            await brain.emit(
                BrainEvent(
                    event_type=BrainEventType.DOCUMENT_UPLOADED,
                    source_module=ModuleType.DOCUMENTS,
                    data={"document_id": "doc_test1"},
                    user_id="GUtest0001",
                )
            )
            await brain.update_state("documents", [{"document_id": "doc_test1"}], ModuleType.DOCUMENTS)
            workflow_id = await brain.trigger_workflow("document_intake", {"document_id": "doc_test1"}, "GUtest0001")

            assert workflow_id is None
            assert brain.event_history == []
            assert brain.get_state("documents") == old_state["documents"]
            assert brain.active_workflows == old_workflows
    finally:
        brain.event_history[:] = old_history
        brain.shared_state.clear()
        brain.shared_state.update(old_state)
        brain.active_workflows.clear()
        brain.active_workflows.update(old_workflows)


@pytest.mark.asyncio
async def test_positronic_mesh_is_frozen_by_inactive_profile():
    from app.core.positronic_mesh import WorkflowType, positronic_mesh

    with patch.dict(os.environ, {"LOAD_PROFILE": "render_mvp"}):
        workflow_count = len(positronic_mesh.workflows)
        workflow = await positronic_mesh.start_workflow(
            WorkflowType.LEASE_ANALYSIS,
            "GUtest0001",
            "test",
            {"document_id": "doc_test1"},
        )
        invocation = await positronic_mesh.invoke_module("documents", "extract_data", "GUtest0001", {})

        assert workflow is None
        assert len(positronic_mesh.workflows) == workflow_count
        assert invocation["frozen"] is True


def test_telemetry_mesh_trigger_surface_is_removed():
    import app.core.positronic_mesh as positronic_mesh_module
    import app.core.telemetry_hooks as telemetry_hooks_module

    assert not hasattr(telemetry_hooks_module, "mesh_handler")
    assert not hasattr(positronic_mesh_module, "TELEMETRY_WORKFLOW_TRIGGERS")
    assert not hasattr(positronic_mesh_module, "mesh_trigger_workflow")
    assert not hasattr(positronic_mesh_module, "trigger_workflow_from_telemetry")
