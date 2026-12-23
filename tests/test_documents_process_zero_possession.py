"""End-to-end regression for vault-first zero-possession document processing."""

import base64
import json
from io import BytesIO

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.utc import utc_now
from app.services.azure_ai import DocumentType, ExtractedDocument

COURT_TEXT = """STATE OF MINNESOTA
DISTRICT COURT
COUNTY OF HENNEPIN

Case No. 27-CV-26-78344

SUMMONS AND COMPLAINT - UNLAWFUL DETAINER

Plaintiff Example Landlord LLC
v.
Defendant Tenant Example

You are hereby summoned and required to appear in court regarding an eviction action and recovery of premises.
The hearing is scheduled for January 20, 2026 at 9:00 AM.

UNIQUE_ZERO_POSSESSION_MARKER_78F344E4

The complaint alleges unpaid rent in the amount of $950.00 plus additional costs.
"""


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

    test_uid = "GUzeropro1"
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
    ) as ac:
        ac.test_uid = test_uid  # type: ignore[attr-defined]
        yield ac


def _court_analysis(text: str) -> ExtractedDocument:
    return ExtractedDocument(
        doc_type=DocumentType.COURT_FILING,
        confidence=0.95,
        title="Court Summons - Case 27-CV-26-78344",
        summary="⚠️ URGENT: 7 days to respond. Court summons requiring response.",
        key_dates=[
            {
                "date": "2026-01-20",
                "description": "Court Hearing Date",
                "is_deadline": True,
                "days_until": 38,
            }
        ],
        key_parties=[
            {"name": "Example Landlord LLC", "role": "Plaintiff/Landlord", "phone": "612-555-0100"},
            {"name": "Tenant Example", "role": "Defendant/Tenant"},
        ],
        key_amounts=[{"amount": "$950.00", "description": "Payment Amount", "confidence": 0.98}],
        key_terms=["Unlawful Detainer", "Eviction"],
        full_text=text,
        raw_response={"source": "test"},
        analyzed_at=utc_now(),
    )


