"""Structural redaction for credential material embedded in request logs.

Share links intentionally carry bearer tokens in URL path segments, and a few
storage-provider compatibility endpoints still accept OAuth material in query
parameters. Those transports must keep working, but credential values must
never be persisted in application, root, buffering, or uvicorn access logs.

This module also provides class-only exception formatting for storage and
provider failure paths. Exception messages and tracebacks can contain tenant
filenames, cloud paths, bearer tokens, or host details; logs may carry exception
classes and correlation IDs, never raw exception text.
"""

import logging
import re
import traceback
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote

from app.core.id_gen import make_id

REDACTED_CREDENTIAL = "[redacted]"
# Backwards-compatible name used by the original Legal Share redaction change.
REDACTED_PATH_SEGMENT = REDACTED_CREDENTIAL

_REVIEWER_PATH_RE = re.compile(
    r"(?P<prefix>(?:/api/legal-share)?/r/)"
    r"(?P<token>[^\s/?#\"'\]\[()}<>,;]+)"
)
_DC_SHARED_PATH_RE = re.compile(
    r"(?P<prefix>/api/dc/shared/)"
    r"(?P<token>[^\s/?#\"'\]\[()}<>,;]+)"
)

# Query/form-style assignments: access_token=...&download=1.  The key is
# matched first and the value is replaced only when the key names credential
# material, so ordinary query parameters remain useful in logs.
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?P<key>(?<![A-Za-z0-9_])[A-Za-z%][A-Za-z0-9_.%\-]*)"
    r"(?P<sep>=(?![=]))"
    r"(?P<value>[^\s&#;,}\]\[\)\"']+)",
    re.IGNORECASE,
)
_PRINTF_CONVERSION_RE = re.compile(
    r"%"
    r"(?:\([^)]+\))?"
    r"[#0\- +]*"
    r"(?:\*|\d+)?"
    r"(?:\.(?:\*|\d+))?"
    r"[hlL]?"
    r"[diouxXeEfFgGcrsa]"
)

# JSON/Python-dict string forms: "access_token": "..." or
# 'refresh_token': '...'. Structured extras are stringified by some formatters,
# so key-aware redaction has to cover this representation too.
_SENSITIVE_STRUCTURED_VALUE_RE = re.compile(
    r"(?P<prefix>(?P<keyquote>[\"'])(?P<key>[A-Za-z][A-Za-z0-9_.-]*)(?P=keyquote)\s*:\s*)"
    r"(?P<valuequote>[\"'])(?P<value>[^\"']*)(?P=valuequote)",
    re.IGNORECASE,
)

_AUTHORIZATION_SCHEME_RE = re.compile(
    r"(?P<prefix>\b(?:Bearer|Basic)\s+)"
    r"(?P<token>[^\s\"',;\]\[\)}<>]+)",
    re.IGNORECASE,
)

# OAuth `state` is deliberately absent: it is not a redeemable credential by
# itself and `state` is also a common non-secret jurisdiction filter. The
# redeemable authorization `code` is included.
_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "access_token",
        "refresh_token",
        "id_token",
        "token",
        "auth_token",
        "bearer_token",
        "share_token",
        "function_token",
        "storage_token",
        "session_token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "sharetoken",
        "functiontoken",
        "code",
        "auth_code",
        "authorization_code",
        "oauth_code",
        "client_secret",
        "clientsecret",
        "client_assertion",
        "assertion",
        "api_key",
        "apikey",
        "x_api_key",
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "authorization",
        "proxy_authorization",
        "oauth_verifier",
        "sig",
        "signature",
        "credential",
        "credentials",
        "cookie",
        "set_cookie",
        "sessionid",
        "session_id",
        "secret_key",
        "private_key",
        "device_key",
        "bearer",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "_token",
    "_secret",
    "_api_key",
    "_apikey",
    "_password",
    "_passwd",
    "_pwd",
    "_credential",
    "_credentials",
    "_assertion",
    "_key",
)


def safe_exception_log_details(exc: Exception, *, error_id: str | None = None) -> str:
    """Return class-only exception details safe to persist in application logs.

    The returned string deliberately omits ``str(exc)``, exception arguments,
    filenames, provider paths, URLs, host details, and tracebacks. ``error_id``
    correlates the failure across log lines without exposing user-visible or
    provider-controlled data.
    """
    correlation_id = error_id or make_id("err")
    cause = exc.__cause__ or exc.__context__
    cause_type = type(cause).__name__ if cause else None
    raw_status = getattr(exc, "status_code", None)
    http_status = raw_status if isinstance(raw_status, int) else None
    return (
        f"error_id={correlation_id} "
        f"exception_type={type(exc).__name__} "
        f"cause_type={cause_type} "
        f"http_status={http_status}"
    )


def is_sensitive_credential_key(key: Any) -> bool:
    """Return True when a query/header/structured-data key names credential material."""
    normalized = unquote(str(key)).lower().replace("-", "_").replace(".", "_")
    return normalized in _SENSITIVE_EXACT_KEYS or normalized.endswith(_SENSITIVE_KEY_SUFFIXES)


def _replace_path_token(match: re.Match[str]) -> str:
    return f"{match.group('prefix')}{REDACTED_CREDENTIAL}"


def _replace_sensitive_assignment(match: re.Match[str]) -> str:
    if not is_sensitive_credential_key(match.group("key")):
        return match.group(0)
    if _PRINTF_CONVERSION_RE.fullmatch(match.group("value")):
        return match.group(0)
    return f"{match.group('key')}{match.group('sep')}{REDACTED_CREDENTIAL}"


def _replace_sensitive_structured_value(match: re.Match[str]) -> str:
    if not is_sensitive_credential_key(match.group("key")):
        return match.group(0)
    quote = match.group("valuequote")
    return f"{match.group('prefix')}{quote}{REDACTED_CREDENTIAL}{quote}"


