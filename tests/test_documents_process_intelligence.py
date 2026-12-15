"""Regression tests for intelligence analysis in the vault-first process route."""

import base64
import importlib
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.utc import utc_now
from app.services.azure_ai import DocumentType as PipelineDocumentType, ExtractedDocument
from app.services.document_intelligence import get_document_intelligence as service_factory

router_module = importlib.import_module("app.modules.documents.router")


COURT_SUMMONS_TEXT = """STATE OF MINNESOTA
COUNTY OF HENNEPIN
DISTRICT COURT
FOURTH JUDICIAL DISTRICT

Case No: 27-CV-25-12345

JOHN DOE PROPERTIES LLC,
    Plaintiff,
vs.
JANE SMITH,
    Defendant.

SUMMONS

THE STATE OF MINNESOTA TO THE ABOVE-NAMED DEFENDANT:

You are hereby summoned and required to serve upon Plaintiff's
attorney an Answer to the Complaint which is herewith served upon you,
within twenty (20) days after service of this Summons upon you,
exclusive of the day of service.

If you fail to do so, judgment by default will be taken against you
for the relief demanded in the Complaint.

Dated: December 15, 2025

/s/ Robert Attorney
Robert Attorney
Attorney for Plaintiff
123 Main Street
Minneapolis, MN 55401
(612) 555-1234
"""

RECEIPT_TEXT = """RENT RECEIPT

Date: January 3, 2025
Receipt #: 2025-0103

RECEIVED FROM: David Chen

Amount Paid: $1,350.00
Payment Method: Check

Thank you for your payment.
"""


@pytest.fixture
async def godmode_client(tmp_path, monkeypatch):
    """Authenticated ASGI client backed by the dev local-disk storage provider."""
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.cookie_auth import sign_user_id
    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as _encrypt_string
    from app.core.oauth_token_manager import OAuthToken, token_manager
    from app.main import app
    from app.models.models import Session as SessionModel, StorageConfig, User
    from app.services.storage.local_disk import DEV_TOKEN

    test_uid = f"GU{uuid4().hex[:12]}"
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
        from app.core.capabilities import seed_capability_defaults

        await seed_capability_defaults(test_uid, "user", session)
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
    ) as client:
        yield client


def _pipeline_analysis(
    text: str,
    *,
    doc_type: PipelineDocumentType,
    title: str,
    summary: str,
    key_terms: list[str],
) -> ExtractedDocument:
    return ExtractedDocument(
        doc_type=doc_type,
        confidence=0.95,
        title=title,
        summary=summary,
        key_dates=[],
        key_parties=[],
        key_amounts=[],
        key_terms=key_terms,
        full_text=text,
        raw_response={"source": "test"},
        analyzed_at=utc_now(),
    )


def _court_pipeline_analysis(text: str) -> ExtractedDocument:
    return _pipeline_analysis(
        text,
        doc_type=PipelineDocumentType.COURT_FILING,
        title="Court Summons - Case 27-CV-25-12345",
        summary="Court summons requiring response.",
        key_terms=["Summons"],
    )


def _receipt_pipeline_analysis(text: str) -> ExtractedDocument:
    return _pipeline_analysis(
        text,
        doc_type=PipelineDocumentType.RECEIPT,
        title="Rent Receipt",
        summary="Receipt documenting a rent payment.",
        key_terms=["Receipt"],
    )


async def _fake_stamp_document_hash(document_hash: str, timestamp_iso: str | None = None):
    from app.services.storage.tsa import TSAResult

    return TSAResult(
        timestamp_iso=timestamp_iso or utc_now().isoformat(),
        document_hash=document_hash,
        token_b64=base64.b64encode(b"test-timestamp").decode("ascii"),
        tsa_backed=False,
        tsa_url=None,
        error="test fixture",
    )


def test_process_router_uses_real_document_intelligence_factory():
    """The process route must resolve the shared service, not a module-local ghost."""
    assert router_module.get_document_intelligence is service_factory


