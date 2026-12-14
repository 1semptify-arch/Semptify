"""Regression tests for DocumentDistributor EventBus contract handling."""

import json
import logging
from collections import Counter

import pytest

import app.services.document_distributor as distributor_module
from app.core.event_bus import EventBus, EventType
from app.services.document_distributor import DocumentDistributor


@pytest.fixture(scope="function", autouse=True)
async def setup_test_database():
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


@pytest.fixture
def isolated_distributor(monkeypatch):
    bus = _isolated_bus()
    monkeypatch.setattr(distributor_module, "event_bus", bus)
    monkeypatch.setattr(DocumentDistributor, "_instance", None)
    return DocumentDistributor(), bus


def _event_counts(bus: EventBus, user_id: str) -> Counter:
    return Counter(event.type for event in bus.get_history(user_id=user_id))


def test_direct_distribution_does_not_error_or_reenter(isolated_distributor, caplog):
    distributor, bus = isolated_distributor
    user_id = "GUtest0001"
    secret_filename = "tenant-private-eviction-notice.pdf"
    secret_summary = "tenant-private extraction summary"

    with caplog.at_level(logging.ERROR):
        distributor.distribute_document(
            document_id="doc-dist-1",
            user_id=user_id,
            registry_id="SEM-2026-000001-TEST",
            filename=secret_filename,
            mime_type="application/pdf",
            file_size=123,
            storage_path="tenant/private/path.pdf",
            doc_type="eviction_notice",
            summary=secret_summary,
        )

    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert errors == []

    counts = _event_counts(bus, user_id)
    assert counts[EventType.DOCUMENT_READY_FOR_BRIEFCASE] == 1
    assert counts[EventType.DOCUMENT_READY_FOR_FORMS] == 1
    assert counts[EventType.DOCUMENT_READY_FOR_COURT_PACKET] == 1
    assert counts[EventType.DOCUMENT_FULLY_PROCESSED] == 1

    serialized_history = json.dumps([event.to_dict() for event in bus.get_history(user_id=user_id)], default=str)
    assert secret_filename not in serialized_history
    assert secret_summary not in serialized_history


@pytest.mark.parametrize("payload_key", ["document_id", "doc_id"])
def test_external_fully_processed_event_redistributes_without_duplicate_completion(
    isolated_distributor, caplog, payload_key
):
    distributor, bus = isolated_distributor
    user_id = "GUtest0001"

    with caplog.at_level(logging.ERROR):
        distributor.distribute_document(
            document_id="doc-dist-1",
            user_id=user_id,
            doc_type="court_filing",
        )
        bus.clear_history()
        caplog.clear()

        bus.publish_sync(
            EventType.DOCUMENT_FULLY_PROCESSED,
            {payload_key: "doc-dist-1", "user_id": user_id},
            source="auto_mode",
            user_id=user_id,
        )

    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert errors == []

    counts = _event_counts(bus, user_id)
    assert counts[EventType.DOCUMENT_READY_FOR_BRIEFCASE] == 1
    assert counts[EventType.DOCUMENT_READY_FOR_FORMS] == 1
    assert counts[EventType.DOCUMENT_READY_FOR_COURT_PACKET] == 1
    assert counts[EventType.DOCUMENT_FULLY_PROCESSED] == 1
