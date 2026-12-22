"""Regression tests for the central unknown-exception disclosure boundary."""

import inspect
import json
import logging
import os
import re

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("SEMPTIFY_ENV", "development")

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402

import app.core.error_handling as error_handling_module  # noqa: E402
from app.core.error_handling import (  # noqa: E402
    SemptifyError,
    create_error_response,
    semptify_exception_handler,
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these tests boot only a probe app."""
    yield


PROVIDER_SECRET = (
    "ya29.oauth-token secret-path=/Semptify5.0/private/eviction-notice.pdf "
    "host=www.googleapis.com file_id=abc123"
)
SECRET_PARTS = (
    "ya29.oauth-token",
    "/Semptify5.0/private/eviction-notice.pdf",
    "www.googleapis.com",
    "file_id=abc123",
)
INNER_MESSAGE = "inner provider failure: " + PROVIDER_SECRET
OUTER_MESSAGE = "outer provider failure: " + PROVIDER_SECRET
GENERIC_USER_MESSAGE = "An unexpected error occurred. Please try again later."


def _assert_no_provider_secret(text: str) -> None:
    assert PROVIDER_SECRET not in text
    assert INNER_MESSAGE not in text
    assert OUTER_MESSAGE not in text
    for part in SECRET_PARTS:
        assert part not in text


def _build_probe_app() -> FastAPI:
    app = FastAPI()
    # Mirror the production registration in app/main.py exactly: the
    # RequestValidationError/HTTPException keys land in ExceptionMiddleware
    # while Exception lands in ServerErrorMiddleware, and one without the
    # others changes which handler body a failure actually reaches.
    app.add_exception_handler(Exception, semptify_exception_handler)
    app.add_exception_handler(SemptifyError, semptify_exception_handler)
    app.add_exception_handler(RequestValidationError, semptify_exception_handler)
    app.add_exception_handler(StarletteHTTPException, semptify_exception_handler)

    @app.get("/probe-unknown")
    async def probe_unknown():
        try:
            raise ValueError(INNER_MESSAGE)
        except ValueError as inner:
            raise RuntimeError(OUTER_MESSAGE) from inner

    @app.get("/probe-validation")
    async def probe_validation(required_count: int):
        return {"required_count": required_count}

    return app


def test_unknown_exception_response_never_serializes_raw_text_or_traceback(caplog):
    app = _build_probe_app()

    with caplog.at_level(logging.ERROR, logger="app.core.error_handling"):
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/probe-unknown", headers={"accept": "application/json"})

    assert response.status_code == 500
    body = response.json()
    serialized = json.dumps(body)

    assert body["success"] is False
    assert body["detail"] == GENERIC_USER_MESSAGE
    assert body["error"]["code"] == "UNKNOWN_ERROR"
    assert body["error"]["message"] == GENERIC_USER_MESSAGE
    assert "technical_message" not in body["error"]
    assert "details" not in body["error"]
    assert "traceback" not in serialized.lower()
    _assert_no_provider_secret(serialized)

    error_reference = body["error"]["error_reference"]
    assert re.fullmatch(r"err_[A-Za-z0-9]{16}", error_reference)

    log_text = caplog.text
    assert error_reference in log_text
    assert "exception_type=RuntimeError" in log_text
    assert "cause_type=ValueError" in log_text
    assert "Traceback" not in log_text
    _assert_no_provider_secret(log_text)


def test_unknown_exception_error_reference_is_unique_per_failure():
    app = _build_probe_app()

    with TestClient(app, raise_server_exceptions=False) as client:
        first = client.get("/probe-unknown", headers={"accept": "application/json"})
        second = client.get("/probe-unknown", headers={"accept": "application/json"})

    first_reference = first.json()["error"]["error_reference"]
    second_reference = second.json()["error"]["error_reference"]
    assert first_reference != second_reference


def test_create_error_response_never_leaks_details_when_include_details_false():
    error = SemptifyError(
        message="raw technical failure: " + PROVIDER_SECRET,
        error_code="STORAGE_ERROR",
        details={"traceback": "Traceback frame with " + PROVIDER_SECRET},
        user_message="Storage is unavailable.",
    )

    response = create_error_response(error, include_details=False)

    body = json.loads(bytes(response.body))
    assert body["error"]["message"] == "Storage is unavailable."
    assert body["detail"] == "Storage is unavailable."
    assert "technical_message" not in body["error"]
    assert "details" not in body["error"]
    _assert_no_provider_secret(json.dumps(body))


def test_create_error_response_include_details_true_remains_explicit_opt_in():
    error = SemptifyError(
        message="raw technical detail",
        error_code="STORAGE_ERROR",
        details={"key": "value"},
        user_message="Storage is unavailable.",
    )

    response = create_error_response(error, include_details=True)

    body = json.loads(bytes(response.body))
    assert body["error"]["technical_message"] == "raw technical detail"
    assert body["error"]["details"] == {"key": "value"}
    assert body["error"]["message"] == "Storage is unavailable."


def test_validation_error_response_keeps_field_level_feedback():
    app = _build_probe_app()

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/probe-validation", headers={"accept": "application/json"})

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    validation_errors = body["error"]["details"]["validation_errors"]
    assert any("required_count" in str(error["loc"]) for error in validation_errors)


def test_central_handler_source_does_not_format_or_log_tracebacks():
    source = inspect.getsource(error_handling_module)

    assert "traceback.format_exc" not in source
    assert "traceback.format_exception" not in source
    assert "exc_info=True" not in source
    assert "logger.exception" not in source
    assert "safe_exception_log_details" in source
