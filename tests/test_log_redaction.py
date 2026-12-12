"""Regression coverage for bearer/OAuth credential log redaction."""

import json
import logging
import sys

from starlette.requests import Request
from starlette.responses import Response

from app.core.log_redaction import (
    REDACTED_PATH_SEGMENT,
    install_log_redaction,
    redact_credential_material,
    redact_log_record,
)
from app.core.logging_middleware import RequestLoggingMiddleware

TOKEN = "user_test:secret-token_1234567890abcdef"
DC_TOKEN = "GUowner123:dc-share-secret_1234567890abcdef"
OAUTH_TOKEN = "ya29.synthetic-access-token_1234567890abcdef"
OAUTH_CODE = "4/synthetic-oauth-code_1234567890"
REDACTED_ROOT = f"/r/{REDACTED_PATH_SEGMENT}"
REDACTED_API = f"/api/legal-share/r/{REDACTED_PATH_SEGMENT}"
REDACTED_DC = f"/api/dc/shared/{REDACTED_PATH_SEGMENT}"


def _request(path: str) -> Request:
    raw_path, _, query_string = path.partition("?")
    scope = {
        "type": "http",
        "method": "GET",
        "path": raw_path,
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "query_string": query_string.encode("ascii"),
        "server": ("test", 80),
        "scheme": "http",
    }
    return Request(scope)


def _record_text(record: logging.LogRecord) -> str:
    extras = "\n".join(f"{key}={value!r}" for key, value in sorted(record.__dict__.items()))
    return f"{record.getMessage()}\n{extras}"


def _patch_analytics(monkeypatch):
    analytics_calls = []

    def fake_track_api_request(**kwargs):
        analytics_calls.append(kwargs)

    monkeypatch.setattr("app.core.analytics_engine.track_api_request", fake_track_api_request)
    return analytics_calls


def test_redacts_bearer_token_path_segments():
    cases = [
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
        (f"/api/dc/shared/{DC_TOKEN}", REDACTED_DC),
        (f"/api/dc/shared/{DC_TOKEN}/content", f"{REDACTED_DC}/content"),
        (f"GET /api/dc/shared/{DC_TOKEN}/content HTTP/1.1", f"GET {REDACTED_DC}/content HTTP/1.1"),
        (f"https://semptify.org/api/dc/shared/{DC_TOKEN}?download=1", f"https://semptify.org{REDACTED_DC}?download=1"),
        ("/api/dc/shares", "/api/dc/shares"),
        (REDACTED_DC, REDACTED_DC),
    ]
    for raw, expected in cases:
        assert redact_credential_material(raw) == expected, raw


def test_redacts_sensitive_query_assignments_without_hiding_safe_params():
    cases = [
        (
            f"access_token={OAUTH_TOKEN}&download=1",
            f"access_token={REDACTED_PATH_SEGMENT}&download=1",
        ),
        (
            f"/api/vault/document/doc123/content?access_token={OAUTH_TOKEN}&download=1",
            f"/api/vault/document/doc123/content?access_token={REDACTED_PATH_SEGMENT}&download=1",
        ),
        (
            f"access%5Ftoken={OAUTH_TOKEN}&download=1",
            f"access%5Ftoken={REDACTED_PATH_SEGMENT}&download=1",
        ),
        (
            f"code={OAUTH_CODE}&state=MN",
            f"code={REDACTED_PATH_SEGMENT}&state=MN",
        ),
        (
            f"refresh_token={OAUTH_TOKEN}",
            f"refresh_token={REDACTED_PATH_SEGMENT}",
        ),
        (
            f"function_token={OAUTH_TOKEN}&view=true",
            f"function_token={REDACTED_PATH_SEGMENT}&view=true",
        ),
        (
            "document_type=lease&state=MN&download=1",
            "document_type=lease&state=MN&download=1",
        ),
    ]
    for raw, expected in cases:
        assert redact_credential_material(raw) == expected, raw


