"""Regression tests for DocumentDistributor EventBus and zero-possession contracts."""

import inspect
import json
import logging
import os
from collections import Counter
from types import SimpleNamespace

import pytest

os.environ.setdefault("SECRET_KEY", "document-distributor-test-secret")

import app.services.document_distributor as distributor_module
from app.core.event_bus import EventBus, EventType
from app.core.overlay_types import OverlayType
from app.core.utc import utc_now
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


def test_direct_distribution_is_receipt_only_and_retains_no_content(isolated_distributor, caplog):
    distributor, bus = isolated_distributor
    user_id = "GUtest0001"
    seen_live_events = []
    bus.subscribe(EventType.DOCUMENT_READY_FOR_FORMS, seen_live_events.append)

    forbidden_content_parameters = {
        "filename",
        "summary",
        "full_text",
        "key_dates",
        "key_parties",
        "key_amounts",
        "case_numbers",
        "law_references",
        "action_items",
        "timeline_events",
    }
    assert forbidden_content_parameters.isdisjoint(inspect.signature(distributor.distribute_document).parameters)

    with caplog.at_level(logging.ERROR):
        distributor.distribute_document(
            document_id="doc-dist-1",
            user_id=user_id,
            registry_id="SEM-2026-000001-TEST",
            doc_type="eviction_notice",
        )

    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert errors == []

    counts = _event_counts(bus, user_id)
    assert counts[EventType.DOCUMENT_READY_FOR_BRIEFCASE] == 1
    assert counts[EventType.DOCUMENT_READY_FOR_FORMS] == 1
    assert counts[EventType.DOCUMENT_READY_FOR_COURT_PACKET] == 1
    assert counts[EventType.DOCUMENT_FULLY_PROCESSED] == 1

    assert len(seen_live_events) == 1
    live_payload = seen_live_events[0].data
    assert set(live_payload) == {"document_id", "registry_id", "user_id", "doc_type", "category", "status"}

    serialized_history = json.dumps([event.to_dict() for event in bus.get_history(user_id=user_id)], default=str)
    assert "summary" not in serialized_history
    assert "full_text" not in serialized_history
    assert "action_items" not in serialized_history
    assert "timeline_events" not in serialized_history

    assert not hasattr(distributor, "_distributed_docs")
    assert not hasattr(distributor, "_user_docs")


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


EVICTION_NOTICE_TEXT = """NOTICE TO PAY RENT OR QUIT

TO: John Tenant
FROM: ABC Property Management
DATE: January 5, 2025
RE: FOURTEEN (14) DAY NOTICE TO PAY RENT OR QUIT

AMOUNT OWED:
    December 2024 Rent: $1,200.00
    Late Fee: $50.00
    TOTAL DUE: $2,450.00

DEMAND IS HEREBY MADE that you pay the full amount owed within
FOURTEEN (14) DAYS from the date of this notice, or quit and
surrender possession of the premises.

If you fail to pay or vacate within 14 days, legal action will be initiated.
This notice is given pursuant to Minnesota Statute 504B.135.
"""


def _vault_doc(user_id: str):
    return SimpleNamespace(
        vault_id="doc-vault-1",
        user_id=user_id,
        filename="tenant-private-eviction-notice.pdf",
        safe_filename="safe-doc-vault-1.pdf",
        sha256_hash="abc123",
        file_size=1234,
        mime_type="application/pdf",
        document_type="eviction_notice",
        storage_path="Vault/Documents/safe-doc-vault-1.pdf",
        storage_provider="local",
        registry_id="SEM-2026-000001-TEST",
        integrity_status="verified",
        processed=True,
        verification_state="verified",
        uploaded_at=utc_now().isoformat(),
    )


@pytest.mark.anyio
async def test_overlay_reads_rehydrate_transiently_without_process_memory_retention(isolated_distributor, monkeypatch):
    distributor, _bus = isolated_distributor
    user_id = "GUtest0001"
    secret_summary = "tenant-private extraction summary"
    vault_doc = _vault_doc(user_id)
    extraction_payload = {
        "extraction_status": "complete",
        "document_type": "eviction_notice",
        "document_type_confidence": 0.91,
        "summary": secret_summary,
        "dates": [{"date": "2025-01-05", "label": "Notice Date"}],
        "amounts": [{"amount": 2450.0, "label": "Total Due"}],
        "parties": [{"name": "ABC Property Management", "role": "landlord"}],
        "text": EVICTION_NOTICE_TEXT,
        "extracted_at": utc_now().isoformat(),
        "extraction_method": "test_overlay",
    }
    overlay = SimpleNamespace(overlay_type=OverlayType.DOCUMENT_EXTRACTION, payload=extraction_payload)

    class FakeVaultService:
        async def get_user_documents(self, requested_user_id):
            assert requested_user_id == user_id
            return [vault_doc]

    async def fake_fetch_vault_overlays(doc, requested_user_id):
        assert doc is vault_doc
        assert requested_user_id == user_id
        return [overlay]

    import app.modules.document_center.public as document_center_public
    import app.services.vault_upload_service as vault_upload_service

    batch_read_attempts = []

    async def batch_read_unavailable(_docs, _user_id):
        batch_read_attempts.append((len(_docs), _user_id))
        return None

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(document_center_public, "fetch_vault_overlays", fake_fetch_vault_overlays)
    monkeypatch.setattr(distributor, "_fetch_extraction_payload_map", batch_read_unavailable)

    docs = await distributor.get_user_documents(user_id)

    assert len(docs) == 1
    doc = docs[0]
    assert doc.document_id == vault_doc.vault_id
    assert doc.summary == secret_summary
    assert doc.urgency_level == "high"
    assert doc.timeline_events
    assert doc.key_dates[0]["type"] == "Notice Date"
    assert doc.key_parties[0]["type"] == "landlord"
    assert doc.key_amounts[0]["type"] == "Total Due"
    assert doc.key_amounts[0]["value"] == 2450.0
    assert not hasattr(doc, "full_text")

    # A second read sees overlay changes immediately: there is no distributor cache.
    extraction_payload["summary"] = "updated tenant-owned summary"
    fresh_docs = await distributor.get_user_documents(user_id)
    assert fresh_docs[0].summary == "updated tenant-owned summary"

    assert not hasattr(distributor, "_distributed_docs")
    assert not hasattr(distributor, "_user_docs")
    service_state = json.dumps(vars(distributor), default=str)
    assert secret_summary not in service_state
    assert "updated tenant-owned summary" not in service_state
    assert "NOTICE TO PAY RENT OR QUIT" not in service_state
