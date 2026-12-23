"""Regression coverage for the vault-first document upload API surface."""

import asyncio
from pathlib import Path

import httpx

import semptify_sdk
from app.modules.document_center.intake_router import router as dc_intake_router
from app.modules.documents.router import router as documents_router
from app.modules.health.router import api_summary, system_dashboard
from app.modules.vault.router import router as vault_router
from sdk import documents as modular_documents
from sdk.documents import DocumentClient as ModularDocumentClient

REPO_ROOT = Path(__file__).resolve().parents[1]


def _has_route(router, path: str, method: str) -> bool:
    return any(route.path == path and method in (route.methods or set()) for route in router.routes)


def _mounted_suffix(full_path: str, prefix: str) -> str:
    assert full_path.startswith(prefix)
    return full_path.removeprefix(prefix) or "/"


def _vault_upload_payload(filename: str) -> dict:
    return {
        "id": "vault123",
        "filename": f"stored-{filename}",
        "original_filename": filename,
        "file_size": 123,
        "mime_type": "text/plain",
        "sha256_hash": "abc123",
        "uploaded_at": "2026-12-12T12:00:00+00:00",
        "document_type": "lease",
        "storage_provider": "local",
        "storage_path": "Semptify5.0/vault/documents/stored-notice.txt",
    }


def _intake_payload(filename: str) -> dict:
    return {
        "id": "vault123",
        "filename": filename,
        "status": "complete",
        "doc_type": "notice",
        "message": "Document stored in your vault and read.",
        "vault_id": "vault123",
        "overlay_record_ids": [],
        "extracted_data": {"dates": 2, "parties": 1, "amounts": 1},
        "segments": [],
        "timeline_events": 0,
        "issues_found": 1,
    }


def _process_payload() -> dict:
    return {
        "id": "pipeline123",
        "vault_id": "vault123",
        "status": "classified",
        "doc_type": "notice",
        "message": "processed",
    }


def _mock_handler(seen: list[tuple[str, str]], filename: str):
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == modular_documents.VAULT_UPLOAD_PATH:
            return httpx.Response(201, json=_vault_upload_payload(filename))
        if request.method == "POST" and request.url.path == modular_documents.DC_INTAKE_UPLOAD_AUTO_PATH:
            return httpx.Response(200, json=_intake_payload(filename))
        if request.method == "POST" and request.url.path == modular_documents.DOCUMENTS_PROCESS_PATH:
            return httpx.Response(200, json=_process_payload())
        if request.method == "GET" and request.url.path == modular_documents.DOCUMENTS_LIST_PATH:
            return httpx.Response(200, json=[_vault_upload_payload(filename)])
        return httpx.Response(500, json={"detail": f"unexpected {request.method} {request.url.path}"})

    return handle


def _attach_mock_transport(client, handler) -> None:
    transport = httpx.MockTransport(handler)
    client.client = httpx.Client(transport=transport, base_url="http://testserver")


def test_live_routers_expose_the_vault_first_surface():
    assert not _has_route(documents_router, "/api/documents/upload", "POST")
    assert not _has_route(documents_router, "/api/documents/upload/simple", "POST")
    assert _has_route(documents_router, modular_documents.DOCUMENTS_PROCESS_PATH, "POST")
    assert _has_route(documents_router, modular_documents.DOCUMENTS_LIST_PATH, "GET")
    assert _has_route(documents_router, "/api/documents/{doc_id}/intelligence", "GET")

    intake_suffix = _mounted_suffix(modular_documents.DC_INTAKE_UPLOAD_AUTO_PATH, "/api/dc/intake")
    reprocess_suffix = _mounted_suffix("/api/dc/intake/process/vault/{vault_id}", "/api/dc/intake")
    vault_suffix = _mounted_suffix(modular_documents.VAULT_UPLOAD_PATH, "/api/vault")
    assert _has_route(dc_intake_router, intake_suffix, "POST")
    assert _has_route(dc_intake_router, reprocess_suffix, "POST")
    assert _has_route(vault_router, vault_suffix, "POST")


def test_vault_first_contracts_cover_the_advertised_surface():
    import app.modules.document_center.register  # noqa: F401
    import app.modules.documents.register  # noqa: F401
    from app.core.module_contracts import contract_registry

    dc_contract = contract_registry.get("document_center", "dc_vault_intake")
    documents_contract = contract_registry.get("documents", "documents_process")

    assert dc_contract is not None
    assert documents_contract is not None
    for output in ("id", "vault_id", "filename", "status", "doc_type", "extracted_data", "issues_found"):
        assert output in dc_contract.outputs
    assert "vault_id" in documents_contract.inputs
    assert "server-side files" in documents_contract.description


def test_sdk_implementations_share_vault_first_path_constants():
    assert semptify_sdk.VAULT_UPLOAD_PATH == modular_documents.VAULT_UPLOAD_PATH
    assert semptify_sdk.DC_INTAKE_UPLOAD_AUTO_PATH == modular_documents.DC_INTAKE_UPLOAD_AUTO_PATH
    assert semptify_sdk.DOCUMENTS_PROCESS_PATH == modular_documents.DOCUMENTS_PROCESS_PATH
    assert semptify_sdk.DOCUMENTS_LIST_PATH == modular_documents.DOCUMENTS_LIST_PATH


