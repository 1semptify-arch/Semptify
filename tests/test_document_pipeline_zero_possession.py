"""Regression tests for the zero-possession document pipeline boundary."""

import pytest

from app.core.utc import utc_now
from app.services.azure_ai import AzureAIService, DocumentType, ExtractedDocument


def _fake_extracted(text: str, filename: str) -> ExtractedDocument:
    return ExtractedDocument(
        doc_type=DocumentType.LEASE,
        confidence=0.95,
        title=filename,
        summary="Lease summary",
        key_dates=[{"date": "2026-01-15", "description": "lease date"}],
        key_parties=[{"name": "Tenant Example", "role": "tenant"}],
        key_amounts=[{"amount": "$950.00", "description": "monthly rent"}],
        key_terms=["rent"],
        full_text=text,
        raw_response={"source": "test"},
        analyzed_at=utc_now(),
    )


@pytest.mark.anyio
async def test_pipeline_process_is_ephemeral_and_writes_nothing(tmp_path, monkeypatch):
    """Pipeline analysis must create no server-side document/index/case artifacts."""
    workdir = tmp_path / "runtime"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    import app.services.document_pipeline as pipeline_module

    monkeypatch.setattr(pipeline_module, "HAS_CONTEXT_LOOP", False)
    monkeypatch.setattr(pipeline_module, "HAS_MODULE_HUB", False)

    pipeline = pipeline_module.DocumentPipeline(data_dir=str(workdir / "data" / "documents"))

    async def fake_analyze(self, content: bytes, filename: str, mime_type: str):
        return _fake_extracted(content.decode("utf-8"), filename)

    monkeypatch.setattr(AzureAIService, "analyze_document", fake_analyze)

    text = "LEASE AGREEMENT\nMonthly rent: $950.00\nTenant Example"
    doc = await pipeline.ingest_and_process(
        user_id="GUzero001",
        filename="lease.txt",
        content=text.encode(),
        mime_type="text/plain",
        vault_id="docvaultzero1",
        storage_provider="local",
        storage_path="Semptify5.0/vault/docvaultzero1_lease.txt",
    )

    assert doc.status == pipeline_module.ProcessingStatus.CLASSIFIED
    assert doc.id == "docvaultzero1"
    assert doc.full_text == text

    # Terminal processing evicts the pipeline-owned memory index entry while
    # preserving the caller-owned processing result.
    assert pipeline.get_document(doc.id) is None
    assert pipeline.get_user_documents("GUzero001") == []

    # No document bytes, fallback index, or auto-created case files were written.
    assert not (workdir / "data" / "documents").exists()
    assert not (workdir / "data" / "cases").exists()
    assert list(workdir.rglob("*")) == []

    # A new instance cannot hydrate tenant content: memory is process-local only.
    fresh = pipeline_module.DocumentPipeline(data_dir=str(workdir / "data" / "documents"))
    assert fresh.get_document(doc.id) is None

    same_content_different_vault = await pipeline.ingest(
        user_id="GUzero001",
        filename="copy.txt",
        content=text.encode(),
        mime_type="text/plain",
        vault_id="docvaultcopy1",
        storage_provider="local",
        storage_path="Semptify5.0/vault/docvaultcopy1_copy.txt",
    )
    assert same_content_different_vault.id == "docvaultcopy1"
    assert same_content_different_vault.id != doc.id

    # The pipeline never writes the extracted payload into DocumentPipelineIndex.
    from sqlalchemy import select

    from app.core.database import get_db_session
    from app.models.models import DocumentPipelineIndex

    async with get_db_session() as db:
        rows = (await db.execute(select(DocumentPipelineIndex))).scalars().all()
    assert rows == []


