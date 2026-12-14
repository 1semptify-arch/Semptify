"""Regression proof for the Deep OCR zero-possession boundary.

The live handler test uses the real registered ``deep_ocr`` job handler and a
real SQLite database, but substitutes a minimal in-memory intake document so
this test does not exercise the legacy intake disk cache (a separate teardown
path). The privacy boundary under test is PostgreSQL/SQLite persistence:
pass-2 analysis may be returned transiently or written to the tenant overlay,
never stored in ``document_pipeline_index``.
"""

import asyncio
import importlib.util
import json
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


@pytest.mark.anyio
async def test_live_deep_ocr_job_persists_no_analysis_payload(tmp_path, monkeypatch):
    """Run the real deep_ocr handler against a real DB and inspect the row.

    The row begins poisoned with legacy server-side content. A correct handler
    must both avoid adding new pass2 analysis and scrub the operational payload
    down to the vault link while still returning pass2 results transiently to
    the job caller.
    """
    db_path = tmp_path / "deep_ocr_zero_possession.db"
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

    # Route the cloud-provider overlay write into the dev local-disk provider,
    # which plays the role of tenant-owned storage in god-mode tests.
    local_cloud = tmp_path / "local_cloud"
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(local_cloud))

    import app.core.auto_refresh as auto_refresh_module
    from app.services.storage.local_disk import DEV_TOKEN

    async def fake_ensure_valid_token(_user_id, _db):
        return True, SimpleNamespace(access_token=DEV_TOKEN), "success"

    monkeypatch.setattr(auto_refresh_module, "ensure_valid_token", fake_ensure_valid_token)

    processor = job_processor.JobProcessor(max_workers=1)
    job_processor.register_default_handlers(processor)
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
    assert result["status"] == DeepOCRStatus.COMPLETE.value
    assert result["pass2_results"], "pass-2 output should remain available transiently to the job caller"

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
    assert overlay["payload"]["semantic_dates"] == result["pass2_results"]
    assert MARKER in overlay["payload"]["text"]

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
