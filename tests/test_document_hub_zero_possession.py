"""Regression tests for DocumentHub transient zero-possession reads."""

import os

import pytest

os.environ.setdefault("SECRET_KEY", "document-hub-test-secret")

from app.core.document_hub import DocumentHub
from app.services.document_distributor import DistributedDocument


@pytest.mark.anyio
async def test_document_hub_rehydrates_each_call_and_reuses_request_case_data(monkeypatch):
    user_id = "GUhubtest1"
    document = DistributedDocument(
        document_id="doc-hub-1",
        user_id=user_id,
        doc_type="court_filing",
        urgency_level="high",
        key_dates=[{"type": "hearing", "date": "2026-01-20"}],
        key_parties=[{"type": "tenant", "name": "Tenant Example"}],
        key_amounts=[{"type": "rent", "amount": 950.0, "value": 950.0}],
        case_numbers=["27-CV-26-00001"],
        action_items=[],
        timeline_events=[],
    )

    class FakeDistributor:
        def __init__(self):
            self.user_document_reads = 0
            self.case_numbers = ["27-CV-26-00001"]

        async def get_user_documents(self, requested_user_id):
            assert requested_user_id == user_id
            self.user_document_reads += 1
            return [document]

        async def get_extracted_case_info(self, requested_user_id, *, documents=None):
            assert requested_user_id == user_id
            assert documents == [document]
            return {
                "documents_count": 1,
                "dates": document.key_dates,
                "parties": document.key_parties,
                "amounts": document.key_amounts,
                "case_numbers": self.case_numbers,
                "action_items": [],
                "timeline_events": [],
                "urgent_count": 1,
            }

        async def get_urgent_documents(self, requested_user_id, *, documents=None):
            assert requested_user_id == user_id
            assert documents == [document]
            return [document]

    fake = FakeDistributor()
    hub = object.__new__(DocumentHub)
    hub._initialized = True
    monkeypatch.setattr(hub, "_get_distributor", lambda: fake)

    first = await hub.get_case_data(user_id)
    assert first.primary_case_number == "27-CV-26-00001"
    assert fake.user_document_reads == 1

    fake.case_numbers = ["27-CV-26-99999"]
    second = await hub.get_case_data(user_id)
    assert second.primary_case_number == "27-CV-26-99999"
    assert fake.user_document_reads == 2

    events = await hub.get_calendar_events(user_id, case_data=second)
    assert fake.user_document_reads == 2
    assert events[0]["type"] == "hearing"

    assert not hasattr(hub, "_cache")
    assert not hasattr(hub, "_cache_ttl")
