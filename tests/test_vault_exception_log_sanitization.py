"""Regression coverage for vault storage exception log sanitization."""

import importlib
import inspect
import logging
import os
import re
from types import SimpleNamespace

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest
from fastapi import HTTPException

vault_service_module = importlib.import_module("app.services.vault_upload_service")
vault_router = importlib.import_module("app.modules.vault.router")

from app.core.log_redaction import safe_exception_log_details  # noqa: E402
from app.core.overlay_types import OverlayType  # noqa: E402
from app.models.unified_overlay_models import CreateOverlayRequest  # noqa: E402
from app.services.unified_overlay_manager import UnifiedOverlayManager  # noqa: E402
from app.services.vault_upload_service import VaultDocumentIndex, VaultUploadService  # noqa: E402

SENSITIVE_FILENAME = "secret tenant lease.txt"
RAW_CERT_ERROR = f"provider path /private/tenant/{SENSITIVE_FILENAME} token=raw-cert-secret host=provider.example"
RAW_TIMELINE_ERROR = f"timeline backend read /private/tenant/{SENSITIVE_FILENAME} token=raw-timeline-secret"
RAW_OVERLAY_ERROR = f"overlay provider wrote /private/tenant/{SENSITIVE_FILENAME} token=raw-overlay-secret"


@pytest.fixture(autouse=True)
def setup_test_database():
    """These direct unit tests do not use the global database fixture."""
    yield


def _isolated_vault_service(tmp_path) -> VaultUploadService:
    service = VaultUploadService()
    service.index = VaultDocumentIndex(data_dir=str(tmp_path / "vault_index"))
    service._local_dir = tmp_path / "vault_storage"
    service._local_dir.mkdir(parents=True, exist_ok=True)
    return service


def _patch_timestamping(monkeypatch):
    async def fake_stamp_document_hash(sha256_hash, timestamp_iso):
        return SimpleNamespace(
            tsa_backed=True,
            tsa_url="pytest-tsa",
            token_b64="pytest-token",
            error=None,
            timestamp_iso=timestamp_iso,
            document_hash=sha256_hash,
        )

    monkeypatch.setattr("app.services.storage.tsa.stamp_document_hash", fake_stamp_document_hash)


def _assert_no_sensitive_log_material(log_text: str, *raw_values: str) -> None:
    for raw_value in (SENSITIVE_FILENAME, *raw_values):
        assert raw_value not in log_text
    assert "Traceback" not in log_text
    assert "traceback" not in log_text


def test_safe_exception_log_details_excludes_exception_messages():
    inner_message = "inner token=raw-inner-secret path=/private/inner"
    outer_message = "outer token=raw-outer-secret path=/private/outer"

    try:
        try:
            raise ValueError(inner_message)
        except ValueError as inner:
            raise RuntimeError(outer_message) from inner
    except RuntimeError as exc:
        details = safe_exception_log_details(exc)

    assert inner_message not in details
    assert outer_message not in details
    assert "exception_type=RuntimeError" in details
    assert "cause_type=ValueError" in details
    assert "error_id=err_" in details


@pytest.mark.asyncio
async def test_certification_failure_logs_only_exception_class_and_correlation_id(tmp_path, monkeypatch, caplog):
    class FailingRegistry:
        def register_document(self, **kwargs):
            raise RuntimeError(RAW_CERT_ERROR)

    monkeypatch.setattr(
        "app.services.document_registry.get_document_registry",
        lambda: FailingRegistry(),
    )
    _patch_timestamping(monkeypatch)
    service = _isolated_vault_service(tmp_path)

    with caplog.at_level(logging.ERROR, logger="app.services.vault_upload_service"):
        with pytest.raises(RuntimeError) as exc_info:
            await service.upload(
                user_id="GUtest1234",
                filename=SENSITIVE_FILENAME,
                content=b"tenant document bytes",
                mime_type="text/plain",
                source_module="pytest",
                storage_provider="local",
            )

    raised_message = str(exc_info.value)
    log_text = caplog.text

    assert raised_message.startswith("Document certification failed for doc_")
    assert raised_message.endswith("Please retry or contact support.")
    _assert_no_sensitive_log_material(log_text, RAW_CERT_ERROR)
    assert RAW_CERT_ERROR not in raised_message
    assert "exception_type=RuntimeError" in log_text
    assert "error_id=err_" in log_text


