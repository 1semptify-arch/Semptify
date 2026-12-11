import json
import logging
from io import BytesIO
from types import SimpleNamespace

import pytest

import app.modules.intake.service as intake_service
from app.modules.intake.service import (
    PRIVACY_NOT_RETAINED,
    DocumentNotarizationService,
    NotarizationRecord,
    _privacy_safe_registry_filename,
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global DB fixture: these service tests never touch app tables."""
    yield


SECRET_FILENAME = "SECRET-TENANT-FILENAME.pdf"
SECRET_USERNAME = "SECRET-TENANT-USERNAME"
SECRET_STORAGE_PATH = "/tenant-vault/SECRET-STORAGE-PATH/lease.pdf"
SECRET_DOCUMENT_TYPE = "SECRET-DOCUMENT-TYPE"
SECRET_DESCRIPTION = "SECRET-DESCRIPTION"
SECRET_TAG = "SECRET-TAG"
SECRET_IP = "192.0.2.45"
SECRET_USER_AGENT = "SECRET-USER-AGENT"
SECRET_UPLOAD_CONTEXT = "SECRET-UPLOAD-CONTEXT"

SENSITIVE_MARKERS = (
    SECRET_FILENAME,
    "SECRET-TENANT-FILENAME",
    SECRET_USERNAME,
    SECRET_STORAGE_PATH,
    "SECRET-STORAGE-PATH",
    SECRET_DOCUMENT_TYPE,
    SECRET_DESCRIPTION,
    SECRET_TAG,
    SECRET_IP,
    SECRET_USER_AGENT,
    SECRET_UPLOAD_CONTEXT,
)


def assert_no_sensitive_markers(payload):
    rendered = payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True, default=str)
    for marker in SENSITIVE_MARKERS:
        assert marker not in rendered


def test_privacy_safe_registry_filename_does_not_preserve_freeform_extension_text():
    file_hash = "a" * 64

    assert _privacy_safe_registry_filename(SECRET_FILENAME, file_hash).endswith(".pdf")
    disguised = _privacy_safe_registry_filename(f".{SECRET_USERNAME}", file_hash)
    assert disguised.endswith(".bin")
    assert SECRET_USERNAME not in disguised


class CapturingRegistry:
    def __init__(self):
        self.calls = []

    def register_document(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(document_id="SEM-REG-TEST")

    def get_document(self, document_id):
        return SimpleNamespace(status=SimpleNamespace(value="original"))

    def get_custody_chain(self, document_id):
        return [
            SimpleNamespace(
                timestamp="2026-12-11T00:00:00+00:00",
                action=SimpleNamespace(value="received"),
                actor=SECRET_USERNAME,
                details=SECRET_DESCRIPTION,
                ip_address=SECRET_IP,
                device_info=SECRET_USER_AGENT,
                integrity_hash="abc123",
            )
        ]


async def test_notarization_discards_sensitive_metadata_in_memory_output_and_logs(caplog, monkeypatch):
    registry = CapturingRegistry()
    monkeypatch.setattr(intake_service, "DocumentRegistry", lambda: registry)
    service = DocumentNotarizationService()
    content = b"notarized privacy test content"

    caplog.set_level(logging.INFO, logger="app.modules.intake.service")
    record = await service.notarize_upload(
        file_content=content,
        filename=SECRET_FILENAME,
        user_id="GUtenant001",
        username=SECRET_USERNAME,
        storage_path=SECRET_STORAGE_PATH,
        storage_provider="local",
        document_type=SECRET_DOCUMENT_TYPE,
        description=SECRET_DESCRIPTION,
        tags=[SECRET_TAG],
        ip_address=SECRET_IP,
        user_agent=SECRET_USER_AGENT,
        upload_method="web",
        upload_context={"secret": SECRET_UPLOAD_CONTEXT},
    )

    assert registry.calls
    registry_filename = registry.calls[0]["filename"]
    assert registry_filename != SECRET_FILENAME
    assert SECRET_FILENAME not in registry_filename
    assert registry_filename.endswith(".pdf")

    assert record.username == ""
    assert record.original_filename == ""
    assert record.storage_path == ""
    assert record.document_type is None
    assert record.description is None
    assert record.tags == []
    assert record.ip_address is None
    assert record.user_agent is None
    assert record.upload_context is None
    assert record.user_id == "GUtenant001"
    assert record.mime_type == "application/pdf"
    assert record.file_size == len(content)
    assert record.storage_provider == "local"
    assert record.certificate_hash

    serialized = record.to_dict()
    assert serialized["username"] == ""
    assert serialized["original_filename"] == ""
    assert serialized["storage_path"] == ""
    assert serialized["upload_context"] is None
    assert_no_sensitive_markers(serialized)
    assert_no_sensitive_markers(record.__dict__)

    verified = await service.verify_notarization(record.notarization_id, content)
    assert verified["verified"] is True
    assert verified["content_verified"] is True
    assert verified["original_filename"] == PRIVACY_NOT_RETAINED
    assert verified["storage_location"] == "local"
    assert verified["registry_status"] == "original"
    assert_no_sensitive_markers(verified)

    chain = await service.create_chain_of_custody(record.notarization_id)
    assert chain
    assert chain[0]["actor"] == "GUtenant001"
    assert chain[0]["action"] == "Uploaded document"
    assert chain[0]["location"] == "local"
    assert chain[1]["event"] == "registry"
    assert chain[1]["actor"] == "user"
    assert chain[1]["action"] == "Registry received"
    assert "details" not in chain[1]
    assert "ip_address" not in chain[1]
    assert "device_info" not in chain[1]
    assert_no_sensitive_markers(chain)

    assert "Document notarized" in caplog.text
    assert record.notarization_id in caplog.text
    assert_no_sensitive_markers(caplog.text)


def test_notarization_record_redacts_direct_and_legacy_sensitive_values():
    record = NotarizationRecord(
        notarization_id="SEM-NOT-TEST",
        document_id="doc-test",
        user_id="GUtenant001",
        username=SECRET_USERNAME,
        file_hash="abc123",
        file_size=123,
        mime_type="application/pdf",
        original_filename=SECRET_FILENAME,
        document_type=SECRET_DOCUMENT_TYPE,
        description=SECRET_DESCRIPTION,
        tags=[SECRET_TAG],
        storage_path=SECRET_STORAGE_PATH,
        storage_provider="local",
        notarized_at="2026-12-11T00:00:00+00:00",
        notarized_by=SECRET_USERNAME,
        ip_address=SECRET_IP,
        user_agent=SECRET_USER_AGENT,
        status="notarized",
        upload_context={"secret": SECRET_UPLOAD_CONTEXT},
    )

    assert record.username == ""
    assert record.original_filename == ""
    assert record.storage_path == ""
    assert record.document_type is None
    assert record.description is None
    assert record.tags == []
    assert record.ip_address is None
    assert record.user_agent is None
    assert record.upload_context is None

    record.username = SECRET_USERNAME
    record.original_filename = SECRET_FILENAME
    record.storage_path = SECRET_STORAGE_PATH
    record.upload_context = {"secret": SECRET_UPLOAD_CONTEXT}
    serialized = record.to_dict()
    assert serialized["username"] == ""
    assert serialized["original_filename"] == ""
    assert serialized["storage_path"] == ""
    assert serialized["upload_context"] is None
    assert_no_sensitive_markers(serialized)

    legacy = record.to_dict()
    legacy.update(
        username=SECRET_USERNAME,
        original_filename=SECRET_FILENAME,
        storage_path=SECRET_STORAGE_PATH,
        document_type=SECRET_DOCUMENT_TYPE,
        description=SECRET_DESCRIPTION,
        tags=[SECRET_TAG],
        ip_address=SECRET_IP,
        user_agent=SECRET_USER_AGENT,
        upload_context=json.dumps({"secret": SECRET_UPLOAD_CONTEXT}),
    )
    restored = NotarizationRecord.from_dict(legacy)
    assert restored.username == ""
    assert restored.original_filename == ""
    assert restored.storage_path == ""
    assert restored.upload_context is None
    assert_no_sensitive_markers(restored.to_dict())


async def test_upload_router_does_not_forward_or_reinsert_sensitive_notarization_metadata(caplog, monkeypatch):
    import importlib

    from starlette.datastructures import UploadFile as StarletteUploadFile

    intake_router = importlib.import_module("app.modules.intake.router")

    registry = CapturingRegistry()
    monkeypatch.setattr(intake_service, "DocumentRegistry", lambda: registry)
    service = DocumentNotarizationService()
    captured_kwargs = {}
    real_notarize = service.notarize_upload

    async def spy_notarize(**kwargs):
        captured_kwargs.update(kwargs)
        return await real_notarize(**kwargs)

    async def get_service():
        return service

    vault_doc = SimpleNamespace(
        vault_id="vault-test",
        storage_path=SECRET_STORAGE_PATH,
        is_certified=True,
    )

    class FakeVaultService:
        async def upload(self, **kwargs):
            return vault_doc

    class FakeIntakeEngine:
        async def intake_document(self, **kwargs):
            return SimpleNamespace(id="doc-test")

    empty_overlay_ids = []

    async def no_overlay_ids(*args, **kwargs):
        return empty_overlay_ids.copy()

    monkeypatch.setattr(service, "notarize_upload", spy_notarize)
    monkeypatch.setattr(intake_router, "get_notarization_service", get_service)
    monkeypatch.setattr(intake_router, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(intake_router, "get_intake_engine", lambda: FakeIntakeEngine())
    monkeypatch.setattr(intake_router, "_get_overlay_record_ids", no_overlay_ids)
    monkeypatch.setattr(
        intake_router,
        "get_settings",
        lambda: SimpleNamespace(max_upload_size_mb=50, allowed_extensions=["pdf"]),
    )
    monkeypatch.setattr(intake_router, "is_upload_size_within_limit", lambda content, max_mb: True)
    monkeypatch.setattr(intake_router, "is_allowed_file_extension", lambda filename, allowed: True)

    content = b"router privacy test content"
    upload = StarletteUploadFile(file=BytesIO(content), filename=SECRET_FILENAME)
    caplog.set_level(logging.INFO)
    response = await intake_router.upload_document(
        file=upload,
        user_id="GUtenant001",
        username=SECRET_USERNAME,
        access_token="dev-godmode-token",
        storage_provider="local",
        description=SECRET_DESCRIPTION,
        tags=SECRET_TAG,
        urgency="normal",
    )

    assert response.status == "notarized"
    assert captured_kwargs["filename"] == SECRET_FILENAME
    assert captured_kwargs["username"] == ""
    assert captured_kwargs["storage_path"] == ""
    assert captured_kwargs["storage_provider"] == "local"
    assert "description" not in captured_kwargs
    assert "tags" not in captured_kwargs
    assert "upload_context" not in captured_kwargs

    assert registry.calls
    assert SECRET_FILENAME not in registry.calls[0]["filename"]

    record = next(iter(service._notarizations.values()))
    assert record.storage_path == ""
    assert record.username == ""
    assert record.original_filename == ""
    assert_no_sensitive_markers(record.__dict__)
    assert_no_sensitive_markers(caplog.text)
