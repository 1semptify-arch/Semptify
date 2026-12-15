"""Regression tests for transient ModuleHub document routing."""

import pytest

from app.core.module_hub import ModuleHub, ModuleType, PackType
from app.core.utc import utc_now
from app.services.azure_ai import AzureAIService, DocumentType, ExtractedDocument


def _fresh_hub(monkeypatch) -> ModuleHub:
    monkeypatch.setattr(ModuleHub, "_instance", None)
    return ModuleHub()


@pytest.mark.anyio
async def test_document_routing_delivers_transiently_without_process_memory_retention(monkeypatch):
    """Extracted document fields reach the target module but are not kept by the hub."""
    hub = _fresh_hub(monkeypatch)
    user_id = "GUhubzp4782215a"
    received = []

    async def on_pack_received(pack):
        received.append(
            {
                "id": pack.id,
                "pack_type": pack.pack_type.value,
                "target_module": pack.target_module.value,
                "status": pack.status,
            }
        )

    hub.register_module(
        module_type=ModuleType.EVICTION_DEFENSE,
        name="Eviction Defense Test Receiver",
        accepts_packs=[PackType.EVICTION_CASE, PackType.COURT_CASE],
        on_pack_received=on_pack_received,
    )
    hub.register_module(
        module_type=ModuleType.TIMELINE,
        name="Timeline Test Receiver",
        accepts_packs=[PackType.REPAIR_ISSUE],
        on_pack_received=on_pack_received,
    )

    routed = [
        (
            "eviction_notice",
            {
                "landlord_name": "LANDLORD_MARKER_4782215A",
                "tenant_name": "TENANT_MARKER_4782215A",
                "property_address": "ADDRESS_MARKER_4782215A",
                "notice_date": "DATE_MARKER_4782215A_NOTICE",
                "deadline_date": "DATE_MARKER_4782215A_DEADLINE",
                "amount_claimed": "AMOUNT_MARKER_4782215A",
                "reason": "ISSUE_MARKER_4782215A_REASON",
                "full_text": "FULL_TEXT_MARKER_4782215A",
            },
        ),
        (
            "court_summons",
            {
                "case_number": "CASE_MARKER_4782215A",
                "hearing_date": "DATE_MARKER_4782215A_HEARING",
                "hearing_time": "TIME_MARKER_4782215A",
                "court_location": "COURT_MARKER_4782215A",
                "plaintiff": "PLAINTIFF_MARKER_4782215A",
                "defendant": "DEFENDANT_MARKER_4782215A",
            },
        ),
        (
            "repair_request",
            {
                "issue_description": "ISSUE_TEXT_MARKER_4782215A",
                "request_date": "DATE_MARKER_4782215A_REQUEST",
                "landlord_response": "RESPONSE_MARKER_4782215A",
            },
        ),
    ]

    packs = []
    for index, (document_type, extracted_data) in enumerate(routed):
        pack = await hub.route_document(
            user_id=user_id,
            document_id=f"doczp4782215a{index}",
            document_type=document_type,
            extracted_data=extracted_data,
            confidence_scores=dict.fromkeys(extracted_data, 0.99),
        )
        assert pack is not None
        packs.append((pack, extracted_data))

    assert len(received) == 3
    assert {item["id"] for item in received} == {pack.id for pack, _ in packs}
    for pack, extracted_data in packs:
        for field_name, marker in extracted_data.items():
            if field_name in pack.auto_filled:
                assert pack.data[field_name] == marker

    markers = {marker for _, extracted_data in routed for marker in extracted_data.values()}

    assert hub._info_packs == {}
    with pytest.raises(TypeError):
        hub._info_packs[packs[0][0].id] = packs[0][0]
    assert hub.get_user_packs(user_id) == []
    assert hub.get_pending_packs(user_id) == []
    assert all(hub.get_info_pack(pack.id) is None for pack, _ in packs)
    assert await hub.complete_pack(packs[0][0].id, {"county": "COUNTY_MARKER_4782215A"}) is None

    user_store = hub.get_user_data(user_id)
    assert user_store == {}
    assert user_id not in hub._user_data

    process_memory_surfaces = repr(
        {
            "user_data": hub._user_data,
            "requests": list(hub._requests),
            "updates": list(hub._updates),
            "comm_log": list(hub._comm_log),
        }
    )
    assert not any(marker in process_memory_surfaces for marker in markers)

    from app.core.event_bus import event_bus

    event_history = repr([event.to_dict() for event in event_bus._event_history])
    assert not any(marker in event_history for marker in markers)

    assert hub.get_hub_status()["info_packs_total"] == 0
    assert hub.get_hub_status()["info_packs_pending"] == 0


