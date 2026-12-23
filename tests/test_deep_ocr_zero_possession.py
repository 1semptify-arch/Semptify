"""Regression proof for the Deep OCR zero-possession boundary.

The live handler test uses the real registered ``deep_ocr`` job handler and a
real SQLite database, but substitutes a minimal in-memory intake document so
this test does not exercise the legacy intake disk cache (a separate teardown
path). The privacy boundary under test is server-side persistence and memory:
pass-2 analysis may be written to the tenant overlay, never stored in
``document_pipeline_index`` or retained in completed-job status.
"""

import asyncio
import importlib.util
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import job_processor
from app.models.models import DeepOCRStatus, DocumentPipelineIndex

MARKER = "UNIQUE_DEEP_OCR_CONTENT_MARKER_2CF11B5A"
FORBIDDEN_PAYLOAD_KEYS = {
    "pass2_results",
    "pass2_error",
    "full_text",
    "intelligence_result",
    "filename",
    "mime_type",
    "urgency",
}


@pytest.fixture
async def setup_test_database():
    """Shadow the canonical autouse DB fixture; this test owns its schema."""
    yield


async def _install_pipeline_index_session(monkeypatch, db_path):
    """Point the handler at an isolated real SQLite pipeline-index table."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(DocumentPipelineIndex.__table__.create)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def test_db_session():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    monkeypatch.setattr(job_processor, "get_db_session", test_db_session)
    return engine, test_db_session


def _make_test_db_session(engine):
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def test_db_session():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    return test_db_session


def _install_intake_document(monkeypatch, doc_id):
    """Give the real handler one minimal in-memory intake document."""
    extraction = SimpleNamespace(
        full_text=f"Hearing date: January 20, 2026. {MARKER}",
        doc_type=SimpleNamespace(value="court_summons"),
    )
    intake_doc = SimpleNamespace(
        id=doc_id,
        filename="tenant-secret-lease.pdf",
        extraction=extraction,
        storage_provider="google_drive",
        storage_path="tenant-controlled-storage/lease.txt",
    )

    class FakeIntakeEngine:
        def get_document(self, requested_doc_id):
            return intake_doc if requested_doc_id == doc_id else None

    import app.services.document_intake as intake_module

    monkeypatch.setattr(intake_module, "get_intake_engine", lambda: FakeIntakeEngine())
    return intake_doc


def _registered_processor():
    processor = job_processor.JobProcessor(max_workers=1)
    job_processor.register_default_handlers(processor)
    return processor


def _assert_class_only_failure_log(caplog, log_prefix, sensitive_fragments):
    """Assert one failure log retains class-only context without raw detail."""
    failure_records = [
        record
        for record in caplog.records
        if record.name == "app.core.job_processor" and log_prefix in record.getMessage()
    ]
    assert len(failure_records) == 1
    message = failure_records[0].getMessage()
    assert failure_records[0].exc_info is None
    assert "error_id=err_" in message
    assert "exception_type=RuntimeError" in message
    assert "Traceback (most recent call last)" not in caplog.text
    for fragment in sensitive_fragments:
        assert fragment not in caplog.text


@pytest.mark.anyio
async def test_live_deep_ocr_job_persists_no_analysis_payload(tmp_path, monkeypatch):
    """Run the real deep_ocr handler against a real DB and inspect the row.

    The row begins poisoned with legacy server-side content. A correct handler
    must both avoid adding new pass2 analysis and scrub the operational payload
    down to the vault link while still returning pass2 results transiently to
    the job caller.
    """
    engine, test_db_session = await _install_pipeline_index_session(
        monkeypatch,
        tmp_path / "deep_ocr_zero_possession.db",
    )

    doc_id = "docdeepocr0001"
    user_id = "GUdeepocr1"
    vault_id = "vaultdeepocr01"
    poisoned_payload = {
        "vault_id": vault_id,
        "filename": "tenant-secret-lease.pdf",
        "mime_type": "text/plain",
        "urgency": "high",
        "pass2_results": [{"raw_text": "January 20, 2026", "semantic_label": "deadline"}],
        "pass2_error": "tenant-sensitive failure detail",
        "intelligence_result": {"summary": f"tenant summary {MARKER}"},
        "full_text": f"legacy full text {MARKER}",
    }

    async with test_db_session() as db:
        db.add(
            DocumentPipelineIndex(
                doc_id=doc_id,
                user_id=user_id,
                payload_json=json.dumps(poisoned_payload),
                deep_ocr_status=DeepOCRStatus.FAILED.value,
            )
        )

    _install_intake_document(monkeypatch, doc_id)

    # Route the cloud-provider overlay write into the dev local-disk provider,
    # which plays the role of tenant-owned storage in god-mode tests.
    local_cloud = tmp_path / "local_cloud"
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(local_cloud))

    import app.core.auto_refresh as auto_refresh_module
    from app.services.storage.local_disk import DEV_TOKEN

    async def fake_ensure_valid_token(_user_id, _db):
        return True, SimpleNamespace(access_token=DEV_TOKEN), "success"

    monkeypatch.setattr(auto_refresh_module, "ensure_valid_token", fake_ensure_valid_token)

    processor = _registered_processor()
    # Websocket notification fanout is a separate cross-tenant authorization
    # surface under active repair; it is not the persistence boundary here.
    monkeypatch.setattr(job_processor.JobProcessor, "_send_job_notification", lambda *_args: None)
    job = job_processor.Job(
        id="jobdeepocr0001",
        type="deep_ocr",
        payload={"doc_id": doc_id, "user_id": user_id, "vault_id": vault_id},
        user_id=user_id,
    )

    # Exercise the real job-execution path, including its nested event loop,
    # in a worker thread just as the production worker pool does.
    await asyncio.to_thread(processor._process_job, job)

    assert job.status is job_processor.JobStatus.COMPLETED
    result = job.result or {}
    assert result["doc_id"] == doc_id
    assert result["vault_id"] == vault_id
    assert result["status"] == DeepOCRStatus.COMPLETE.value
    assert result["pass2_result_count"] == 1
    assert result["overlay_id"]
    assert result["error"] is None
    assert set(result) == {"doc_id", "vault_id", "status", "pass2_result_count", "overlay_id", "error"}

    completed_job = processor.completed_jobs[job.id]
    job_status = processor.get_job_status(job.id)
    user_jobs = processor.get_user_jobs(user_id)
    assert job_status is not None
    assert len(user_jobs) == 1
    for serialized_view in (completed_job.to_dict(), job_status, user_jobs[0]):
        result_view = serialized_view["result"] or {}
        assert "pass2_results" not in result_view
        assert result_view["pass2_result_count"] == 1
        serialized = json.dumps(serialized_view, sort_keys=True)
        assert MARKER not in serialized
        assert "January 20, 2026" not in serialized
        assert "tenant-sensitive failure detail" not in serialized

    async with test_db_session() as db:
        rows = (await db.execute(select(DocumentPipelineIndex))).scalars().all()

    assert len(rows) == 1
    row = rows[0]
    assert row.deep_ocr_status == DeepOCRStatus.COMPLETE.value
    payload = json.loads(row.payload_json or "{}")
    assert payload == {"vault_id": vault_id}
    assert FORBIDDEN_PAYLOAD_KEYS.isdisjoint(payload)
    assert MARKER not in row.payload_json
    assert "tenant-secret-lease.pdf" not in row.payload_json
    assert "tenant-sensitive failure detail" not in row.payload_json

    content_rows = []
    for candidate in rows:
        try:
            candidate_payload = json.loads(candidate.payload_json or "{}")
        except (TypeError, json.JSONDecodeError):
            candidate_payload = {}
        if not FORBIDDEN_PAYLOAD_KEYS.isdisjoint(candidate_payload) or MARKER in (candidate.payload_json or ""):
            content_rows.append(candidate)
    assert content_rows == []

    overlay_records = {}
    for path in local_cloud.rglob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("payload", {}).get("source") == "deep_ocr_pass2":
            overlay_records[data["overlay_id"]] = data

    assert len(overlay_records) == 1
    overlay = next(iter(overlay_records.values()))
    assert overlay["overlay_id"] == result["overlay_id"]
    semantic_dates = overlay["payload"]["semantic_dates"]
    assert len(semantic_dates) == result["pass2_result_count"]
    assert semantic_dates[0]["raw_text"] == "January 20, 2026"
    assert semantic_dates[0]["date"] == "2026-01-20"
    assert semantic_dates[0]["semantic_label"] == "deadline"
    assert MARKER in overlay["payload"]["text"]

    await engine.dispose()


@pytest.mark.anyio
async def test_deep_ocr_pass2_exception_logging_is_class_only(tmp_path, monkeypatch, caplog):
    """Pass-2 failures must not persist provider exception text or tracebacks."""
    engine, _ = await _install_pipeline_index_session(monkeypatch, tmp_path / "deep_ocr_pass2_log.db")
    doc_id = "docdeepocrlog1"
    user_id = "GUdeepocr1"
    vault_id = "vaultlogpass2"
    _install_intake_document(monkeypatch, doc_id)

    from app.services.semantic_context_engine import SemanticContextEngine

    sensitive_fragments = (
        "PASS2_PROVIDER_DETAIL",
        "C:/Users/tenant/private/pass2-lease.pdf",
        "PASS2_RAW_TOKEN",
        "PASS2_TENANT_CONTENT",
        "tenant-secret-lease.pdf",
    )
    sensitive_message = " ".join(sensitive_fragments)

    def raising_extract(_self, _raw_text, _doc_type):
        raise RuntimeError(sensitive_message)

    monkeypatch.setattr(SemanticContextEngine, "extract", raising_extract)

    processor = _registered_processor()
    payload = {"doc_id": doc_id, "user_id": user_id, "vault_id": vault_id}
    with caplog.at_level(logging.ERROR, logger="app.core.job_processor"):
        result = await processor.job_handlers["deep_ocr"](payload)

    await engine.dispose()

    assert result["status"] == DeepOCRStatus.FAILED.value
    _assert_class_only_failure_log(caplog, "Deep OCR Pass 2 failed", sensitive_fragments)


@pytest.mark.anyio
async def test_deep_ocr_overlay_exception_logging_is_class_only(tmp_path, monkeypatch, caplog):
    """Overlay failures must keep only class-only details and a correlation id."""
    engine, _ = await _install_pipeline_index_session(monkeypatch, tmp_path / "deep_ocr_overlay_log.db")
    doc_id = "docdeepocrlog2"
    user_id = "GUdeepocr1"
    vault_id = "vaultlogoverlay"
    _install_intake_document(monkeypatch, doc_id)

    from app.services.semantic_context_engine import SemanticContextEngine

    # stub-detector: ignore -- test double returns no semantic dates for the OCR path
    def no_semantic_dates(_self, _raw_text, _doc_type):
        return []

    monkeypatch.setattr(SemanticContextEngine, "extract", no_semantic_dates)

    import app.core.auto_refresh as auto_refresh_module

    async def fake_ensure_valid_token(_user_id, _db):
        return True, SimpleNamespace(access_token="synthetic-test-access-token"), "success"

    monkeypatch.setattr(auto_refresh_module, "ensure_valid_token", fake_ensure_valid_token)

    import app.services.storage as storage_module

    monkeypatch.setattr(storage_module, "get_provider", lambda *_args, **_kwargs: object())

    sensitive_fragments = (
        "OVERLAY_PROVIDER_DETAIL",
        "C:/Users/tenant/private/overlay-lease.pdf",
        "OVERLAY_RAW_TOKEN",
        "OVERLAY_TENANT_CONTENT",
        "tenant-secret-lease.pdf",
    )
    sensitive_message = " ".join(sensitive_fragments)

    class FailingOverlayManager:
        def __init__(self, *args):
            self.args = args

        async def create_overlay(self, _request):
            raise RuntimeError(sensitive_message)

    import app.services.unified_overlay_manager as overlay_module

    monkeypatch.setattr(overlay_module, "UnifiedOverlayManager", FailingOverlayManager)

    processor = _registered_processor()
    payload = {"doc_id": doc_id, "user_id": user_id, "vault_id": vault_id}
    with caplog.at_level(logging.ERROR, logger="app.core.job_processor"):
        result = await processor.job_handlers["deep_ocr"](payload)

    await engine.dispose()

    assert result["status"] == DeepOCRStatus.FAILED.value
    assert result["overlay_id"] is None
    assert "synthetic-test-access-token" not in caplog.text
    _assert_class_only_failure_log(caplog, "Deep OCR overlay creation failed", sensitive_fragments)

async def test_deep_ocr_failure_details_do_not_enter_completed_job_memory(tmp_path, monkeypatch):
    """Failure state remains available without retaining sensitive exception detail."""
    db_path = tmp_path / "deep_ocr_failure_memory.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(DocumentPipelineIndex.__table__.create)

    test_db_session = _make_test_db_session(engine)
    monkeypatch.setattr(job_processor, "get_db_session", test_db_session)

    doc_id = "docdeepocr0003"
    user_id = "GUdeepocr1"
    vault_id = "vaultdeepocr03"
    sensitive_detail = "SENSITIVE_PROVIDER_EXCEPTION_DETAIL_2CF11B5A"
    extraction = SimpleNamespace(
        full_text=f"Hearing date: January 20, 2026. {MARKER}",
        doc_type=SimpleNamespace(value="court_summons"),
    )
    intake_doc = SimpleNamespace(
        id=doc_id,
        filename="tenant-secret-notice.pdf",
        extraction=extraction,
        storage_provider="google_drive",
        storage_path="tenant-controlled-storage/notice.txt",
    )

    class FakeIntakeEngine:
        def get_document(self, requested_doc_id):
            return intake_doc if requested_doc_id == doc_id else None

    import app.core.auto_refresh as auto_refresh_module
    import app.services.document_intake as intake_module

    monkeypatch.setattr(intake_module, "get_intake_engine", lambda: FakeIntakeEngine())

    async def fail_token_refresh(_user_id, _db):
        raise RuntimeError(f"provider credential or path detail: {sensitive_detail}")

    monkeypatch.setattr(auto_refresh_module, "ensure_valid_token", fail_token_refresh)

    processor = job_processor.JobProcessor(max_workers=1)
    job_processor.register_default_handlers(processor)
    monkeypatch.setattr(job_processor.JobProcessor, "_send_job_notification", lambda *_args: None)
    job = job_processor.Job(
        id="jobdeepocr0003",
        type="deep_ocr",
        payload={"doc_id": doc_id, "user_id": user_id, "vault_id": vault_id},
        user_id=user_id,
    )

    await asyncio.to_thread(processor._process_job, job)

    assert job.status is job_processor.JobStatus.COMPLETED
    result = job.result or {}
    assert result["status"] == DeepOCRStatus.FAILED.value
    assert result["error"] == "overlay_write_failed"
    assert result["pass2_result_count"] == 1
    assert result["overlay_id"] is None
    assert "pass2_results" not in result

    job_status = processor.get_job_status(job.id)
    user_jobs = processor.get_user_jobs(user_id)
    assert job_status is not None
    assert len(user_jobs) == 1
    for serialized_view in (processor.completed_jobs[job.id].to_dict(), job_status, user_jobs[0]):
        serialized = json.dumps(serialized_view, sort_keys=True)
        assert sensitive_detail not in serialized
        assert MARKER not in serialized
        assert "January 20, 2026" not in serialized

    await engine.dispose()


def test_deep_ocr_payload_sanitizer_keeps_only_vault_link():
    """The runtime writer cannot smuggle analysis or filename metadata downstream."""
    scrubbed = job_processor.sanitize_deep_ocr_payload(
        {
            "vault_id": "vault-from-row",
            "filename": "secret-name.pdf",
            "full_text": MARKER,
            "pass2_results": [{"raw_text": MARKER}],
            "intelligence_result": {"summary": MARKER},
        }
    )
    assert scrubbed == {"vault_id": "vault-from-row"}
    assert job_processor.sanitize_deep_ocr_payload({}, vault_id="vault-from-job") == {"vault_id": "vault-from-job"}
    assert job_processor.sanitize_deep_ocr_payload({}) == {}


@pytest.mark.anyio
async def test_reprocess_sanitizes_legacy_payload_before_requeue(monkeypatch):
    """The manual reprocess path cannot reintroduce legacy payload metadata."""
    dc_router = importlib.import_module("app.modules.document_center.router")

    doc_id = "docdeepocr0002"
    user_id = "GUdeepocr1"
    vault_id = "vaultreproc01"
    row = SimpleNamespace(
        doc_id=doc_id,
        deep_ocr_status=DeepOCRStatus.FAILED.value,
        payload_json=json.dumps(
            {
                "vault_id": vault_id,
                "filename": "secret.pdf",
                "pass2_results": [{"raw_text": MARKER}],
                "pass2_error": "sensitive failure",
                "reprocess_requested_at": "legacy",
            }
        ),
        updated_at=None,
    )

    monkeypatch.setattr(dc_router, "_auth", lambda _request: user_id)

    async def fake_get_pipeline_row(requested_user_id, requested_vault_id):
        assert (requested_user_id, requested_vault_id) == (user_id, vault_id)
        return row

    monkeypatch.setattr(dc_router, "_get_pipeline_row", fake_get_pipeline_row)

    expected_vault_id = vault_id

    class FakeVaultService:
        async def get_document(self, owner_user_id=None, vault_id=None, **_kwargs):
            assert owner_user_id == user_id
            assert vault_id == expected_vault_id
            return SimpleNamespace(user_id=user_id)

    import app.services.vault_upload_service as vault_upload_module

    monkeypatch.setattr(vault_upload_module, "get_vault_service", lambda: FakeVaultService())

    class FakeDb:
        async def merge(self, obj):
            return obj

        # stub-detector: ignore -- fake DB commit is intentionally a no-op
        async def commit(self):
            return

    @asynccontextmanager
    async def fake_db_session():
        yield FakeDb()

    import app.core.database as database_module

    monkeypatch.setattr(database_module, "get_db_session", fake_db_session)

    submitted = {}

    def fake_submit_deep_ocr_job(**kwargs):
        submitted.update(kwargs)
        return "jobdeepocr0002"

    monkeypatch.setattr(job_processor, "submit_deep_ocr_job", fake_submit_deep_ocr_job)

    response = await dc_router.dc_reprocess_deep_ocr(vault_id, SimpleNamespace())

    assert response.status_code == 200
    assert json.loads(row.payload_json) == {"vault_id": vault_id}
    assert MARKER not in row.payload_json
    assert submitted["doc_id"] == doc_id
    assert submitted["vault_id"] == vault_id


def test_cleanup_migration_scrubs_deep_ocr_rows_only():
    """The explicit cleanup migration removes legacy analysis payloads in scope."""
    migration_path = Path(__file__).parents[1] / "alembic" / "versions" / "20261212_scrub_deep_ocr_payloads.py"
    spec = importlib.util.spec_from_file_location("scrub_deep_ocr_payloads", migration_path)
    migration = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE document_pipeline_index ("
                "id INTEGER PRIMARY KEY, payload_json TEXT, deep_ocr_status VARCHAR(20))"
            )
        )
        seed_rows = [
            (
                1,
                json.dumps(
                    {
                        "vault_id": "vault1",
                        "pass2_results": [{"raw_text": MARKER}],
                        "filename": "secret.pdf",
                        "full_text": MARKER,
                    }
                ),
                "complete",
            ),
            (
                2,
                json.dumps(
                    {
                        "filename": "pipeline.pdf",
                        "full_text": "separate pipeline payload",
                        "intelligence_result": {"summary": "separate teardown scope"},
                    }
                ),
                "pending",
            ),
            (3, "{malformed potentially sensitive json", "failed"),
            (4, json.dumps({"vault_id": "vault4", "queued_at": "legacy", "mime_type": "text/plain"}), "pending"),
            (5, json.dumps({"filename": "legacy.pdf", "urgency": "high", "full_text": MARKER}), "pending"),
        ]
        conn.execute(
            sa.text("INSERT INTO document_pipeline_index (id, payload_json, deep_ocr_status) VALUES (:id, :p, :s)"),
            [{"id": row_id, "p": payload, "s": status} for row_id, payload, status in seed_rows],
        )
        conn.commit()

        context = MigrationContext.configure(conn)
        with Operations.context(context):
            migration.upgrade()
        conn.commit()

        rows = {
            row.id: json.loads(row.payload_json)
            for row in conn.execute(sa.text("SELECT * FROM document_pipeline_index ORDER BY id"))
        }

    assert rows[1] == {"vault_id": "vault1"}
    assert rows[2]["full_text"] == "separate pipeline payload"
    assert rows[3] == {}
    assert rows[4] == {"vault_id": "vault4"}
    assert rows[5] == {}