class CopySyncStorage:
    async def download_file(self, path):
        return b"tenant document bytes"

    async def upload_file(self, **kwargs):
        if kwargs["destination_path"] == vault_router.VAULT_CERTIFICATES:
            raise RuntimeError(RAW_CERT_ERROR)
        return SimpleNamespace(id="provider-file-id", path=kwargs["destination_path"])


class SuccessfulOverlayManager:
    def __init__(self, storage, user_id):
        self.storage = storage
        self.user_id = user_id

    async def create_overlay(self, request):
        return SimpleNamespace(success=True, overlay_id="ovl_test")


class FailingOverlayManager:
    def __init__(self, storage, user_id):
        self.storage = storage
        self.user_id = user_id

    async def create_overlay(self, request):
        raise ValueError(RAW_OVERLAY_ERROR)


def _local_cloud_storage(tmp_path):
    """Real LocalDiskProvider rooted at an isolated tmp tree.

    The zero-possession vault resolves the tenant's vault.db through whatever
    storage provider ``get_provider`` returns, so tests inject a working
    local-disk provider in place of the cloud one.
    """
    from app.services.storage.local_disk import LocalDiskProvider

    storage = LocalDiskProvider()
    storage.root = tmp_path / "tenant-cloud"
    storage.root.mkdir(parents=True, exist_ok=True)
    return storage


class CertFailingStorage:
    """Delegates everything to a LocalDiskProvider except certificate writes."""

    def __init__(self, inner):
        self._inner = inner

    @property
    def provider_name(self):
        return "google_drive"

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        if destination_path == vault_router.VAULT_CERTIFICATES:
            raise RuntimeError(RAW_CERT_ERROR)
        return await self._inner.upload_file(
            file_content=file_content,
            destination_path=destination_path,
            filename=filename,
            mime_type=mime_type,
        )


class FailingOverlayUploadStorage:
    async def create_folder(self, path):
        return True

    async def download_file(self, path):
        return b"{}"

    async def upload_file(self, **kwargs):
        raise RuntimeError(RAW_OVERLAY_ERROR)


async def _noop_ensure_vault_folders(storage, provider_name):
    return True


def _copy_sync_user():
    return SimpleNamespace(user_id="GUtest1234", provider="google_drive", access_token="token")


def _copy_sync_settings():
    return SimpleNamespace(max_upload_size_mb=50)


def _patch_copy_sync_harness(monkeypatch, storage):
    monkeypatch.setattr(vault_router, "ensure_vault_folders", _noop_ensure_vault_folders)
    monkeypatch.setattr(vault_router, "get_provider", lambda provider, access_token: storage)
    async def fake_issue_function_access_token(user_id, context, **kwargs):
        return {
            "token": "function-token",
            "expires_at": "2026-01-01T00:00:00+00:00",
            "reverify_in_seconds": 3600,
        }

    monkeypatch.setattr(vault_router, "issue_function_access_token", fake_issue_function_access_token)


async def _run_copy_from_sync():
    return await vault_router.copy_from_sync_to_vault(
        file_id="provider-file-id",
        filename=SENSITIVE_FILENAME,
        document_type=None,
        description=None,
        tags=None,
        access_token="token",
        user=_copy_sync_user(),
        settings=_copy_sync_settings(),
        db=object(),
    )