def test_log_record_redaction_preserves_printf_conversion_tokens():
    """Format-string placeholders are logging syntax, not credential values."""
    assert redact_credential_material("token=%s") == "token=%s"

    fmt = "DC set_type: vault_id=%s type=%r user=%s provider=%s token=%s"
    record = logging.LogRecord(
        "tests.log_redaction",
        logging.INFO,
        __file__,
        1,
        fmt,
        ("vault123", "lease", "GUowner123", "google_drive", "no"),
        None,
    )

    redact_log_record(record)

    assert record.msg == fmt
    assert record.getMessage() == (
        "DC set_type: vault_id=vault123 type='lease' "
        "user=GUowner123 provider=google_drive token=no"
    )

    secret_fmt = "detail=%s token=%s width=%03d"
    secret_record = logging.LogRecord(
        "tests.log_redaction",
        logging.INFO,
        __file__,
        1,
        secret_fmt,
        (f"access_token={OAUTH_TOKEN}", "yes", 7),
        None,
    )

    redact_log_record(secret_record)

    assert secret_record.msg == secret_fmt
    assert secret_record.getMessage() == f"detail=access_token={REDACTED_PATH_SEGMENT} token=yes width=007"

    percent_encoded_record = logging.LogRecord(
        "tests.log_redaction",
        logging.INFO,
        __file__,
        1,
        "access_token=abc%20def",
        (),
        None,
    )

    redact_log_record(percent_encoded_record)

    assert percent_encoded_record.msg == f"access_token={REDACTED_PATH_SEGMENT}"

    hardcoded_record = logging.LogRecord(
        "tests.log_redaction",
        logging.INFO,
        __file__,
        1,
        "access_token=hardcoded-credential token=%s",
        ("yes",),
        None,
    )

    redact_log_record(hardcoded_record)

    assert hardcoded_record.msg == f"access_token={REDACTED_PATH_SEGMENT} token=%s"
    assert hardcoded_record.getMessage() == f"access_token={REDACTED_PATH_SEGMENT} token=yes"

    named_record = logging.LogRecord(
        "tests.log_redaction",
        logging.INFO,
        __file__,
        1,
        "detail=%(detail)s token=%(token_state)s",
        {"detail": "yes", "token_state": "present"},
        None,
    )

    redact_log_record(named_record)

    assert named_record.msg == "detail=%(detail)s token=%(token_state)s"
    assert named_record.getMessage() == "detail=yes token=present"


def test_redacts_structured_credentials_authorization_and_is_idempotent():
    raw_json = f'{{"access_token": "{OAUTH_TOKEN}", "download": "1", "code": "{OAUTH_CODE}"}}'
    redacted_json = redact_credential_material(raw_json)
    assert OAUTH_TOKEN not in redacted_json
    assert OAUTH_CODE not in redacted_json
    assert f'"access_token": "{REDACTED_PATH_SEGMENT}"' in redacted_json
    assert '"download": "1"' in redacted_json

    raw_dict = f"{{'refresh_token': '{OAUTH_TOKEN}', 'download': '1'}}"
    redacted_dict = redact_credential_material(raw_dict)
    assert OAUTH_TOKEN not in redacted_dict
    assert f"'refresh_token': '{REDACTED_PATH_SEGMENT}'" in redacted_dict

    assert redact_credential_material(f"Authorization: Bearer {OAUTH_TOKEN}") == (
        f"Authorization: Bearer {REDACTED_PATH_SEGMENT}"
    )

    raw = (
        f"/api/dc/shared/{DC_TOKEN}/content?access_token={OAUTH_TOKEN}&download=1 "
        f"Authorization: Bearer {OAUTH_TOKEN}"
    )
    once = redact_credential_material(raw)
    assert redact_credential_material(once) == once


async def test_request_logging_middleware_log_scan_contains_no_reviewer_token(monkeypatch, caplog):
    analytics_calls = _patch_analytics(monkeypatch)
    seen_paths = []

    async def ok_endpoint(request: Request) -> Response:
        seen_paths.append(request.url.path)
        return Response("ok")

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


