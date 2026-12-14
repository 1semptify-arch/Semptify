import importlib
import json
import traceback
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
PROVIDER_PATH = "/private/tenant/secret tenant lease.txt"
OAUTH_TOKEN = "ya29.oauth-token"
HOST_DETAIL = "storage-node-17.internal.example"
RAW_PROVIDER_ERROR = f"provider path {PROVIDER_PATH} token={OAUTH_TOKEN} host={HOST_DETAIL}"
SENSITIVE_MARKERS = (SENSITIVE_FILENAME, PROVIDER_PATH, OAUTH_TOKEN, HOST_DETAIL, RAW_PROVIDER_ERROR)
GENERIC_UPLOAD_MESSAGE = "This file could not be uploaded. Check your storage connection and try again."


class FailingStorage:
    def __init__(self, error):
        self.error = error

    async def upload_file(self, **kwargs):
        raise self.error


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


def _patch_failing_storage(monkeypatch, error):
    monkeypatch.setattr(vault_router, "ensure_vault_folders", _noop_ensure_vault_folders)
    monkeypatch.setattr(vault_router, "get_provider", lambda provider, access_token: FailingStorage(error))


def _assert_no_sensitive_material(serialized):
    for marker in SENSITIVE_MARKERS:
        assert marker not in serialized
    assert "traceback" not in serialized
    assert "Traceback" not in serialized


@pytest.mark.asyncio
async def test_sidebar_upload_storage_failure_response_contract_is_stable_and_sanitized(monkeypatch):
    _pass_validation(monkeypatch)
    _patch_failing_storage(monkeypatch, RuntimeError(RAW_PROVIDER_ERROR))

    response = await vault_router.sidebar_upload(
        request=_request(),
        files=[_upload_file()],
        metadata=json.dumps({"source": "pytest"}),
        user=_user(),
        db=object(),
    )

    payload = json.loads(response.body)
    assert response.status_code == 200
    assert set(payload) == {"success", "message", "files", "errors"}
    assert payload["success"] is True
    assert payload["files"] == []
    assert payload["message"] == "Uploaded 0 files with 1 errors"

    assert len(payload["errors"]) == 1
    error = payload["errors"][0]
    assert set(error) == {"error_id", "error_type", "error_message", "file_index"}
    assert error["error_id"].startswith("err_")
    assert error["error_type"] == "upload_failed"
    assert error["error_message"] == GENERIC_UPLOAD_MESSAGE
    assert error["file_index"] == 0
    _assert_no_sensitive_material(json.dumps(payload))


@pytest.mark.asyncio
async def test_sidebar_upload_auth_failure_response_contract_is_compatible_and_sanitized(monkeypatch):
    _pass_validation(monkeypatch)
    _patch_failing_storage(monkeypatch, RuntimeError(f"401 unauthorized: {RAW_PROVIDER_ERROR}"))

    response = await vault_router.sidebar_upload(
        request=_request(),
        files=[_upload_file()],
        metadata=json.dumps({"source": "pytest"}),
        user=_user(),
        db=object(),
    )

    payload = json.loads(response.body)
    assert response.status_code == 401
    assert set(payload) == {"error", "message", "redirect_url", "needs_reconnect"}
    assert payload["error"] == "authentication_required"
    assert payload["message"] == GENERIC_UPLOAD_MESSAGE
    assert payload["redirect_url"] == "/storage/reconnect?return_to=/vault"
    assert payload["needs_reconnect"] is True
    _assert_no_sensitive_material(json.dumps(payload))


@pytest.mark.asyncio
async def test_sidebar_upload_endpoint_error_contract_is_stable_sanitized_and_unchained(monkeypatch):
    def fail_metadata_parse(_value):
        raise RuntimeError(f"metadata parser reached {RAW_PROVIDER_ERROR}")

    monkeypatch.setattr(vault_router.json, "loads", fail_metadata_parse)

    with pytest.raises(HTTPException) as exc_info:
        await vault_router.sidebar_upload(
            request=_request(),
            files=[_upload_file()],
            metadata="{}",
            user=_user(),
            db=object(),
        )

    exc = exc_info.value
    assert exc.status_code == 500
    detail = exc.detail
    assert set(detail) == {"error_id", "error_type", "error_message", "endpoint"}
    assert detail["error_id"].startswith("err_")
    assert detail["error_type"] == "upload_failed"
    assert detail["error_message"] == GENERIC_UPLOAD_MESSAGE
    assert detail["endpoint"] == "sidebar_upload"
    _assert_no_sensitive_material(json.dumps(detail))

    rendered_traceback = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for marker in SENSITIVE_MARKERS:
        assert marker not in rendered_traceback
    assert "metadata parser reached" not in rendered_traceback
    assert "During handling of the above exception" not in rendered_traceback


@pytest.mark.asyncio
async def test_sidebar_upload_validation_failure_response_contract_is_stable_and_filename_free(monkeypatch):
    monkeypatch.setattr(
        "app.core.file_validator.validate_upload_file",
        lambda *args, **kwargs: SimpleNamespace(
            is_valid=False,
            error_message="File type is not supported",
            security_risk="unsupported_type",
            recommended_action="Use a supported file format",
        ),
    )

    response = await vault_router.sidebar_upload(
        request=_request(),
        files=[_upload_file()],
        metadata=json.dumps({"source": "pytest"}),
        user=_user(),
        db=object(),
    )

    payload = json.loads(response.body)
    assert response.status_code == 200
    assert payload["success"] is True
    assert len(payload["errors"]) == 1
    error = payload["errors"][0]
    assert set(error) == {"file_index", "error", "security_risk", "recommended_action"}
    assert error["file_index"] == 0
    assert error["error"] == "File type is not supported"
    assert error["security_risk"] == "unsupported_type"
    assert error["recommended_action"] == "Use a supported file format"
    assert SENSITIVE_FILENAME not in json.dumps(payload)