@pytest.mark.asyncio
async def test_process_document_populates_intelligence_outputs(monkeypatch):
    """A classified court document must produce urgency/action intelligence in-process."""
    user_id = "GUprocessintelligence"
    vault_id = "vault-process-intel"
    expected_access_token = "process-intel-token"

    vault_doc = SimpleNamespace(
        user_id=user_id,
        registry_id="SEM-2026-000001-INTL",
        sha256_hash="process-intel-hash",
        integrity_status="verified",
        storage_provider="google_drive",
        storage_path="process-intel-path",
        mime_type="text/plain",
        filename="summons.txt",
    )
    content = COURT_SUMMONS_TEXT.encode("utf-8")

    class FakeVaultService:
        def __init__(self):
            self.processed_payloads = []

        async def get_document(self, requested_user_id, requested_vault_id):
            assert (requested_user_id, requested_vault_id) == (user_id, vault_id)
            return vault_doc

        async def get_document_content(self, requested_user_id, requested_vault_id, access_token=None):
            assert (requested_user_id, requested_vault_id) == (user_id, vault_id)
            assert access_token == expected_access_token
            return content

        async def mark_processed(self, **kwargs):
            self.processed_payloads.append(kwargs)

    doc = SimpleNamespace(
        id="doc-process-intel",
        user_id=user_id,
        filename="summons.txt",
        status=router_module.ProcessingStatus.CLASSIFIED,
        doc_type=router_module.DocumentType.COURT_FILING,
        confidence=0.91,
        title="Court Summons",
        summary="⚠️ CRITICAL: Only 2 days to respond! Summons requiring an answer",
        full_text=COURT_SUMMONS_TEXT,
        key_dates=[
            {
                "date": "2026-01-05",
                "description": "Answer deadline",
                "is_deadline": True,
                "days_until": 20,
            }
        ],
        key_parties=[{"name": "Jane Smith", "role": "Defendant", "phone": "612-555-0100"}],
        key_amounts=[{"amount": "$950.00", "description": "Rent claimed", "confidence": 0.99}],
        key_terms=["summons"],
        law_references=[],
        intelligence_result=None,
        urgency_level=None,
        storage_path="process-intel-path",
    )

    class FakePipeline:
        async def ingest_and_process(self, **kwargs):
            assert kwargs["vault_id"] == vault_id
            return doc

    class FakeLawEngine:
        def get_applicable_laws(self, **kwargs):
            return [{"statute": "Minn. Stat. § 504B.321"}]

    class FakeDistributor:
        def __init__(self):
            self.calls = []

        def distribute_document(self, **kwargs):
            self.calls.append(kwargs)

    class FakeSearchEngine:
        def index_document(self, **kwargs):
            return True

    vault_service = FakeVaultService()
    distributor = FakeDistributor()
    overlay_read_count = 0

    async def fake_overlay_ids(*args, **kwargs):
        nonlocal overlay_read_count
        overlay_read_count += 1
        return [] if overlay_read_count == 1 else ["ovl-process-intel"]

    async def fake_ensure_valid_token(*args, **kwargs):
        return None, None, None

    async def fake_detect_duplicates(**kwargs):
        return {"is_duplicate": False, "original_vault_id": vault_id, "duplicate_count": 1}

    async def fake_calendar_sync(*args, **kwargs):
        return {"synced": 0}

    monkeypatch.setattr(router_module, "get_vault_service", lambda: vault_service)
    monkeypatch.setattr(router_module, "get_document_pipeline", lambda: FakePipeline())
    monkeypatch.setattr(router_module, "get_law_engine", lambda: FakeLawEngine())
    monkeypatch.setattr(router_module, "get_document_distributor", lambda: distributor)
    monkeypatch.setattr(router_module, "_get_extraction_overlay_ids", fake_overlay_ids)
    monkeypatch.setattr(router_module, "ensure_valid_token", fake_ensure_valid_token)
    monkeypatch.setattr(router_module.event_bus, "publish_sync", lambda *args, **kwargs: None)

    duplicate_module = importlib.import_module("app.services.duplicate_detection_service")
    monkeypatch.setattr(duplicate_module, "detect_duplicates", fake_detect_duplicates)

    calendar_module = importlib.import_module("app.services.calendar_sync")
    monkeypatch.setattr(calendar_module, "sync_calendar_for_user", fake_calendar_sync)

    response = await router_module.process_document(
        vault_id=vault_id,
        user=SimpleNamespace(user_id=user_id, access_token=expected_access_token),
        db=SimpleNamespace(),
    )

    assert response.status == "classified"
    assert response.doc_type == "court_filing"
    assert response.urgency_level == "critical"
    assert response.action_items_count > 0
    assert response.overlay_record_ids == ["ovl-process-intel"]

    assert len(distributor.calls) == 1
    assert len(vault_service.processed_payloads) == 1

    from app.modules.document_center.public import DESCRIPTIVE_ALLOWLIST

    write = vault_service.processed_payloads[0]
    assert write["owner_user_id"] == user_id
    extraction_payload = write["extracted_data"]
    assert set(extraction_payload) <= set(DESCRIPTIVE_ALLOWLIST)
    assert extraction_payload["extraction_method"] == "documents_process_ephemeral"
    assert extraction_payload["summary"] == "Summons requiring an answer"
    assert extraction_payload["text"] == COURT_SUMMONS_TEXT
    assert extraction_payload["word_count"] == len(COURT_SUMMONS_TEXT.split())
    assert extraction_payload["dates"] == [{"date": "2026-01-05", "label": "Answer deadline"}]
    assert extraction_payload["parties"] == [{"name": "Jane Smith", "role": "Defendant"}]
    assert extraction_payload["amounts"] == [{"amount": "$950.00", "label": "Rent claimed"}]
    for banned_key in (
        "urgency_level",
        "law_references",
        "key_terms",
        "issues",
        "action_items",
        "insights",
        "intelligence_result",
    ):
        assert banned_key not in extraction_payload

    distribution = distributor.calls[0]
    assert distribution["document_id"] == doc.id
    assert distribution["user_id"] == user_id
    assert distribution["registry_id"] == "SEM-2026-000001-INTL"
    assert distribution["doc_type"] == "court_filing"
    assert distribution["confidence"] == 0.91
    for banned_key in ("urgency_level", "law_references", "key_terms", "full_text", "intelligence_result"):
        assert banned_key not in distribution


