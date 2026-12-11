"""Regression coverage for Legal Share bearer-token log redaction."""

import logging

import pytest
from starlette.requests import Request
from starlette.responses import Response

from app.core.log_redaction import (
    REDACTED_PATH_SEGMENT,
    install_log_redaction,
    redact_legal_share_tokens,
    redact_log_record,
)
from app.core.logging_middleware import RequestLoggingMiddleware

TOKEN = "user_test:secret-token_1234567890abcdef"
REDACTED_ROOT = f"/r/{REDACTED_PATH_SEGMENT}"
REDACTED_API = f"/api/legal-share/r/{REDACTED_PATH_SEGMENT}"


def _request(path: str) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "query_string": b"",
        "server": ("test", 80),
        "scheme": "http",
    }
    return Request(scope)


def _record_text(record: logging.LogRecord) -> str:
    extras = "\n".join(f"{key}={value!r}" for key, value in sorted(record.__dict__.items()))
    return f"{record.getMessage()}\n{extras}"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"/r/{TOKEN}", REDACTED_ROOT),
        (f"/api/legal-share/r/{TOKEN}", REDACTED_API),
        (f"/api/legal-share/r/{TOKEN}/document/vault%20id", f"{REDACTED_API}/document/vault%20id"),
        (f"Request started: GET /r/{TOKEN}", f"Request started: GET {REDACTED_ROOT}"),
        (f'{{"path": "/r/{TOKEN}"}}', f'{{"path": "{REDACTED_ROOT}"}}'),
        (f"https://semptify.org/r/{TOKEN}", f"https://semptify.org{REDACTED_ROOT}"),
        (f"https://semptify.org/api/legal-share/r/{TOKEN}", f"https://semptify.org{REDACTED_API}"),
        (f"/other/r/{TOKEN}", f"/other{REDACTED_ROOT}"),
        ("/api/legal-share/shares", "/api/legal-share/shares"),
        (REDACTED_ROOT, REDACTED_ROOT),
    ],
)
def test_redacts_reviewer_token_segments(raw, expected):
    assert redact_legal_share_tokens(raw) == expected


async def test_request_logging_middleware_log_scan_contains_no_reviewer_token(monkeypatch, caplog):
    analytics_calls = []
    seen_paths = []

    def fake_track_api_request(**kwargs):
        analytics_calls.append(kwargs)

    async def ok_endpoint(request: Request) -> Response:
        seen_paths.append(request.url.path)
        return Response("ok")

    monkeypatch.setattr("app.core.analytics_engine.track_api_request", fake_track_api_request)

    middleware = RequestLoggingMiddleware(app=None)
    with caplog.at_level(logging.INFO, logger="semptify.requests"):
        response = await middleware.dispatch(_request(f"/r/{TOKEN}"), ok_endpoint)

    assert response.status_code == 200
    assert seen_paths == [f"/r/{TOKEN}"], "middleware must not rewrite the reviewer credential transport"

    emitted = "\n".join(_record_text(record) for record in caplog.records)
    assert TOKEN not in emitted
    assert REDACTED_ROOT in emitted
    assert analytics_calls
    assert analytics_calls[0]["endpoint"] == REDACTED_ROOT


def test_log_record_factory_redacts_message_args_and_extras(caplog):
    install_log_redaction()
    test_logger = logging.getLogger("tests.log_redaction")

    with caplog.at_level(logging.INFO, logger="tests.log_redaction"):
        test_logger.info(
            "Request started: %s %s",
            "GET",
            f"/r/{TOKEN}",
            extra={"path": f"/api/legal-share/r/{TOKEN}/document/doc"},
        )

    record = caplog.records[-1]
    emitted = _record_text(record)
    assert TOKEN not in emitted
    assert REDACTED_ROOT in record.getMessage()
    assert record.path == f"{REDACTED_API}/document/doc"


def test_preformatted_exception_and_stack_text_are_redacted():
    record = logging.LogRecord("tests.log_redaction", logging.ERROR, __file__, 1, "boom", (), None)
    record.exc_text = f"Traceback ending in Error: GET /r/{TOKEN}"
    record.stack_info = f"Stack frame mentions /api/legal-share/r/{TOKEN}/document/doc"

    redact_log_record(record)

    assert TOKEN not in record.exc_text
    assert REDACTED_ROOT in record.exc_text
    assert TOKEN not in record.stack_info
    assert f"{REDACTED_API}/document/doc" in record.stack_info


def test_log_record_factory_redacts_uvicorn_access_log_shape(caplog):
    install_log_redaction()
    encoded_token = TOKEN.replace(":", "%3A")
    test_logger = logging.getLogger("uvicorn.access")

    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        test_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:12345",
            "GET",
            f"/r/{encoded_token}?download=1",
            "1.1",
            200,
        )

    message = caplog.records[-1].getMessage()
    assert encoded_token not in message
    assert TOKEN not in message
    assert f"{REDACTED_ROOT}?download=1" in message