def _replace_authorization_scheme(match: re.Match[str]) -> str:
    return f"{match.group('prefix')}{REDACTED_CREDENTIAL}"


def redact_credential_material(value: str) -> str:
    """Redact bearer/OAuth credential material in a log-facing string.

    Route shapes and non-sensitive query parameters are preserved for
    debugging: ``/api/dc/shared/[redacted]/content`` and
    ``access_token=[redacted]&download=1`` still explain what happened without
    retaining values that can replay a share or storage session.
    """
    if not value:
        return value

    redacted = _REVIEWER_PATH_RE.sub(_replace_path_token, value)
    redacted = _DC_SHARED_PATH_RE.sub(_replace_path_token, redacted)
    redacted = _SENSITIVE_ASSIGNMENT_RE.sub(_replace_sensitive_assignment, redacted)
    redacted = _SENSITIVE_STRUCTURED_VALUE_RE.sub(_replace_sensitive_structured_value, redacted)
    return _AUTHORIZATION_SCHEME_RE.sub(_replace_authorization_scheme, redacted)


def _redact_logging_format_string(value: str) -> str:
    """Redact literal credential material while keeping printf conversion tokens intact."""
    pieces: list[str] = []
    literal_start = 0
    for match in _PRINTF_CONVERSION_RE.finditer(value):
        pieces.append(redact_credential_material(value[literal_start : match.start()]))
        pieces.append(match.group(0))
        literal_start = match.end()
    pieces.append(redact_credential_material(value[literal_start:]))
    return "".join(pieces)


def safe_exception_log_details(exc: Exception, *, error_id: str | None = None) -> str:
    """Return class-only exception details safe to persist in application logs.

    The returned string deliberately omits ``str(exc)``, exception arguments,
    filenames, provider paths, URLs, host details, and tracebacks.  ``error_id``
    correlates the failure across log lines without exposing user-visible or
    provider-controlled data.
    """
    correlation_id = error_id or make_id("err")
    cause = exc.__cause__ or exc.__context__
    cause_type = type(cause).__name__ if cause else None
    raw_status = getattr(exc, "status_code", None)
    http_status = raw_status if isinstance(raw_status, int) else None
    return (
        f"error_id={correlation_id} "
        f"exception_type={type(exc).__name__} "
        f"cause_type={cause_type} "
        f"http_status={http_status}"
    )


def redact_legal_share_tokens(value: str) -> str:
    """Backward-compatible wrapper for the original reviewer-token helper.

    New callers should use :func:`redact_credential_material`; this name is
    retained because middleware and tests written for task-f22253cf import it.
    """
    return redact_credential_material(value)


def _redact_value(value: Any) -> Any:
    """Return a redacted copy of common logging value shapes."""
    if isinstance(value, str):
        return redact_credential_material(value)
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, Mapping):
        return {
            key: REDACTED_CREDENTIAL if is_sensitive_credential_key(key) else _redact_value(item)
            for key, item in value.items()
        }
    return value


def redact_log_record(record: logging.LogRecord) -> logging.LogRecord:
    """Redact credential material from a LogRecord before any handler sees it."""
    if isinstance(record.msg, str):
        if record.args:
            record.msg = _redact_logging_format_string(record.msg)
        else:
            record.msg = redact_credential_material(record.msg)
    if record.args:
        record.args = _redact_value(record.args)

    # Handler filters run before Formatter.formatException(), so exc_info
    # would otherwise bypass string redaction when the traceback is rendered.
    # Pre-render it once here and redact the text the formatter will append.
    if record.exc_info:
        if not record.exc_text:
            try:
                record.exc_text = redact_credential_material("".join(traceback.format_exception(*record.exc_info)))
            except Exception:
                # Logging must never crash the request path; leave the original
                # exc_info in place if Python cannot render it.
                pass
        if record.exc_text:
            record.exc_info = None

    for key, value in list(record.__dict__.items()):
        if key in {"msg", "args", "exc_info"}:
            continue
        redacted = _redact_value(value)
        if redacted is not value:
            setattr(record, key, redacted)

    return record


class CredentialRedactionFilter(logging.Filter):
    """Logging filter that redacts credential material before handler formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        redact_log_record(record)
        return True


# Backwards-compatible alias for the task-f22253cf integration point.
LegalShareRedactionFilter = CredentialRedactionFilter


def _has_redaction_filter(filters: list[logging.Filter]) -> bool:
    return any(isinstance(existing, CredentialRedactionFilter) for existing in filters)


def install_log_redaction() -> None:
    """Install process-wide LogRecord redaction once.

    The record factory covers message format strings and positional arguments
    for every logger (including uvicorn's non-propagating access logger).  The
    handler filter covers ``extra`` fields, which Python attaches after record
    creation, before root console/file/buffer handlers format them.
    """
    current_factory = logging.getLogRecordFactory()
    if not getattr(current_factory, "_semptify_log_redaction_factory", False):

        def redacting_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = current_factory(*args, **kwargs)
            return redact_log_record(record)

        redacting_factory._semptify_log_redaction_factory = True  # type: ignore[attr-defined]
        logging.setLogRecordFactory(redacting_factory)

    redaction_filter = CredentialRedactionFilter()
    for handler in logging.getLogger().handlers:
        if not _has_redaction_filter(handler.filters):
            handler.addFilter(redaction_filter)

    uvicorn_access = logging.getLogger("uvicorn.access")
    if not _has_redaction_filter(uvicorn_access.filters):
        uvicorn_access.addFilter(redaction_filter)
    for handler in uvicorn_access.handlers:
        if not _has_redaction_filter(handler.filters):
            handler.addFilter(redaction_filter)
