"""Regression coverage for packet overlay persistence failure handling."""

from types import SimpleNamespace

import pytest

from app.models.unified_overlay_models import CreateOverlayResponse
from app.modules.packet_builder import service

OWNER_USER_ID = "GUowner123"


class _FailingOverlayManager:
    """Overlay manager double whose writes fail in the configured way."""

    def __init__(self, failure_mode: str):
        self.failure_mode = failure_mode
        self.create_requests = []

    async def create_overlay(self, request):
        self.create_requests.append(request)
        if self.failure_mode == "exception":
            raise RuntimeError("simulated cloud write failure")
        return CreateOverlayResponse(
            success=False,
            message="Overlay could not be created.",
            error_reference="err_test",
        )

    async def get_overlays(self, document_id: str):
        return SimpleNamespace(overlays=[])


class _SuccessfulOverlayManager:
    """Overlay manager double that accepts packet overlay writes."""

    def __init__(self):
        self.create_requests = []

    async def create_overlay(self, request):
        self.create_requests.append(request)
        return CreateOverlayResponse(
            success=True,
            overlay_id="ovl_test",
            overlay_type=request.overlay_type,
            message="Overlay created successfully",
        )

    async def get_overlays(self, document_id: str):
        return SimpleNamespace(overlays=[])


def _document():
    return SimpleNamespace(
        vault_id="vault_doc_1",
        filename="notice.txt",
        safe_filename="notice.txt",
        mime_type="text/plain",
        storage_path="/vault/notice.txt",
    )


def _mock_build_inputs(monkeypatch: pytest.MonkeyPatch, manager) -> None:
    async def _manager_for_user(_user_id: str):
        return manager

    async def _resolve_source_documents(*_args, **_kwargs):
        return [_document()]

    async def _fetch_document_overlays(*_args, **_kwargs):
        return {"annotations": [], "metadata": [], "legend": []}

    monkeypatch.setattr(service, "_get_overlay_manager", _manager_for_user)
    monkeypatch.setattr(service, "_resolve_source_documents", _resolve_source_documents)
    monkeypatch.setattr(service, "_fetch_document_overlays", _fetch_document_overlays)


async def _build_test_packet() -> dict:
    return await service.build_packet(
        user_id=OWNER_USER_ID,
        name="persistence-check",
        vault_ids=["vault_doc_1"],
        case_id=None,
        folder_id=None,
        mode="clean",
        include_highlights=True,
        include_notes=True,
        include_footnotes=True,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("failure_mode", ["success_false", "exception"])
async def test_failed_overlay_persistence_falls_back_and_packet_remains_loadable(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
):
    manager = _FailingOverlayManager(failure_mode)
    _mock_build_inputs(monkeypatch, manager)

    result = await _build_test_packet()
    packet_id = result["packet_id"]
    try:
        assert packet_id in service._PACKET_STORE
        assert len(manager.create_requests) == 1
        assert manager.create_requests[0].document_id == packet_id

        metadata = await service.get_packet_metadata(packet_id, OWNER_USER_ID)
        assert metadata is not None
        assert metadata["packet_id"] == packet_id

        download = await service.download_packet(packet_id, OWNER_USER_ID, "pdf", None)
        assert download is not None
        content, filename, media_type = download
        assert content.startswith(b"%PDF")
        assert filename.endswith(".pdf")
        assert media_type == "application/pdf"
    finally:
        service._PACKET_STORE.pop(packet_id, None)


@pytest.mark.anyio
async def test_successful_overlay_persistence_does_not_use_memory_fallback(monkeypatch: pytest.MonkeyPatch):
    manager = _SuccessfulOverlayManager()
    _mock_build_inputs(monkeypatch, manager)

    result = await _build_test_packet()
    packet_id = result["packet_id"]
    try:
        assert packet_id not in service._PACKET_STORE
        assert len(manager.create_requests) == 1
        assert manager.create_requests[0].document_id == packet_id
    finally:
        service._PACKET_STORE.pop(packet_id, None)