async def test_request_logging_middleware_log_scan_contains_no_dc_share_token(monkeypatch, caplog):
    analytics_calls = _patch_analytics(monkeypatch)
    seen_paths = []

    async def ok_endpoint(request: Request) -> Response:
        seen_paths.append(request.url.path)
        return Response("ok")

    middleware = RequestLoggingMiddleware(app=None)
    with caplog.at_level(logging.INFO, logger="semptify.requests"):
        response = await middleware.dispatch(_request(f"/api/dc/shared/{DC_TOKEN}/content"), ok_endpoint)

    assert response.status_code == 200
    assert seen_paths == [f"/api/dc/shared/{DC_TOKEN}/content"], "middleware must not rewrite share transport"

    emitted = "\n".join(_record_text(record) for record in caplog.records)
    assert DC_TOKEN not in emitted
    assert f"{REDACTED_DC}/content" in emitted
    assert analytics_calls
    assert analytics_calls[0]["endpoint"] == f"{REDACTED_DC}/content"


async def test_request_logging_middleware_log_scan_contains_no_query_credentials(monkeypatch, caplog):
    analytics_calls = _patch_analytics(monkeypatch)
    seen_queries = []

    async def ok_endpoint(request: Request) -> Response:
        seen_queries.append(str(request.query_params))
        return Response("ok")

    middleware = RequestLoggingMiddleware(app=None)
    path = f"/api/vault/document/doc123/content?access_token={OAUTH_TOKEN}&download=1"
    with caplog.at_level(logging.INFO, logger="semptify.requests"):
        response = await middleware.dispatch(_request(path), ok_endpoint)

    assert response.status_code == 200
    assert seen_queries == [f"access_token={OAUTH_TOKEN}&download=1"], "middleware must not rewrite the request query"

    emitted = "\n".join(_record_text(record) for record in caplog.records)
    assert OAUTH_TOKEN not in emitted
    assert f"access_token={REDACTED_PATH_SEGMENT}&download=1" in emitted
    assert analytics_calls


def test_log_record_factory_redacts_message_args_extras_and_sensitive_mapping_keys(caplog):
    install_log_redaction()
    test_logger = logging.getLogger("tests.log_redaction")

    with caplog.at_level(logging.INFO, logger="tests.log_redaction"):
        test_logger.info(
            "Request started: %s %s",
            "GET",
            f"/r/{TOKEN}",
            extra={
                "path": f"/api/legal-share/r/{TOKEN}/document/doc",
                "query": f"access_token={OAUTH_TOKEN}&download=1",
                "headers": {"authorization": f"Bearer {OAUTH_TOKEN}", "user-agent": "pytest"},
                "payload": {"access_token": OAUTH_TOKEN, "nested": {"oauth_code": OAUTH_CODE, "state": "MN"}},
            },
        )

    record = caplog.records[-1]
    emitted = _record_text(record)
    assert TOKEN not in emitted
    assert OAUTH_TOKEN not in emitted
    assert OAUTH_CODE not in emitted
    assert REDACTED_ROOT in record.getMessage()
    assert record.path == f"{REDACTED_API}/document/doc"
    assert record.query == f"access_token={REDACTED_PATH_SEGMENT}&download=1"
    assert record.headers["authorization"] == REDACTED_PATH_SEGMENT
    assert record.headers["user-agent"] == "pytest"
    assert record.payload["access_token"] == REDACTED_PATH_SEGMENT
    assert record.payload["nested"]["oauth_code"] == REDACTED_PATH_SEGMENT
    assert record.payload["nested"]["state"] == "MN"