@pytest.mark.anyio
async def test_documents_process_writes_no_server_side_tenant_content(godmode_client, tmp_path, monkeypatch):
    """POST /process analyzes vault bytes but persists content only in user overlays."""
    workdir = tmp_path / "runtime"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    import app.services.document_pipeline as pipeline_module
    import app.services.vault_upload_service as vault_upload_service
    from app.services.azure_ai import AzureAIService
    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.storage.tsa import TSAResult

    # Force fresh service instances inside the isolated runtime cwd.
    monkeypatch.setattr(vault_upload_service, "_vault_service", None)
    monkeypatch.setattr(pipeline_module, "_pipeline", None)

    async def fake_analyze(self, content: bytes, filename: str, mime_type: str = "application/pdf"):
        return _court_analysis(content.decode("utf-8"))

    async def fake_stamp(document_hash: str, timestamp_iso: str | None = None):
        return TSAResult(
            timestamp_iso=timestamp_iso or utc_now().isoformat(),
            document_hash=document_hash,
            token_b64=base64.b64encode(b"test-timestamp").decode("ascii"),
            tsa_backed=False,
            tsa_url=None,
            error="test fixture",
        )

    monkeypatch.setattr(AzureAIService, "analyze_document", fake_analyze)
    monkeypatch.setattr("app.services.storage.tsa.stamp_document_hash", fake_stamp)

    client = godmode_client
    upload = await client.post(
        "/api/vault/upload",
        files={"file": ("eviction_summons.txt", BytesIO(COURT_TEXT.encode()), "text/plain")},
        data={"access_token": DEV_TOKEN, "document_type": "court_filing"},
    )
    assert upload.status_code == 201, upload.text
    vault_id = upload.json()["id"]

    response = await client.post(
        "/api/documents/process",
        data={"vault_id": vault_id},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "classified"
    assert body["doc_type"] == "court_filing"

    # The request receives the processing result, but the pipeline memory index
    # does not retain the tenant document after terminal processing.
    pipeline = pipeline_module.get_document_pipeline()
    assert pipeline.get_document(vault_id) is None
    assert pipeline.get_user_documents(client.test_uid) == []

    assert body["overlay_record_ids"], body
    assert "written back to vault overlays" in body["message"]

    # No legacy server-side pipeline artifacts exist, even for a court document
    # that would previously have triggered case auto-creation.
    assert not (workdir / "data" / "documents").exists()
    assert not (workdir / "data" / "documents" / "index.json").exists()
    assert not (workdir / "data" / "cases").exists()

    from sqlalchemy import select

    from app.core.database import get_db_session
    from app.models.models import DocumentPipelineIndex

    async with get_db_session() as db:
        rows = (await db.execute(select(DocumentPipelineIndex))).scalars().all()
    assert rows == []

    marker = b"UNIQUE_ZERO_POSSESSION_MARKER_78F344E4"
    for db_file in tmp_path.glob("test.db*"):
        if db_file.is_file():
            assert marker not in db_file.read_bytes(), f"tenant content found in {db_file.name}"

    server_side_hits = []
    for path in workdir.rglob("*"):
        if path.is_file() and marker in path.read_bytes():
            server_side_hits.append(path.relative_to(workdir).as_posix())
    assert server_side_hits == []

    # The durable extraction exists only in the user's local-cloud vault overlay.
    overlay_dir = tmp_path / "local_cloud" / "Semptify5.0" / "Vault" / "overlays" / "documents"
    extraction_overlays = []
    for path in overlay_dir.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("overlay_type") == "document_extraction":
            extraction_overlays.append(data)
    assert extraction_overlays, "no document extraction overlay written to user storage"
    extraction = extraction_overlays[-1]
    payload = extraction["payload"]
    assert payload["extraction_method"] == "documents_process_ephemeral"
    assert "UNIQUE_ZERO_POSSESSION_MARKER_78F344E4" in payload["text"]
    assert extraction["overlay_id"] in body["overlay_record_ids"]
    # The durable extraction overlay stays inside the canonical descriptive
    # read boundary; downstream urgency/legal/timeline views are rederived
    # transiently rather than persisted as process- or overlay-resident analysis.
    for non_descriptive_key in ("urgency_level", "action_items", "timeline_events", "law_references"):
        assert non_descriptive_key not in extraction["payload"]

    # Downstream module reads are rehydrated from that tenant-owned overlay,
    # not from DocumentDistributor or DocumentHub process memory.
    from app.core.document_hub import get_document_hub
    from app.services.document_distributor import get_document_distributor

    distributor = get_document_distributor()
    distributed_docs = await distributor.get_user_documents(client.test_uid)
    distributed = next((doc for doc in distributed_docs if doc.document_id == vault_id), None)
    assert distributed is not None
    assert distributed.summary == "Court summons requiring response."
    assert distributed.document_id == vault_id
    assert not hasattr(distributed, "full_text")
    assert not hasattr(distributor, "_distributed_docs")
    assert not hasattr(distributor, "_user_docs")

    case_data = await get_document_hub().get_case_data(client.test_uid)
    # The form-field hint is explicitly ephemeral to the processing pass, so
    # only the case number rederived from the tenant-owned document text survives.
    assert case_data.primary_case_number == "27-CV-26-78344"
    assert "CASE-ZP-78" not in case_data.case_numbers
    assert case_data.hearing_date == "2026-01-20"
    assert case_data.tenant_name == "Tenant Example"
    assert case_data.landlord_name == "Example Landlord LLC"
    assert not hasattr(get_document_hub(), "_cache")

    from app.modules.document_center.public import DESCRIPTIVE_ALLOWLIST, read_summary

    assert set(payload) <= set(DESCRIPTIVE_ALLOWLIST)
    assert payload["summary"] == "Court summons requiring response."
    assert payload["dates"] == [{"date": "2026-01-20", "label": "Court Hearing Date"}]
    assert payload["parties"] == [
        {"name": "Example Landlord LLC", "role": "Plaintiff/Landlord"},
        {"name": "Tenant Example", "role": "Defendant/Tenant"},
    ]
    assert payload["amounts"] == [{"amount": "$950.00", "label": "Payment Amount"}]
    assert payload["word_count"] == len(COURT_TEXT.split())
    for banned_key in (
        "urgency_level",
        "law_references",
        "key_terms",
        "issues",
        "action_items",
        "insights",
        "intelligence_result",
    ):
        assert banned_key not in payload
    assert "CASE-ZP-78" not in json.dumps(payload)

    summary = await read_summary(client.test_uid, vault_id)
    assert summary is not None
    assert summary["read"] == payload
    assert set(summary["read"]) <= set(DESCRIPTIVE_ALLOWLIST)


def test_export_download_route_is_not_shadowed_by_doc_id_download():
    """The literal export route must win before the parameterized download route."""
    from starlette.routing import Match

    from app.modules.documents.router import router

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/documents/export/download",
        "root_path": "",
        "headers": [],
        "query_string": b"",
    }
    full_matches = []
    for route in router.routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            full_matches.append(route)

    assert full_matches
    assert full_matches[0].path == "/api/documents/export/download"

    route_paths = [route.path for route in router.routes]
    assert route_paths.index("/api/documents/export/download") < route_paths.index("/api/documents/{doc_id}/download")


def test_content_disposition_escapes_header_unsafe_filename():
    """Vault filenames must not be interpolated raw into response headers."""
    from app.modules.documents.router import _content_disposition

    header = _content_disposition("attachment", 'bad"\r\nx-test: injected.txt')

    assert "\r" not in header
    assert "\n" not in header
    assert 'bad"' not in header
    assert "filename*=utf-8''" in header


def test_archive_member_filename_blocks_path_traversal():
    """Export ZIP members must remain single path segments."""
    from app.modules.documents.router import _archive_member_filename

    assert _archive_member_filename("../../evil.txt") == "evil.txt"
    assert _archive_member_filename("..\\..\\evil.txt") == "evil.txt"
    assert _archive_member_filename("..") == "document"
    assert "\x00" not in _archive_member_filename("bad\x00name.txt")


def test_safe_media_type_rejects_header_unsafe_value():
    """Vault-declared content types must not become raw response header text."""
    from app.modules.documents.router import _safe_media_type

    assert _safe_media_type("text/plain") == "text/plain"
    assert _safe_media_type("text/plain\r\nx-test: injected") == "application/octet-stream"
    assert _safe_media_type(None) == "application/octet-stream"