@pytest.mark.asyncio
async def test_unified_overlay_create_failure_is_sanitized_in_logs_without_changing_response(caplog):
    manager = UnifiedOverlayManager(FailingOverlayUploadStorage(), "GUtest1234")
    request = CreateOverlayRequest(
        overlay_type=OverlayType.VAULT_UPLOAD_MANIFEST,
        document_id="doc_test",
        vault_path="Semptify5.0/Vault/documents/doc_test.txt",
        payload={"original_filename": SENSITIVE_FILENAME},
        metadata={},
        ephemeral=False,
    )

    with caplog.at_level(logging.ERROR, logger="app.services.unified_overlay_manager"):
        response = await manager.create_overlay(request)

    log_text = caplog.text

    assert response.success is False
    _assert_no_sensitive_log_material(log_text, RAW_OVERLAY_ERROR)
    assert "exception_type=RuntimeError" in log_text
    assert "error_id=err_" in log_text


@pytest.mark.asyncio
async def test_copy_from_sync_certificate_failure_surfaces_sanitized_error(tmp_path, monkeypatch, caplog):
    """Post-teardown, certification is fatal inside ``VaultUploadService.upload``:
    a certificate-storage failure must surface as a sanitized HTTP error, never
    the raw provider exception (which can carry paths, filenames, and tokens)."""
    _patch_copy_sync_harness(monkeypatch, CopySyncStorage())
    _patch_timestamping(monkeypatch)
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: VaultUploadService())

    inner = _local_cloud_storage(tmp_path)
    monkeypatch.setattr(
        vault_service_module,
        "get_provider",
        lambda provider, access_token=None, **kwargs: CertFailingStorage(inner),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            await _run_copy_from_sync()

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Vault copy failed"
    _assert_no_sensitive_log_material(caplog.text, RAW_CERT_ERROR)
    assert RAW_CERT_ERROR not in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_copy_from_sync_overlay_failure_is_sanitized_and_upload_continues(
    tmp_path, monkeypatch, caplog
):
    """Overlay creation is best-effort inside ``service.upload``: a failing
    overlay manager must not fail the upload, and the logged exception details
    must be sanitized."""
    _patch_copy_sync_harness(monkeypatch, CopySyncStorage())
    _patch_timestamping(monkeypatch)
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: VaultUploadService())

    inner = _local_cloud_storage(tmp_path)
    monkeypatch.setattr(
        vault_service_module,
        "get_provider",
        lambda provider, access_token=None, **kwargs: inner,
    )

    async def fake_get_manager(storage, user_id):
        return FailingOverlayManager(storage, user_id)

    monkeypatch.setattr(vault_service_module, "get_unified_overlay_manager", fake_get_manager)

    with caplog.at_level(logging.DEBUG, logger="app.services.vault_upload_service"):
        response = await _run_copy_from_sync()

    log_text = caplog.text

    assert response.id.startswith("doc_")
    _assert_no_sensitive_log_material(log_text, RAW_OVERLAY_ERROR)
    assert "exception_type=ValueError" in log_text
    assert "error_id=err_" in log_text


def test_scoped_vault_logging_source_does_not_interpolate_raw_exceptions():
    raw_fstring_log = re.compile(r"logger\.(?:debug|info|warning|error)\([^)]*\{(?:e|exc|ex|overlay_err|entry_err)\}")
    raw_log_arg = re.compile(r"logger\.(?:debug|info|warning|error)\([^\n]*,\s*(?:e|exc|ex|overlay_err|entry_err)\s*[,)]")

    service_source = inspect.getsource(vault_service_module)
    copy_source = inspect.getsource(vault_router.copy_from_sync_to_vault)
    overlay_source = inspect.getsource(UnifiedOverlayManager)

    for source in (service_source, copy_source, overlay_source):
        assert "traceback.format_exc" not in source
        assert "exc_info=True" not in source
        assert "logger.exception" not in source
        assert not raw_fstring_log.search(source)
        assert not raw_log_arg.search(source)

    # copy_from_sync_to_vault delegates all post-upload work to
    # VaultUploadService.upload; the sanitized logging lives in the service.
    assert service_source.count("safe_exception_log_details") >= 3