def test_exception_text_and_persistence_formatters_are_redacted():
    from app.core.logging_config import JSONFormatter
    from app.core.logging_service import _make_log_entry

    try:
        raise RuntimeError(f"GET /api/dc/shared/{DC_TOKEN} failed access_token={OAUTH_TOKEN}")
    except RuntimeError:
        record = logging.LogRecord("tests.log_redaction", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())

    redact_log_record(record)

    assert DC_TOKEN not in record.exc_text
    assert OAUTH_TOKEN not in record.exc_text
    assert REDACTED_DC in record.exc_text
    assert f"access_token={REDACTED_PATH_SEGMENT}" in record.exc_text
    assert record.exc_info is None

    formatted = JSONFormatter().format(record)
    assert DC_TOKEN not in formatted
    assert OAUTH_TOKEN not in formatted
    assert REDACTED_DC in formatted
    assert f"access_token={REDACTED_PATH_SEGMENT}" in formatted

    entry = _make_log_entry(record)
    entry_text = json.dumps(entry, default=str)
    assert DC_TOKEN not in entry_text
    assert OAUTH_TOKEN not in entry_text
    assert REDACTED_DC in entry["exception"]
    assert f"access_token={REDACTED_PATH_SEGMENT}" in entry["exception"]

    preformatted = logging.LogRecord("tests.log_redaction", logging.ERROR, __file__, 1, "boom", (), None)
    preformatted.exc_text = f"Traceback ending in Error: GET /r/{TOKEN}"
    preformatted.stack_info = f"Stack frame mentions /api/legal-share/r/{TOKEN}/document/doc"
    redact_log_record(preformatted)
    assert TOKEN not in preformatted.exc_text
    assert TOKEN not in preformatted.stack_info
    assert REDACTED_ROOT in preformatted.exc_text
    assert f"{REDACTED_API}/document/doc" in preformatted.stack_info


def test_log_record_factory_redacts_uvicorn_access_log_shapes(caplog):
    install_log_redaction()
    encoded_legal_token = TOKEN.replace(":", "%3A")
    encoded_dc_token = DC_TOKEN.replace(":", "%3A")
    test_logger = logging.getLogger("uvicorn.access")

    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        test_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:12345",
            "GET",
            f"/r/{encoded_legal_token}?download=1",
            "1.1",
            200,
        )
        test_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:12345",
            "GET",
            f"/api/dc/shared/{encoded_dc_token}/content?access_token={OAUTH_TOKEN}&download=1",
            "1.1",
            200,
        )

    legal_message = caplog.records[-2].getMessage()
    assert encoded_legal_token not in legal_message
    assert TOKEN not in legal_message
    assert f"{REDACTED_ROOT}?download=1" in legal_message

    dc_message = caplog.records[-1].getMessage()
    assert encoded_dc_token not in dc_message
    assert DC_TOKEN not in dc_message
    assert OAUTH_TOKEN not in dc_message
    assert f"{REDACTED_DC}/content?access_token={REDACTED_PATH_SEGMENT}&download=1" in dc_message


async def test_dc_shared_error_log_scans_contain_no_bare_share_token(monkeypatch, caplog):
    import importlib

    # importlib.import_module returns sys.modules[...] — the real module object.
    # `from app.modules.document_center import router` instead resolves the
    # package attribute, which the package __init__ shadows with the APIRouter.
    dc_router = importlib.import_module("app.modules.document_center.router")
    from app.services import document_share_store

    install_log_redaction()

    calls = []

    async def resolve_boom(_token):
        calls.append(_token)
        raise RuntimeError(f"synthetic share failure {len(calls)}")

    monkeypatch.setattr(dc_router, "_auth", lambda _request: "GUrecipient")
    monkeypatch.setattr(document_share_store, "resolve_share", resolve_boom)

    with caplog.at_level(logging.ERROR, logger=dc_router.logger.name):
        metadata_response = await dc_router.dc_shared_document(DC_TOKEN, _request(f"/api/dc/shared/{DC_TOKEN}"))
        content_response = await dc_router.dc_shared_document_content(
            DC_TOKEN, _request(f"/api/dc/shared/{DC_TOKEN}/content")
        )

    assert metadata_response.status_code == 500
    assert content_response.status_code == 500
    assert calls == [DC_TOKEN, DC_TOKEN], "endpoint transport still receives the original bearer token"
    emitted = "\n".join(_record_text(record) for record in caplog.records)
    assert DC_TOKEN not in emitted
    assert "synthetic share failure 1" in emitted
    assert "synthetic share failure 2" in emitted
