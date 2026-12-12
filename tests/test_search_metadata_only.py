"""Regression tests for metadata-only zero-possession document search."""

import importlib.util
import json
import logging
from io import BytesIO

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.utc import utc_now
from app.services.azure_ai import DocumentType, ExtractedDocument

CONTENT_MARKER = "UNIQUE_SEARCH_CONTENT_MARKER_C38D2D9F"
METADATA_TAG = "LEASEHOLDMETADATAONLY"
FILENAME = "metadata_eviction_notice_c38.txt"
COURT_TEXT = f"""STATE OF MINNESOTA
DISTRICT COURT

SUMMONS AND COMPLAINT - UNLAWFUL DETAINER

{CONTENT_MARKER}

The complaint alleges unpaid rent in the amount of $950.00 plus additional costs.
"""


@pytest.fixture
async def search_client(tmp_path, monkeypatch):
    """Authenticated client whose storage backend is the dev local-disk provider."""
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.cookie_auth import sign_user_id
    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as _encrypt_string
    from app.core.oauth_token_manager import OAuthToken, token_manager
    from app.main import app
    from app.models.models import Session as SessionModel, StorageConfig, User
    from app.services.storage.local_disk import DEV_TOKEN

    test_uid = "GUsearch01"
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
        token_manager.tokens.pop(test_uid, None)


def test_process_memory_search_engine_module_removed():
    """The process-memory inverted index module is gone, not merely bypassed."""
    assert importlib.util.find_spec("app.core.search_engine") is None


def test_index_and_statistics_routes_removed():
    """There is no API left that can feed or inspect a server-side document index."""
    from app.modules.search.router import router

    paths = {getattr(route, "path", "") for route in router.routes}
    assert "/index" not in paths
    assert "/index/{document_id}" not in paths
    assert "/statistics" not in paths


@pytest.mark.anyio
async def test_processed_document_content_is_not_searchable_but_metadata_is(search_client, tmp_path, monkeypatch, caplog):
    """Upload/process content must not become searchable server memory; metadata still must."""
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
        return ExtractedDocument(
            doc_type=DocumentType.COURT_FILING,
            confidence=0.95,
            title="Court Summons",
            summary="Court summons requiring response.",
            key_dates=[{"date": "2026-01-20", "description": "Court Hearing Date"}],
            key_parties=[{"name": "Tenant Example", "role": "Defendant/Tenant"}],
            key_amounts=[{"amount": "$950.00", "description": "Payment Amount"}],
            key_terms=["Unlawful Detainer", "Eviction"],
            full_text=content.decode("utf-8"),
            raw_response={"source": "test"},
            analyzed_at=utc_now(),
        )

    monkeypatch.setattr(AzureAIService, "analyze_document", fake_analyze)

    upload = await search_client.post(
        "/api/vault/upload",
        files={"file": (FILENAME, BytesIO(COURT_TEXT.encode()), "text/plain")},
        data={
            "access_token": DEV_TOKEN,
            "document_type": "court_filing",
            "description": "metadata-only eviction description",
            "tags": f"evidence,{METADATA_TAG}",
        },
    )
    assert upload.status_code == 201, upload.text
    vault_id = upload.json()["id"]

    processed = await search_client.post("/api/documents/process", data={"vault_id": vault_id})
    assert processed.status_code == 200, processed.text
    assert processed.json()["status"] == "classified"

    content_response = await search_client.get("/api/search/", params={"q": CONTENT_MARKER})
    assert content_response.status_code == 200, content_response.text
    content_body = content_response.json()
    assert content_body["documents"] == []

    metadata_response = await search_client.get("/api/search/", params={"q": "metadata_eviction_notice"})
    assert metadata_response.status_code == 200, metadata_response.text
    metadata_docs = metadata_response.json()["documents"]
    assert len(metadata_docs) == 1
    assert metadata_docs[0]["title"] == FILENAME
    assert metadata_docs[0]["metadata"]["metadata_only"] is True
    assert CONTENT_MARKER not in json.dumps(metadata_docs[0])

    advanced = await search_client.get("/api/search/advanced", params={"q": METADATA_TAG.lower()})
    assert advanced.status_code == 200, advanced.text
    advanced_body = advanced.json()
    assert advanced_body["metadata_only"] is True
    assert advanced_body["content_search"] == "disabled_zero_possession"
    assert advanced_body["total"] == 1
    assert advanced_body["results"][0]["match_type"] == "metadata"
    assert "content" not in advanced_body["results"][0]["document"]
    assert CONTENT_MARKER not in json.dumps(advanced_body["results"][0])

    filtered = await search_client.get(
        "/api/search/advanced",
        params={"q": "eviction", "file_types": "text/plain", "tags": METADATA_TAG},
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["total"] == 1

    rejected = await search_client.get(
        "/api/search/advanced",
        params={"q": CONTENT_MARKER, "search_type": "full_text"},
    )
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"] == "content_search_disabled"

    incomplete_range = await search_client.get(
        "/api/search/advanced",
        params={"q": "eviction", "date_from": "2026-01-01"},
    )
    assert incomplete_range.status_code == 422, incomplete_range.text
    assert incomplete_range.json()["error"] == "incomplete_date_range"

    reversed_range = await search_client.get(
        "/api/search/advanced",
        params={"q": "eviction", "date_from": "2026-01-02", "date_to": "2026-01-01"},
    )
    assert reversed_range.status_code == 422, reversed_range.text
    assert reversed_range.json()["error"] == "invalid_date_range"

    suggestions = await search_client.get("/api/search/suggestions", params={"q": "metadata_evic"})
    assert suggestions.status_code == 200, suggestions.text
    assert FILENAME in suggestions.json()["suggestions"]
    assert suggestions.json()["metadata_only"] is True

    class BrokenVaultService:
        async def get_user_documents(self, *args, **kwargs):
            raise RuntimeError("provider-controlled-secret-path-c38")

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: BrokenVaultService())
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.modules.search.router"):
        failed_search = await search_client.get("/api/search/", params={"q": "metadata_eviction_notice"})
    assert failed_search.status_code == 200, failed_search.text
    assert "provider-controlled-secret-path-c38" not in caplog.text
    assert "exception_type=RuntimeError" in caplog.text

    assert (await search_client.get("/api/search/statistics")).status_code == 404
    assert (await search_client.post("/api/search/index", params={"document_id": vault_id})).status_code == 404
    assert (await search_client.delete(f"/api/search/index/{vault_id}")).status_code == 404