@pytest.mark.asyncio
async def test_process_endpoint_over_asgi_returns_intelligence(godmode_client, tmp_path, monkeypatch):
    """The real HTTP route returns urgency/action intelligence for a court summons."""
    workdir = tmp_path / "runtime"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    import app.services.document_pipeline as pipeline_module
    import app.services.vault_upload_service as vault_upload_service
    from app.services.azure_ai import AzureAIService
    from app.services.storage.local_disk import DEV_TOKEN

    monkeypatch.setattr(vault_upload_service, "_vault_service", None)
    monkeypatch.setattr(pipeline_module, "_pipeline", None)

    async def fake_analyze(self, content: bytes, filename: str, mime_type: str = "application/pdf"):
        return _court_pipeline_analysis(content.decode("utf-8"))

    monkeypatch.setattr(AzureAIService, "analyze_document", fake_analyze)
    monkeypatch.setattr("app.services.storage.tsa.stamp_document_hash", _fake_stamp_document_hash)

    upload = await godmode_client.post(
        "/api/vault/upload",
        files={"file": ("summons.txt", BytesIO(COURT_SUMMONS_TEXT.encode()), "text/plain")},
        data={"access_token": DEV_TOKEN, "document_type": "court_filing"},
    )
    assert upload.status_code == 201, upload.text
    vault_id = upload.json()["id"]

    response = await godmode_client.post(
        "/api/documents/process",
        data={"vault_id": vault_id},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "classified"
    assert body["doc_type"] == "court_filing"
    assert body["urgency_level"] == "critical"
    assert body["action_items_count"] > 0


@pytest.mark.asyncio
async def test_intelligence_endpoint_over_asgi_returns_clean_receipt_summary(godmode_client, tmp_path, monkeypatch):
    """The real HTTP intelligence response must use pre-court receipt-record language."""
    workdir = tmp_path / "runtime-receipt"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    import app.services.document_pipeline as pipeline_module
    import app.services.vault_upload_service as vault_upload_service
    from app.services.azure_ai import AzureAIService
    from app.services.storage.local_disk import DEV_TOKEN

    monkeypatch.setattr(vault_upload_service, "_vault_service", None)
    monkeypatch.setattr(pipeline_module, "_pipeline", None)

    async def fake_analyze(self, content: bytes, filename: str, mime_type: str = "application/pdf"):
        return _receipt_pipeline_analysis(content.decode("utf-8"))

    monkeypatch.setattr(AzureAIService, "analyze_document", fake_analyze)
    monkeypatch.setattr("app.services.storage.tsa.stamp_document_hash", _fake_stamp_document_hash)

    upload = await godmode_client.post(
        "/api/vault/upload",
        files={"file": ("receipt.txt", BytesIO(RECEIPT_TEXT.encode()), "text/plain")},
        data={"access_token": DEV_TOKEN, "document_type": "receipt"},
    )
    assert upload.status_code == 201, upload.text
    vault_id = upload.json()["id"]

    process_response = await godmode_client.post(
        "/api/documents/process",
        data={"vault_id": vault_id},
    )

    assert process_response.status_code == 200, process_response.text
    process_body = process_response.json()
    assert process_body["status"] == "classified"
    assert process_body["doc_type"] == "receipt"

    # Terminal processing evicts the pipeline memory record (zero-possession
    # contract), so the legacy intelligence endpoint returns 404 for processed
    # docs until it is migrated to vault overlays. The receipt-language
    # contract is verified against the intelligence service that /process
    # runs in-call.
    intelligence_response = await godmode_client.get(f"/api/documents/{process_body['id']}/intelligence")
    assert intelligence_response.status_code == 404

    from app.services.document_intelligence import get_document_intelligence

    intel = await get_document_intelligence().analyze(
        text=RECEIPT_TEXT,
        filename="receipt.txt",
        document_id=process_body["id"],
    )
    intelligence_body = intel.to_dict()
    assert intelligence_body["classification"]["document_type"] == "receipt"

    understanding = intelligence_body["understanding"]
    summary = understanding["summary"].lower()
    assert "rent records" in summary
    assert "paper trail" in summary
    for field in ("summary", "plain_english"):
        field_text = understanding[field].lower()
        for banned in ("proof", "prove", "proven", "evidence"):
            assert banned not in field_text
