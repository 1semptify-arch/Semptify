"""Privacy-preserving logging helpers.

Legal Share reviewer links intentionally carry their bearer token in the
``/r/{token}`` path segment.  Those links must keep working, but the token is
the entire reviewer credential and must never be persisted in request logs.

This module also provides class-only exception formatting for storage and
provider failure paths.  Exception messages and tracebacks can contain tenant
filenames, cloud paths, bearer tokens, or host details; logs may carry exception
classes and correlation IDs, never raw exception text.
"""

import logging
import re
from typing import Any

from app.core.id_gen import make_id

REDACTED_PATH_SEGMENT = "[redacted]"

_REVIEWER_PATH_RE = re.compile(
    r"(?P<prefix>(?:/api/legal-share)?/r/)"
    r"(?P<token>[^\s/?#\"'\]\[()}<>,;]+)"
)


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
    """Redact Legal Share reviewer token path segments in *value*.

    The route shape is preserved (``/r/[redacted]`` or
    ``/api/legal-share/r/[redacted]``), including any subpath after the token,
    so logs remain useful for debugging without retaining the credential.
    """
    if not value or "/r/" not in value:
        return value

    def _replace(match: re.Match[str]) -> str:
        return f"{match.group('prefix')}{REDACTED_PATH_SEGMENT}"

    return _REVIEWER_PATH_RE.sub(_replace, value)


def _redact_value(value: Any) -> Any:
    """Return a redacted copy of common logging value shapes."""
    if isinstance(value, str):
        return redact_legal_share_tokens(value)
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    return value


def redact_log_record(record: logging.LogRecord) -> logging.LogRecord:
    """Redact reviewer tokens from a LogRecord before any handler sees it."""
    if isinstance(record.msg, str):
        record.msg = redact_legal_share_tokens(record.msg)
    if record.args:
        record.args = _redact_value(record.args)

    for key, value in list(record.__dict__.items()):
        if key in {"msg", "args", "exc_info"}:
            continue
        redacted = _redact_value(value)
        if redacted is not value:
            setattr(record, key, redacted)

    return record


class LegalShareRedactionFilter(logging.Filter):
    """Logging filter that redacts reviewer tokens before handler formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        redact_log_record(record)
        return True


def _has_redaction_filter(filters: list[logging.Filter]) -> bool:
    return any(isinstance(existing, LegalShareRedactionFilter) for existing in filters)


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

    redaction_filter = LegalShareRedactionFilter()
    for handler in logging.getLogger().handlers:
        if not _has_redaction_filter(handler.filters):
            handler.addFilter(redaction_filter)

    uvicorn_access = logging.getLogger("uvicorn.access")
    if not _has_redaction_filter(uvicorn_access.filters):
        uvicorn_access.addFilter(redaction_filter)
    for handler in uvicorn_access.handlers:
        if not _has_redaction_filter(handler.filters):
            handler.addFilter(redaction_filter)
