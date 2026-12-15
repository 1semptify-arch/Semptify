import importlib
import json
import logging
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

vault_router = importlib.import_module("app.modules.vault.router")


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global database fixture; these direct unit tests use no database."""
    yield


SENSITIVE_FILENAME = "secret tenant lease.txt"
RAW_PROVIDER_ERROR = "provider path /private/tenant/secret tenant lease.txt token=raw-secret"
GENERIC_UPLOAD_MESSAGE = "This file could not be uploaded. Check your storage connection and try again."


class FailingStorage:
    def __init__(self, error):
        self.error = error

    async def upload_file(self, **kwargs):
        raise self.error


class CertificateFailingStorage:
    async def upload_file(self, **kwargs):
        if kwargs["destination_path"] == vault_router.VAULT_CERTIFICATES:
            raise RuntimeError(RAW_PROVIDER_ERROR)


class BenignOverlayManager:
    def __init__(self, storage, user_id):
        self.storage = storage
        self.user_id = user_id

    async def create_overlay(self, request):
        raise ValueError("overlay raw path secret")


def _request():
    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})


def _user():
    return SimpleNamespace(user_id="GUtest1234", provider="google_drive", access_token="token")


def _upload_file(filename=SENSITIVE_FILENAME):
    content = b"tenant document bytes"
    return UploadFile(file=BytesIO(content), filename=filename, size=len(content))


async def _noop_ensure_vault_folders(storage, provider_name):
    return True


def _pass_validation(monkeypatch):
    monkeypatch.setattr(
        "app.core.file_validator.validate_upload_file",
        lambda *args, **kwargs: SimpleNamespace(is_valid=True, file_type="txt"),
    )


def _patch_storage(monkeypatch, storage):
    monkeypatch.setattr(vault_router, "ensure_vault_folders", _noop_ensure_vault_folders)
    monkeypatch.setattr(vault_router, "get_provider", lambda provider, access_token: storage)


def _assert_no_sensitive_material(serialized, log_text):
    assert SENSITIVE_FILENAME not in serialized
    assert RAW_PROVIDER_ERROR not in serialized
    assert "Traceback" not in serialized
    assert SENSITIVE_FILENAME not in log_text
    assert RAW_PROVIDER_ERROR not in log_text
    assert "Traceback" not in log_text


@pytest.mark.asyncio
async def test_sidebar_upload_failure_is_sanitized_in_response_and_logs(monkeypatch, caplog):
    _pass_validation(monkeypatch)
    _patch_storage(monkeypatch, FailingStorage(RuntimeError(RAW_PROVIDER_ERROR)))

    with caplog.at_level(logging.ERROR, logger="app.modules.vault.router"):
        response = await vault_router.sidebar_upload(
            request=_request(),
            files=[_upload_file()],
            metadata=json.dumps({"source": "pytest"}),
            user=_user(),
            db=object(),
        )

    payload = json.loads(response.body)
    serialized = json.dumps(payload)
    log_text = caplog.text

    assert payload["success"] is True
    assert len(payload["errors"]) == 1
    error = payload["errors"][0]
    assert error["error_id"].startswith("err_")
    assert error["file_index"] == 0
    assert error["error_type"] == "upload_failed"
    assert error["error_message"] == GENERIC_UPLOAD_MESSAGE
    assert "filename" not in error
    assert "traceback" not in error
    _assert_no_sensitive_material(serialized, log_text)
    assert error["error_id"] in log_text


@pytest.mark.asyncio
async def test_sidebar_upload_auth_failure_still_redirects_without_leaking_details(monkeypatch, caplog):
    _pass_validation(monkeypatch)
    _patch_storage(monkeypatch, FailingStorage(RuntimeError(f"401 unauthorized: {RAW_PROVIDER_ERROR}")))

    with caplog.at_level(logging.ERROR, logger="app.modules.vault.router"):
        response = await vault_router.sidebar_upload(
            request=_request(),
            files=[_upload_file()],
            metadata=json.dumps({"source": "pytest"}),
            user=_user(),
            db=object(),
        )

    payload = json.loads(response.body)
    serialized = json.dumps(payload)
    log_text = caplog.text

    assert response.status_code == 401
    assert payload["error"] == "authentication_required"
    assert payload["redirect_url"] == "/storage/reconnect?return_to=/vault"
    assert payload["needs_reconnect"] is True
    assert payload["message"] == GENERIC_UPLOAD_MESSAGE
    _assert_no_sensitive_material(serialized, log_text)


@pytest.mark.asyncio
async def test_sidebar_upload_endpoint_error_is_sanitized(monkeypatch, caplog):
    def fail_metadata_parse(_value):
        raise RuntimeError(f"metadata parser reached {RAW_PROVIDER_ERROR}")

    monkeypatch.setattr(vault_router.json, "loads", fail_metadata_parse)

    with caplog.at_level(logging.ERROR, logger="app.modules.vault.router"):
        with pytest.raises(HTTPException) as exc_info:
            await vault_router.sidebar_upload(
                request=_request(),
                files=[_upload_file()],
                metadata="{}",
                user=_user(),
                db=object(),
            )

    exc = exc_info.value
    detail = exc.detail
    serialized = json.dumps(detail)
    log_text = caplog.text

    assert exc.status_code == 500
    assert detail["error_id"].startswith("err_")
    assert detail["error_type"] == "upload_failed"
    assert detail["error_message"] == GENERIC_UPLOAD_MESSAGE
    assert detail["endpoint"] == "sidebar_upload"
    assert "traceback" not in detail
    _assert_no_sensitive_material(serialized, log_text)
    assert detail["error_id"] in log_text


@pytest.mark.asyncio
async def test_sidebar_upload_certificate_and_overlay_warnings_are_sanitized(monkeypatch, caplog):
    _pass_validation(monkeypatch)
    _patch_storage(monkeypatch, CertificateFailingStorage())
    monkeypatch.setattr("app.services.unified_overlay_manager.UnifiedOverlayManager", BenignOverlayManager)
    monkeypatch.setattr(vault_router, "issue_function_access_token", lambda user_id, context: "token")
    monkeypatch.setattr("app.core.audit_logger.log_document_upload", lambda **kwargs: None)

    with caplog.at_level(logging.WARNING, logger="app.modules.vault.router"):
        response = await vault_router.sidebar_upload(
            request=_request(),
            files=[_upload_file()],
            metadata=json.dumps({"source": "pytest"}),
            user=_user(),
            db=object(),
        )

    payload = json.loads(response.body)
    log_text = caplog.text

    assert payload["success"] is True
    assert len(payload["files"]) == 1
    assert RAW_PROVIDER_ERROR not in log_text
    assert SENSITIVE_FILENAME not in log_text
    assert "overlay raw path secret" not in log_text
    assert "Traceback" not in log_text
    assert "RuntimeError" in log_text
    assert "ValueError" in log_text


@pytest.mark.asyncio
async def test_sidebar_upload_validation_failure_redacts_filename(monkeypatch, caplog):
    monkeypatch.setattr(
        "app.core.file_validator.validate_upload_file",
        lambda *args, **kwargs: SimpleNamespace(
            is_valid=False,
            error_message="File type is not supported",
            security_risk="unsupported_type",
            recommended_action="Use a supported file format",
        ),
    )
    from app.core.audit_logger import audit_logger

    event_count = len(audit_logger.events)
    with caplog.at_level(logging.WARNING, logger="app.modules.vault.router"):
        response = await vault_router.sidebar_upload(
            request=_request(),
            files=[_upload_file()],
            metadata=json.dumps({"source": "pytest"}),
            user=_user(),
            db=object(),
        )

    payload = json.loads(response.body)
    serialized = json.dumps(payload)
    log_text = caplog.text

    assert payload["success"] is True
    assert len(payload["errors"]) == 1
    error = payload["errors"][0]
    assert error["file_index"] == 0
    assert error["error"] == "File type is not supported"
    assert "filename" not in error
    assert SENSITIVE_FILENAME not in serialized
    assert SENSITIVE_FILENAME not in log_text
    assert len(audit_logger.events) == event_count + 1
    assert audit_logger.events[-1].details["file_index"] == 0
    assert "filename" not in audit_logger.events[-1].details
