"""Regression coverage for the /api/documents/process case-number contract."""

import builtins
import importlib
import inspect
import json
import os
from types import SimpleNamespace

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SEMPTIFY_ENV", "development")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

documents_router = importlib.import_module("app.modules.documents.router")
from app.core.database import get_db
from app.core.security import yellow_access
from app.core.user_context import StorageProvider, UserContext, UserRole
from app.services.azure_ai import DocumentType
from app.services.document_pipeline import ProcessingStatus, TenancyDocument


@pytest.fixture(autouse=True)
async def setup_test_database():
    """Shadow the canonical database-creating fixture; these are contract tests."""
    yield


def _resolve_schema(schema: dict, components: dict) -> dict:
    while "$ref" in schema:
        schema = components["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def test_process_openapi_contract_has_no_case_number_field():
    app = FastAPI()
    app.include_router(documents_router.router)

    schema = app.openapi()
    operation = schema["paths"]["/api/documents/process"]["post"]
    request_content = operation["requestBody"]["content"]
    assert len(request_content) == 1
    body_schema = _resolve_schema(next(iter(request_content.values()))["schema"], schema["components"])

    assert set(body_schema["properties"]) == {"vault_id"}
    assert body_schema["required"] == ["vault_id"]
    assert "case_number" not in inspect.signature(documents_router.process_document).parameters


def test_legacy_case_number_form_field_is_ignored_and_not_distributed(monkeypatch):
    hint = "CASE-HINT-NOT-CONTRACT"
    document_text = "Summons. Case No. 27-CV-26-78344. Hearing January 20, 2026."
    vault_id = "vault-case-contract"
    user_id = "GUcase1234"
    captured = {}

    fake_user = UserContext(
        user_id=user_id,
        provider=StorageProvider.GOOGLE_DRIVE,
        storage_user_id=user_id,
        access_token="contract-test-token",
        role=UserRole.TENANT,
    )
    vault_doc = SimpleNamespace(
        user_id=user_id,
        vault_id=vault_id,
        registry_id="SEM-CONTRACT",
        storage_provider="google_drive",
        mime_type="text/plain",
        filename="summons.txt",
        safe_filename="summons.txt",
        sha256_hash="contract-hash",
        integrity_status="verified",
        storage_path="tenant-owned/summons.txt",
    )
    processed_doc = TenancyDocument(
        id=vault_id,
        user_id=user_id,
        filename="summons.txt",
        file_hash="contract-hash",
        mime_type="text/plain",
        file_size=len(document_text.encode("utf-8")),
        storage_path=f"vault://{vault_id}",
        status=ProcessingStatus.CLASSIFIED,
        doc_type=DocumentType.COURT_FILING,
        confidence=0.91,
        title="Court summons",
        summary="Court summons requiring response.",
        full_text=document_text,
        key_dates=[],
        key_parties=[],
        key_amounts=[],
        key_terms=[],
        law_references=[],
        intelligence_result={"insights": {"action_items": [], "timeline_events": []}},
        urgency_level=None,
    )

    class FakeVaultService:
        async def get_document(self, owner_id, requested_vault_id):
            assert (owner_id, requested_vault_id) == (user_id, vault_id)
            return vault_doc

        async def get_document_content(self, owner_id, requested_vault_id, access_token=None):
            assert (owner_id, requested_vault_id) == (user_id, vault_id)
            assert access_token == "contract-test-token"
            return document_text.encode("utf-8")

        async def mark_processed(self, **kwargs):
            captured["mark_processed"] = kwargs

    class FakePipeline:
        async def ingest_and_process(self, **kwargs):
            captured["pipeline"] = kwargs
            return processed_doc

    class FakeLawEngine:
        def __init__(self):
            self.calls = []
            self.no_laws = []
            self.no_statutes = []

        def get_applicable_laws(self, **kwargs):
            self.calls.append(("laws", kwargs))
            return self.no_laws

        def match_statutes(self, **kwargs):
            self.calls.append(("statutes", kwargs))
            return self.no_statutes

    class FakeIntelligenceResult:
        def to_dict(self):
            return {
                "urgency": {"level": "high"},
                "extracted_data": {"case_numbers": ["27-CV-26-78344"]},
                "insights": {"action_items": [], "timeline_events": []},
            }

    class FakeIntelligenceService:
        async def analyze(self, **kwargs):
            captured["intelligence"] = kwargs
            return FakeIntelligenceResult()

    class FakeDistributor:
        def distribute_document(self, **kwargs):
            captured["distribution"] = kwargs

    async def fake_overlay_ids(vault_document, owner_id, access_token):
        return ["overlay-case-contract"] if "mark_processed" in captured else []

    real_import = builtins.__import__
    blocked_integrations = {
        "app.services.positronic_brain",
        "app.core.search_engine",
        "app.services.filedored_service",
        "app.services.storage",
        "app.services.unified_overlay_manager",
        "app.services.duplicate_detection_service",
        "app.services.calendar_sync",
    }

    def skip_downstream_integrations(name, *args, **kwargs):
        if name in blocked_integrations:
            raise ImportError(f"{name} disabled outside this contract test's scope")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", skip_downstream_integrations)
    monkeypatch.setattr(documents_router, "HAS_VAULT_SERVICE", True)
    monkeypatch.setattr(documents_router, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(documents_router, "get_document_pipeline", lambda: FakePipeline())
    monkeypatch.setattr(documents_router, "get_law_engine", lambda: FakeLawEngine())
    monkeypatch.setattr(documents_router, "get_document_intelligence", lambda: FakeIntelligenceService(), raising=False)
    monkeypatch.setattr(documents_router, "HAS_DISTRIBUTOR", True)
    monkeypatch.setattr(documents_router, "get_document_distributor", lambda: FakeDistributor())
    monkeypatch.setattr(documents_router, "_get_extraction_overlay_ids", fake_overlay_ids)
    monkeypatch.setattr(documents_router, "event_bus", SimpleNamespace(publish_sync=lambda *args, **kwargs: None))

    app = FastAPI()
    app.include_router(documents_router.router)
    capability_gate = documents_router.router.dependencies[0].dependency
    app.dependency_overrides[capability_gate] = lambda: None
    app.dependency_overrides[yellow_access] = lambda: fake_user

    async def fake_db():
        yield None

    app.dependency_overrides[get_db] = fake_db

    with TestClient(app) as client:
        response = client.post(
            "/api/documents/process",
            data={"vault_id": vault_id, "case_number": hint},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "classified"
    assert payload["id"] == vault_id
    assert payload["vault_id"] == vault_id
    assert payload["overlay_record_ids"] == ["overlay-case-contract"]
    assert hint not in json.dumps(payload)

    assert captured["pipeline"]["vault_id"] == vault_id
    assert captured["pipeline"]["content"] == document_text.encode("utf-8")
    assert captured["intelligence"]["text"] == document_text
    extraction_payload = captured["mark_processed"]["extracted_data"]
    assert extraction_payload["text"] == document_text
    assert hint not in json.dumps(extraction_payload)
    # Distribution is metadata-only by design (transient vault reads): no
    # extraction content — including document-derived case numbers — leaves
    # the tenant-owned overlay channel, so the distributor receipt carries
    # neither the hint nor extracted case_numbers.
    assert "case_numbers" not in captured["distribution"]
    assert hint not in json.dumps(captured["distribution"])