def test_modular_sdk_uses_live_upload_process_and_list_paths(tmp_path):
    source = tmp_path / "notice.txt"
    source.write_text("notice text", encoding="utf-8")
    seen: list[tuple[str, str]] = []
    client = ModularDocumentClient(base_url="http://testserver")
    _attach_mock_transport(client, _mock_handler(seen, source.name))

    uploaded = client.upload(source, document_type="lease", description="lease", tags=["housing"])
    intake = client.intake_upload(source)
    processed = client.process_vault_document("vault123")
    listed = client.list_documents(document_type="lease", limit=1)

    assert uploaded.id == "vault123"
    assert uploaded.original_filename == source.name
    assert uploaded.uploaded_at is not None
    assert uploaded.sha256_hash == "abc123"
    assert uploaded.tags == ["housing"]
    assert intake.vault_id == "vault123"
    assert intake.document_type == "notice"
    assert intake.extracted_data == {"dates": 2, "parties": 1, "amounts": 1}
    assert intake.issues_found == 1
    assert processed["id"] == "pipeline123"
    assert len(listed) == 1
    assert [path for _, path in seen] == [
        modular_documents.VAULT_UPLOAD_PATH,
        modular_documents.DC_INTAKE_UPLOAD_AUTO_PATH,
        modular_documents.DOCUMENTS_PROCESS_PATH,
        modular_documents.DOCUMENTS_LIST_PATH,
    ]
    assert "/api/documents/upload" not in [path for _, path in seen]


def test_single_file_sdk_uses_live_upload_process_and_list_paths(tmp_path):
    source = tmp_path / "notice.txt"
    source.write_text("notice text", encoding="utf-8")
    seen: list[tuple[str, str]] = []
    client = semptify_sdk.DocumentClient(base_url="http://testserver")
    _attach_mock_transport(client, _mock_handler(seen, source.name))

    uploaded = client.upload(str(source), document_type="lease")
    intake = client.intake_upload(str(source))
    processed = client.process_vault_document("vault123")
    listed = client.list(limit=1)

    assert uploaded.id == "vault123"
    assert uploaded.content_type == "text/plain"
    assert uploaded.created_at is not None
    assert uploaded.updated_at is None
    assert uploaded.storage_provider == "local"
    assert intake.vault_id == "vault123"
    assert intake.document_type == "notice"
    assert intake.extracted_data == {"dates": 2, "parties": 1, "amounts": 1}
    assert processed["id"] == "pipeline123"
    assert len(listed) == 1
    assert [path for _, path in seen] == [
        semptify_sdk.VAULT_UPLOAD_PATH,
        semptify_sdk.DC_INTAKE_UPLOAD_AUTO_PATH,
        semptify_sdk.DOCUMENTS_PROCESS_PATH,
        semptify_sdk.DOCUMENTS_LIST_PATH,
    ]
    assert "/api/documents/upload" not in [path for _, path in seen]


def test_health_surfaces_advertise_live_document_routes():
    summary = asyncio.run(api_summary())
    endpoints = summary["modules"]["document_pipeline"]["endpoints"]
    paths = {entry["path"] for entry in endpoints}

    assert "/api/dc/intake/upload/auto" in paths
    assert "/api/documents/process" in paths
    assert "/api/documents/" in paths
    assert "/api/documents/{doc_id}/intelligence" in paths
    assert "/api/documents/upload" not in paths
    assert not any(path.endswith("/analysis") for path in paths)

    response = asyncio.run(system_dashboard())
    html = response.body.decode("utf-8")
    assert "/api/dc/intake/upload/auto" in html
    assert "/api/documents/process" in html
    assert "/api/documents/{doc_id}/intelligence" in html
    assert "/api/documents/upload" not in html
    assert "/api/documents/{id}/analysis" not in html


def test_documents_module_docstring_matches_live_surface():
    import app.modules.documents as documents_module

    docstring = documents_module.__doc__ or ""
    assert "/api/dc/intake/upload/auto" in docstring
    assert "/api/documents/process" in docstring
    assert "/api/documents/{doc_id}/intelligence" in docstring
    assert "/api/documents/laws/" in docstring
    assert "/api/documents/upload" not in docstring
    assert "/api/documents/{id}/analysis" not in docstring
    assert "/api/documents/{id}/laws" not in docstring


def test_scoped_sources_do_not_reference_removed_documents_upload_routes():
    scoped_files = (
        "semptify_sdk.py",
        "sdk/documents.py",
        "app/modules/health/router.py",
        "app/modules/documents/__init__.py",
    )
    for relative_path in scoped_files:
        text = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
        assert "/api/documents/upload" not in text
        assert "/api/documents/intake_upload" not in text
        assert '"/api/intake/upload"' not in text