@pytest.mark.anyio
async def test_document_pipeline_injection_leaves_no_extracted_fields_in_module_hub(tmp_path, monkeypatch):
    """The real pipeline-to-hub injection path is transient after classification."""
    import app.core.module_hub as hub_module
    import app.services.document_pipeline as pipeline_module

    monkeypatch.setattr(ModuleHub, "_instance", None)
    hub = ModuleHub()
    monkeypatch.setattr(hub_module, "module_hub", hub)

    delivery_observations = []

    async def on_documents_pack(pack):
        delivery_observations.append(
            {
                "landlord": pack.data.get("landlord_name") == "LANDLORD_MARKER_4782215A_PIPELINE",
                "tenant": pack.data.get("tenant_name") == "TENANT_MARKER_4782215A_PIPELINE",
                "lease_start": pack.data.get("lease_start") == "DATE_MARKER_4782215A_START",
                "lease_end": pack.data.get("lease_end") == "DATE_MARKER_4782215A_END",
                "rent": pack.data.get("rent_amount") == "AMOUNT_MARKER_4782215A_RENT",
                "deposit": pack.data.get("security_deposit") == "AMOUNT_MARKER_4782215A_DEPOSIT",
            }
        )

    hub.register_module(
        module_type=ModuleType.DOCUMENTS,
        name="Documents Test Receiver",
        accepts_packs=[PackType.LEASE_INFO],
        on_pack_received=on_documents_pack,
    )

    monkeypatch.setattr(pipeline_module, "HAS_CONTEXT_LOOP", False)
    pipeline = pipeline_module.DocumentPipeline(data_dir=str(tmp_path / "data" / "documents"))

    async def fake_analyze(self, content: bytes, filename: str, mime_type: str):
        return ExtractedDocument(
            doc_type=DocumentType.LEASE,
            confidence=0.95,
            title="LEASE_TITLE_MARKER_4782215A",
            summary="LEASE_SUMMARY_MARKER_4782215A",
            key_dates=[
                {"date": "DATE_MARKER_4782215A_START", "description": "Lease Start"},
                {"date": "DATE_MARKER_4782215A_END", "description": "Lease End"},
            ],
            key_parties=[
                {"name": "LANDLORD_MARKER_4782215A_PIPELINE", "role": "landlord"},
                {"name": "TENANT_MARKER_4782215A_PIPELINE", "role": "tenant"},
            ],
            key_amounts=[
                {"amount": "AMOUNT_MARKER_4782215A_RENT", "description": "rent amount"},
                {"amount": "AMOUNT_MARKER_4782215A_DEPOSIT", "description": "security deposit"},
            ],
            key_terms=["ISSUE_TERM_MARKER_4782215A"],
            full_text=content.decode("utf-8"),
            raw_response={"source": "test"},
            analyzed_at=utc_now(),
        )

    monkeypatch.setattr(AzureAIService, "analyze_document", fake_analyze)

    text = "FULL_TEXT_MARKER_4782215A_PIPELINE"
    doc = await pipeline.ingest_and_process(
        user_id="GUhubzp4782215a",
        filename="lease-marker.txt",
        content=text.encode(),
        mime_type="text/plain",
        vault_id="docvaultzp4782215a",
        storage_provider="local",
        storage_path="Semptify5.0/vault/docvaultzp4782215a_lease-marker.txt",
    )

    assert doc.status == pipeline_module.ProcessingStatus.CLASSIFIED
    assert delivery_observations and all(delivery_observations[0].values())

    markers = {
        "LANDLORD_MARKER_4782215A_PIPELINE",
        "TENANT_MARKER_4782215A_PIPELINE",
        "DATE_MARKER_4782215A_START",
        "DATE_MARKER_4782215A_END",
        "AMOUNT_MARKER_4782215A_RENT",
        "AMOUNT_MARKER_4782215A_DEPOSIT",
        "ISSUE_TERM_MARKER_4782215A",
        "FULL_TEXT_MARKER_4782215A_PIPELINE",
    }
    hub_surfaces = repr(
        {
            "user_data": hub._user_data,
            "requests": list(hub._requests),
            "updates": list(hub._updates),
            "comm_log": list(hub._comm_log),
        }
    )
    assert hub._info_packs == {}
    assert hub.get_user_data(doc.user_id) == {}
    assert doc.user_id not in hub._user_data
    assert not any(marker in hub_surfaces for marker in markers)