@pytest.mark.anyio
async def test_pipeline_reprocess_reads_vault_bytes_without_local_copy(tmp_path, monkeypatch):
    """A vault-linked document can be reprocessed from user storage, not disk."""
    workdir = tmp_path / "runtime"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    import app.services.document_pipeline as pipeline_module
    import app.services.vault_upload_service as vault_upload_service

    monkeypatch.setattr(pipeline_module, "HAS_CONTEXT_LOOP", False)
    monkeypatch.setattr(pipeline_module, "HAS_MODULE_HUB", False)

    class FakeVaultService:
        def __init__(self, content: bytes):
            self.content = content
            self.calls = []

        async def get_document_content(self, vault_id: str, access_token: str | None = None):
            self.calls.append((vault_id, access_token))
            return self.content

    text = "LEASE AGREEMENT\nTenant Example"
    fake_vault = FakeVaultService(text.encode())
    monkeypatch.setattr(vault_upload_service, "_vault_service", fake_vault)

    pipeline = pipeline_module.DocumentPipeline(data_dir=str(workdir / "data" / "documents"))

    async def fake_analyze(self, content: bytes, filename: str, mime_type: str):
        return _fake_extracted(content.decode("utf-8"), filename)

    monkeypatch.setattr(AzureAIService, "analyze_document", fake_analyze)

    doc = await pipeline.ingest(
        user_id="GUzero002",
        filename="lease.txt",
        content=text.encode(),
        mime_type="text/plain",
        vault_id="docvaultzero2",
        storage_provider="local",
        storage_path="Semptify5.0/vault/docvaultzero2_lease.txt",
    )

    processed = await pipeline.process(doc.id)

    assert processed.status == pipeline_module.ProcessingStatus.CLASSIFIED
    assert processed.full_text == text
    assert processed is not doc
    assert doc.full_text is None
    assert pipeline.get_document(doc.id) is None
    assert fake_vault.calls and fake_vault.calls[0][0] == "docvaultzero2"
    assert not (workdir / "data" / "documents").exists()
    assert not (workdir / "data" / "cases").exists()


@pytest.mark.anyio
async def test_pipeline_process_failure_evicts_memory_index(tmp_path, monkeypatch):
    """A failed processing call still evicts the pipeline-owned memory record."""
    workdir = tmp_path / "runtime"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    import app.services.document_pipeline as pipeline_module

    monkeypatch.setattr(pipeline_module, "HAS_CONTEXT_LOOP", False)
    monkeypatch.setattr(pipeline_module, "HAS_MODULE_HUB", False)

    pipeline = pipeline_module.DocumentPipeline(data_dir=str(workdir / "data" / "documents"))

    async def fail_analyze(self, content: bytes, filename: str, mime_type: str):
        raise RuntimeError("sentinel processing failure")

    monkeypatch.setattr(AzureAIService, "analyze_document", fail_analyze)

    text = "LEASE AGREEMENT\nTenant Example"
    ingested = await pipeline.ingest(
        user_id="GUzero003",
        filename="lease.txt",
        content=text.encode(),
        mime_type="text/plain",
        vault_id="docvaultfail1",
        storage_provider="local",
        storage_path="Semptify5.0/vault/docvaultfail1_lease.txt",
    )

    processed = await pipeline.process(ingested.id, content=text.encode())

    assert processed.status == pipeline_module.ProcessingStatus.FAILED
    assert processed.summary == "Processing failed"
    assert processed.full_text is None
    assert processed is not ingested
    assert pipeline.get_document(ingested.id) is None
    assert pipeline.get_user_documents("GUzero003") == []


@pytest.mark.anyio
async def test_pipeline_intelligence_result_is_not_cached_in_memory(tmp_path, monkeypatch):
    """Intelligence output is returned to callers without being cached on the document record."""
    workdir = tmp_path / "runtime"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    import app.services.document_pipeline as pipeline_module

    pipeline = pipeline_module.DocumentPipeline(data_dir=str(workdir / "data" / "documents"))
    monkeypatch.setattr(pipeline_module, "HAS_INTELLIGENCE", True)

    text = "LEASE AGREEMENT\nTenant Example"
    action_items = [{"title": "Answer the court notice"}]

    class FakeResult:
        def to_dict(self):
            return {
                "urgency": {"level": "high"},
                "insights": {"action_items": action_items},
            }

    class FakeIntelligence:
        async def analyze(self, text: str, filename: str, document_id: str | None = None):
            assert text == "LEASE AGREEMENT\nTenant Example"
            return FakeResult()

    monkeypatch.setattr(pipeline_module, "get_document_intelligence", lambda: FakeIntelligence(), raising=False)

    doc = await pipeline.ingest(
        user_id="GUzero004",
        filename="lease.txt",
        content=text.encode(),
        mime_type="text/plain",
        vault_id="docvaultintel1",
        storage_provider="local",
        storage_path="Semptify5.0/vault/docvaultintel1_lease.txt",
    )
    doc.status = pipeline_module.ProcessingStatus.CLASSIFIED
    doc.full_text = text

    result = await pipeline.get_intelligence(doc.id)

    assert result is not None
    assert result["urgency"]["level"] == "high"
    assert doc.intelligence_result is None
    assert doc.urgency_level is None
    assert doc.action_items is None

    urgent = await pipeline.get_urgent_documents("GUzero004")
    assert len(urgent) == 1
    assert urgent[0]["urgency_level"] == "high"
    assert urgent[0]["action_items"] == action_items
