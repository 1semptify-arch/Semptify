"""Regression coverage for the export_import zero-possession quarantine."""

import importlib
import inspect
import io
import json
import tempfile
import zipfile
from types import SimpleNamespace

import pytest
import starlette.formparsers
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.data_export_import import DataExportImportManager, ExportImportQuarantinedError

export_import_router = importlib.import_module("app.modules.export_import.router")
vault_router = importlib.import_module("app.modules.vault.router")
core_export_import = importlib.import_module("app.core.data_export_import")


def _fake_user():
    return SimpleNamespace(user_id="GUtest1234", provider="google_drive", access_token="token")


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(export_import_router.router, prefix="/api/export-import")
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/export-import/export/request"),
        ("POST", "/api/export-import/export/export_test/process"),
        ("GET", "/api/export-import/export/export_test"),
        ("GET", "/api/export-import/export/export_test/download"),
        ("GET", "/api/export-import/exports"),
        ("DELETE", "/api/export-import/export/export_test"),
        ("POST", "/api/export-import/import/prepare"),
        ("POST", "/api/export-import/import/upload/import_test"),
        ("POST", "/api/export-import/import/import_test/process"),
        ("GET", "/api/export-import/export/statistics"),
        ("POST", "/api/export-import/cleanup"),
    ],
)
def test_legacy_export_import_job_endpoints_fail_closed(client, method, path):
    response = client.request(method, path)

    assert response.status_code == 410
    detail = response.json()["detail"]
    assert detail["error"] == "legacy_export_import_quarantined"
    assert detail["canonical_document_export"] == "/api/vault/export"
    assert detail["server_side_artifacts"] is False
    assert detail["import_supported"] is False


def test_import_upload_returns_gone_without_parsing_multipart_body(client, monkeypatch):
    async def fail_if_multipart_is_parsed(self):
        raise AssertionError("multipart body was parsed despite quarantine")

    monkeypatch.setattr(starlette.formparsers.MultiPartParser, "parse", fail_if_multipart_is_parsed)

    response = client.post(
        "/api/export-import/import/upload/import_test",
        files={"file": ("secret-tenant-file.pdf", b"tenant bytes must not be read", "application/pdf")},
    )

    assert response.status_code == 410
    assert response.json()["detail"]["error"] == "legacy_export_import_quarantined"


def test_supported_formats_is_truthful_about_quarantine(client):
    response = client.get("/api/export-import/supported-formats")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "quarantined"
    assert data["export_formats"] == []
    assert data["import_formats"] == []
    assert data["server_side_export_artifacts"] is False
    assert data["server_side_import_storage"] is False
    assert data["export_retention_days"] == 0
    assert data["canonical_document_export"] == "/api/vault/export"


def test_manager_is_fail_closed_and_keeps_no_export_import_jobs():
    manager = DataExportImportManager()

    with pytest.raises(ExportImportQuarantinedError, match="quarantined"):
        manager.create_export_request("GUtest1234", "documents_only", "json")
    with pytest.raises(ExportImportQuarantinedError, match="quarantined"):
        manager.create_import_request("GUtest1234", "documents", "json")
    with pytest.raises(ExportImportQuarantinedError, match="quarantined"):
        manager.cleanup_expired_exports()

    stats = manager.get_statistics()
    assert stats["quarantined"] is True
    assert stats["active_exports"] == 0
    assert stats["active_imports"] == 0
    assert stats["server_side_export_artifacts"] is False
    assert stats["server_side_import_storage"] is False


@pytest.mark.asyncio
async def test_manager_process_export_is_fail_closed():
    manager = DataExportImportManager()

    with pytest.raises(ExportImportQuarantinedError, match="quarantined"):
        await manager.process_export_request("export_test")


def test_quarantined_code_has_no_server_artifact_or_legacy_record_read_paths():
    core_source = inspect.getsource(core_export_import)
    router_source = inspect.getsource(export_import_router)

    for forbidden in ("tempfile.mkdtemp", "FileResponse", "os.remove"):
        assert forbidden not in core_source
        assert forbidden not in router_source

    assert "_export_user_profile" not in core_source
    assert "_export_audit_log" not in core_source
    assert "get_audit_logger" not in core_source
    assert "select(UserModel)" not in core_source


@pytest.mark.asyncio
async def test_canonical_vault_export_streams_tenant_vault_zip_without_server_tempfile(monkeypatch):
    vault_doc = SimpleNamespace(
        vault_id="doc_valid123",
        filename="ordinary.txt",
        safe_filename="ordinary.txt",
        storage_path="Semptify5.0/Vault/documents/doc_valid.txt",
        mime_type="text/plain",
        uploaded_at="2026-01-01T00:00:00+00:00",
        file_size=len(b"document data"),
        document_type="letter",
    )

    class FakeVaultService:
        async def get_user_documents(self, user_id, access_token=None):
            assert user_id == "GUtest1234"
            assert access_token == "token"
            return [vault_doc]

        async def get_document_content(self, user_id, vault_id, access_token=None):
            assert (user_id, vault_id, access_token) == ("GUtest1234", "doc_valid123", "token")
            return b"document data"

    def fail_on_server_tempfile(*args, **kwargs):
        raise AssertionError("canonical vault export created a server temporary directory")

    monkeypatch.setattr(vault_router, "HAS_VAULT_SERVICE", True)
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(tempfile, "mkdtemp", fail_on_server_tempfile)

    response = await vault_router.export_vault_zip(user=_fake_user(), settings=SimpleNamespace(), db=object())

    assert response.status_code == 200
    assert response.media_type == "application/zip"
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)

    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as zf:
        assert zf.read("ordinary.txt") == b"document data"
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    assert manifest["total_documents"] == 1
    assert manifest["included"] == 1
    assert manifest["failed"] == 0
    assert manifest["documents"][0]["document_id"] == "doc_valid123"
