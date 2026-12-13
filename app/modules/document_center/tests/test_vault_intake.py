"""Vault-first production intake regression tests.

These tests pin the privacy boundary for the replacement of the legacy
``/api/intake`` upload routes: bytes may be analyzed in memory, but no
``data/intake`` working copies, ``documents.json`` records, or pipeline-index
rows are created on the production path.
"""

import asyncio
import io
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "vault-intake-test-secret")

LEASE_TEXT = (
    "LEASE AGREEMENT\n\n"
    "This lease is entered into on January 15, 2026 between landlord "
    "John Smith and tenant Jane Doe for the property at 123 Main Street.\n"
    "Monthly rent: $950.00 due on the first of each month.\n"
    "Security deposit: $950.00.\n"
)


def test_mvp_mount_gate_excludes_legacy_intake_and_keeps_dc_intake():
    """render_mvp mounts the vault-first replacement, not the disk-backed router."""
    import app.core.product_manifest as product_manifest

    product_manifest._MVP_ALLOWED_MODULES = None
    try:
        allowed = product_manifest.get_mvp_allowed_modules()
    finally:
        product_manifest._MVP_ALLOWED_MODULES = None

    assert "app.modules.intake.router" not in allowed
    assert "app.modules.document_center.intake_router" in allowed


def test_legacy_engine_fails_closed_in_render_mvp(tmp_path, monkeypatch):
    """A stray production caller cannot silently recreate data/intake."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    from app.services.document_intake import DocumentIntakeEngine

    with pytest.raises(RuntimeError, match="disabled for DEPLOY_TARGET=render_mvp"):
        DocumentIntakeEngine()
    assert not (tmp_path / "data" / "intake").exists()


def test_register_tiers_mvp_filter_never_loads_legacy_intake(monkeypatch):
    """The MVP router filter excludes legacy intake before module import/mounting."""
    from fastapi import APIRouter, FastAPI

    import app.core.product_manifest as product_manifest
    from app.core.product_manifest import ProductTier

    loaded = []

    def fake_load_router(entry):
        loaded.append(entry.module_path)
        return APIRouter()

    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")
    monkeypatch.setattr(product_manifest, "_load_router", fake_load_router)
    product_manifest.register_tiers(FastAPI(), ProductTier.CORE)

    assert "app.modules.document_center.intake_router" in loaded
    assert "app.modules.intake.router" not in loaded


def test_production_browser_surfaces_do_not_call_legacy_intake():
    """No template/static caller can silently reintroduce /api/intake/."""
    root = Path(__file__).resolve().parents[4]
    scanned = []
    for folder in (root / "static" / "js", root / "app" / "templates"):
        for path in folder.rglob("*"):
            if path.suffix.lower() not in {".js", ".html"}:
                continue
            scanned.append(path)
            assert "/api/intake/" not in path.read_text(encoding="utf-8", errors="ignore"), (
                f"legacy intake route still referenced by {path.relative_to(root)}"
            )
    assert scanned, "test must actually scan production browser surfaces"


def test_legacy_intake_contract_language_is_not_canonical_ssot():
    """Legacy intake contracts must not keep claiming to be the production SSOT."""
    root = Path(__file__).resolve().parents[4]
    text = (root / "app" / "modules" / "intake" / "register.py").read_text(encoding="utf-8")
    assert "LEGACY non-MVP upload-and-process endpoint" in text
    assert "disk-backed" in text
    assert "CANONICAL" not in text
    assert "(SSOT)" not in text


def test_vault_intake_analysis_is_descriptive_and_diskless(tmp_path, monkeypatch):
    """Pass 1 analysis produces useful overlay data with no data/intake directory."""
    monkeypatch.chdir(tmp_path)

    from app.modules.document_center.public import DESCRIPTIVE_ALLOWLIST
    from app.modules.document_center.vault_intake import analyze_vault_intake_bytes

    analysis = asyncio.run(
        analyze_vault_intake_bytes(LEASE_TEXT.encode(), "text/plain", "lease.txt")
    )

    assert analysis.extraction.doc_type.value == "lease"
    assert analysis.extraction.word_count > 0
    assert analysis.extraction.amounts
    assert set(analysis.descriptive_payload.keys()) <= set(DESCRIPTIVE_ALLOWLIST)
    assert analysis.descriptive_payload["document_type"] == "lease"
    assert analysis.descriptive_payload["extraction_method"] == "vault_intake_pass1"
    assert "issues" not in analysis.descriptive_payload
    assert not (tmp_path / "data" / "intake").exists()


def test_vault_intake_placeholder_detection_is_precise():
    """Extractor failure placeholders fail honestly without rejecting bracketed user text."""
    from app.modules.document_center.vault_intake import _unusable_extraction_text

    assert _unusable_extraction_text("[PDF: scan.pdf - 3 pages, extraction method: none]")
    assert _unusable_extraction_text("[Image: scan.png - OCR not available or failed]")
    assert not _unusable_extraction_text("[keep this bracketed note as text]")


def test_vault_intake_routes_and_contract_registered():
    """The replacement API and its FunctionGroupContract exist."""
    import app.modules.document_center.register  # noqa: F401 — triggers registration
    from app.core.module_contracts import contract_registry
    from app.modules.document_center.intake_router import router

    paths = {route.path for route in router.routes}
    assert "/upload/auto" in paths
    assert "/process/vault/{vault_id}" in paths
    contract = contract_registry.get("document_center", "dc_vault_intake")
    assert contract is not None
    assert [stage.id for stage in contract.stages] == ["upload_file", "read_document", "check_record"]
    assert contract.stages[0].ui_component == "pages/intake_upload_guide.html"


def test_upload_auto_preserves_response_shape_without_server_disk(tmp_path, monkeypatch):
    """Direct endpoint exercise: upload succeeds, overlays are written, no intake disk state appears."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    from fastapi import UploadFile
    from starlette.datastructures import Headers

    import app.modules.document_center.intake_router as intake_router
    import app.services.vault_upload_service as vault_upload_service

    calls = {"upload": None, "processed": None, "events": []}

    class FakeVaultService:
        async def upload(self, **kwargs):
            calls["upload"] = kwargs
            return SimpleNamespace(vault_id="doc_vault_intake_test")

        async def mark_processed(self, **kwargs):
            calls["processed"] = kwargs
            return SimpleNamespace(vault_id=kwargs["vault_id"])

    async def fake_publish(event_type, data, user_id=None):
        calls["events"].append((event_type, data, user_id))

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(intake_router.event_bus, "publish", fake_publish)

    upload = UploadFile(
        io.BytesIO(LEASE_TEXT.encode()),
        filename="lease.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    user = SimpleNamespace(user_id="user1", access_token="token", provider="local")

    response = asyncio.run(
        intake_router.upload_and_process_vault_document(
            file=upload,
            user_id="client-supplied-ignored",
            username="tenant",
            access_token="token",
            storage_provider="local",
            document_type=None,
            description=None,
            tags=None,
            urgency="normal",
            user=user,
            db=object(),
        )
    )

    assert response.vault_id == "doc_vault_intake_test"
    assert response.id == "doc_vault_intake_test"
    assert response.status == "complete"
    assert response.doc_type == "lease"
    assert response.issues_found >= 0
    assert response.extracted_data["amounts"] >= 1
    assert response.timeline_events == 0

    assert calls["upload"]["user_id"] == "user1"
    assert calls["upload"]["content"] == LEASE_TEXT.encode()
    assert calls["processed"]["owner_user_id"] == "user1"
    assert calls["processed"]["vault_id"] == "doc_vault_intake_test"
    assert calls["processed"]["extracted_data"]["document_type"] == "lease"
    assert "text" in calls["processed"]["extracted_data"]
    assert calls["events"], "processing completion event should still be published"
    assert "filename" not in calls["events"][0][1]

    assert not (tmp_path / "data" / "intake").exists()
    assert not (tmp_path / "data" / "intake" / "documents.json").exists()


def test_upload_auto_real_vault_service_persists_extraction_overlay(tmp_path, monkeypatch):
    """Owner-first intake reaches the real vault.db and overlay write path."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")
    cloud_root = tmp_path / "tenant_cloud"
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(cloud_root))

    from fastapi import UploadFile
    from starlette.datastructures import Headers

    import app.modules.document_center.intake_router as intake_router
    import app.services.vault_upload_service as vault_upload_service
    from app.core.vault_paths import VAULT_DB_FILE, VAULT_OVERLAY_DOCUMENTS
    from app.services.storage.local_disk import DEV_TOKEN

    service = vault_upload_service.VaultUploadService()
    service._local_dir = cloud_root
    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: service)

    published = []

    async def fake_publish(event_type, data, user_id=None, **kwargs):
        published.append((event_type, data, user_id, kwargs))

    monkeypatch.setattr(intake_router.event_bus, "publish", fake_publish)

    upload = UploadFile(
        io.BytesIO(LEASE_TEXT.encode()),
        filename="lease.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    user = SimpleNamespace(user_id="user1", access_token=DEV_TOKEN, provider="local")

    response = asyncio.run(
        intake_router.upload_and_process_vault_document(
            file=upload,
            user_id=None,
            username="tenant",
            access_token=DEV_TOKEN,
            storage_provider="local",
            document_type=None,
            description=None,
            tags=None,
            urgency="normal",
            user=user,
            db=object(),
        )
    )

    assert response.status == "complete"
    assert response.doc_type == "lease"

    db_path = cloud_root / Path(VAULT_DB_FILE)
    assert db_path.exists()
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT processed FROM documents WHERE id = ?",
            (response.vault_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == 1

    overlay_dir = cloud_root / Path(VAULT_OVERLAY_DOCUMENTS)
    extraction_overlays = []
    for path in overlay_dir.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("payload", {}).get("extraction_method") == "vault_intake_pass1":
            extraction_overlays.append(data)

    assert len(extraction_overlays) == 1
    overlay = extraction_overlays[0]
    assert overlay["created_by"] == "user1"
    assert overlay["payload"]["document_type"] == "lease"
    assert "January 15, 2026" in overlay["payload"]["text"]
    assert published
    assert not (tmp_path / "data" / "intake").exists()


def test_process_vault_preserves_response_shape_without_server_disk(tmp_path, monkeypatch):
    """Process-now reads vault bytes transiently and never creates an intake record."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    import app.modules.document_center.intake_router as intake_router
    import app.services.vault_upload_service as vault_upload_service

    calls = {"processed": None, "events": []}
    doc = SimpleNamespace(
        vault_id="doc_existing",
        user_id="user1",
        filename="lease.txt",
        safe_filename="doc_existing.txt",
        mime_type="text/plain",
        storage_provider="local",
    )

    class FakeVaultService:
        async def get_document(self, owner_user_id=None, vault_id=None, **_kwargs):
            assert owner_user_id == "user1"
            return doc if vault_id == "doc_existing" else None

        async def get_document_content(self, owner_user_id=None, vault_id=None, access_token=None, **_kwargs):
            assert owner_user_id == "user1"
            assert vault_id == "doc_existing"
            return LEASE_TEXT.encode()

        async def mark_processed(self, **kwargs):
            calls["processed"] = kwargs
            return doc

    async def fake_publish(event_type, data, user_id=None):
        calls["events"].append((event_type, data, user_id))

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(intake_router.event_bus, "publish", fake_publish)

    user = SimpleNamespace(user_id="user1", access_token="token", provider="local")
    response = asyncio.run(
        intake_router.process_existing_vault_document(
            vault_id="doc_existing",
            user=user,
            db=object(),
        )
    )

    assert response.vault_id == "doc_existing"
    assert response.status == "complete"
    assert response.doc_type == "lease"
    assert response.extracted_data["summary"]
    assert calls["processed"]["owner_user_id"] == "user1"
    assert calls["processed"]["extracted_data"]["document_type"] == "lease"
    assert calls["events"]
    assert not (tmp_path / "data" / "intake").exists()


def test_upload_extraction_failure_keeps_vault_document_without_false_success(tmp_path, monkeypatch):
    """If bytes cannot be read, upload still returns the vault id with an honest error status."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    from fastapi import UploadFile
    from starlette.datastructures import Headers

    import app.modules.document_center.intake_router as intake_router
    import app.services.vault_upload_service as vault_upload_service
    from app.modules.document_center.vault_intake import VaultIntakeExtractionError

    calls = {"processed": None, "events": []}

    class FakeVaultService:
        async def upload(self, **kwargs):
            return SimpleNamespace(vault_id="doc_unreadable")

        async def mark_processed(self, **kwargs):
            calls["processed"] = kwargs
            return SimpleNamespace(vault_id=kwargs["vault_id"])

    async def fail_analysis(content, mime_type, filename):
        raise VaultIntakeExtractionError("unsupported")

    async def fake_publish(event_type, data, user_id=None):
        calls["events"].append((event_type, data, user_id))

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(intake_router, "analyze_vault_intake_bytes", fail_analysis)
    monkeypatch.setattr(intake_router.event_bus, "publish", fake_publish)

    upload = UploadFile(
        io.BytesIO(b"unreadable"),
        filename="scan.png",
        headers=Headers({"content-type": "image/png"}),
    )
    user = SimpleNamespace(user_id="user1", access_token="token", provider="local")
    response = asyncio.run(
        intake_router.upload_and_process_vault_document(
            file=upload,
            user_id=None,
            username="tenant",
            access_token="token",
            storage_provider="local",
            document_type=None,
            description=None,
            tags=None,
            urgency="normal",
            user=user,
            db=object(),
        )
    )

    assert response.vault_id == "doc_unreadable"
    assert response.status == "error"
    assert response.doc_type == "unknown"
    assert "stored in your vault" in response.message
    assert calls["processed"] is None
    assert calls["events"] == []
    assert not (tmp_path / "data" / "intake").exists()


def test_process_vault_rejects_other_users_document(monkeypatch):
    """The process-now path is owner-scoped before any bytes are downloaded."""
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    from fastapi import HTTPException

    import app.modules.document_center.intake_router as intake_router
    import app.services.vault_upload_service as vault_upload_service

    doc = SimpleNamespace(
        vault_id="doc_other_user",
        user_id="owner",
        filename="lease.txt",
        safe_filename="doc_other_user.txt",
        mime_type="text/plain",
        storage_provider="local",
    )

    class FakeVaultService:
        async def get_document(self, owner_user_id=None, vault_id=None, **_kwargs):
            assert owner_user_id == "intruder"
            assert vault_id == "doc_other_user"
            return doc

        async def get_document_content(self, owner_user_id=None, vault_id=None, access_token=None, **_kwargs):
            raise AssertionError("must not download bytes for another user's document")

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    user = SimpleNamespace(user_id="intruder", access_token="token", provider="local")

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            intake_router.process_existing_vault_document(
                vault_id="doc_other_user",
                user=user,
                db=object(),
            )
        )
    assert excinfo.value.status_code == 404


def test_process_vault_extraction_failure_is_structured_422(monkeypatch):
    """Unreadable existing vault bytes fail honestly instead of pretending to process."""
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    from fastapi import HTTPException

    import app.modules.document_center.intake_router as intake_router
    import app.services.vault_upload_service as vault_upload_service
    from app.modules.document_center.vault_intake import VaultIntakeExtractionError

    doc = SimpleNamespace(
        vault_id="doc_bad_scan",
        user_id="user1",
        filename="scan.png",
        safe_filename="doc_bad_scan.png",
        mime_type="image/png",
        storage_provider="local",
    )

    class FakeVaultService:
        async def get_document(self, owner_user_id=None, vault_id=None, **_kwargs):
            assert owner_user_id == "user1"
            assert vault_id == "doc_bad_scan"
            return doc

        async def get_document_content(self, owner_user_id=None, vault_id=None, access_token=None, **_kwargs):
            assert owner_user_id == "user1"
            assert vault_id == "doc_bad_scan"
            return b"image-bytes"

    async def fail_analysis(content, mime_type, filename):
        raise VaultIntakeExtractionError("ocr unavailable")

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(intake_router, "analyze_vault_intake_bytes", fail_analysis)
    user = SimpleNamespace(user_id="user1", access_token="token", provider="local")

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            intake_router.process_existing_vault_document(
                vault_id="doc_bad_scan",
                user=user,
                db=object(),
            )
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["error"] == "text_extraction_unavailable"


def test_cloud_provider_without_token_returns_reconnect_payload(monkeypatch):
    """Token resolution preserves the legacy tolerant reconnect behavior."""
    import app.modules.document_center.intake_router as intake_router

    async def no_valid_token(user_id, db):
        return False, None, None

    monkeypatch.setattr(intake_router, "ensure_valid_token", no_valid_token)
    user = SimpleNamespace(user_id="user1", access_token=None, provider="google_drive")

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(intake_router._resolve_storage_access(user, object(), "auto", "auto"))
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail["error"] == "reconnect_required"
    assert excinfo.value.detail["redirect_url"] == "/storage/reconnect"
