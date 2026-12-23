"""
Audit Logger - Document Access and Security Logging
===============================================

Tracks all document access, modifications, and security events.
"""

import ipaddress
import itertools
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from app.core.utc import utc_now

logger = logging.getLogger(__name__)

_SENSITIVE_DETAIL_KEYS = {
    "ip",
    "ipaddress",
    "clienthost",
    "remoteaddr",
    "remoteaddress",
    "xforwardedfor",
    "forwardedfor",
    "useragent",
    "useragentstring",
    "deviceinfo",
    "devicefingerprint",
    "filename",
    "originalfilename",
    "documentfilename",
    "documentname",
    "path",
    "filepath",
    "fullpath",
    "storagepath",
    "sourcepath",
    "destinationpath",
    "content",
    "filecontent",
    "documentcontent",
    "extractedcontent",
    "extracteddata",
    "extractedtext",
    "ocrtext",
    "rawtext",
    "documenttext",
    "text",
    "transcript",
}
_IP_CANDIDATE_RE = re.compile(r"(?<![0-9A-Fa-f:.])[0-9A-Fa-f:.]*(?:[.:][0-9A-Fa-f:.]*){2,}(?![0-9A-Fa-f:.])")
_MAX_AUDIT_TEXT_LENGTH = 500


def _normalized_detail_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _is_sensitive_detail_key(key: Any) -> bool:
    return _normalized_detail_key(key) in _SENSITIVE_DETAIL_KEYS


def _iter_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _iter_strings(child)
    elif isinstance(value, (list, tuple, set)):
        for child in value:
            yield from _iter_strings(child)


def _collect_sensitive_strings(value: Any, sensitive_strings: set[str]):
    if isinstance(value, dict):
        for key, child in value.items():
            if _is_sensitive_detail_key(key):
                sensitive_strings.update(_iter_strings(child))
            else:
                _collect_sensitive_strings(child, sensitive_strings)
    elif isinstance(value, (list, tuple, set)):
        for child in value:
            _collect_sensitive_strings(child, sensitive_strings)


def _redact_ip_literals(text: str) -> str:
    def replace_candidate(match: re.Match) -> str:
        candidate = match.group(0)
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            return candidate
        return "[withheld-ip]"

    return _IP_CANDIDATE_RE.sub(replace_candidate, text)


def _sanitize_audit_text(text: str | None, sensitive_strings: set[str] | None = None) -> str | None:
    if text is None:
        return None

    sanitized = str(text)
    terms = {
        term
        for term in (sensitive_strings or set())
        if isinstance(term, str) and term and term.lower() not in {"unknown", "none", "null"}
    }
    for term in sorted(terms, key=len, reverse=True):
        sanitized = sanitized.replace(term, "[withheld]")
    sanitized = _redact_ip_literals(sanitized)
    if len(sanitized) > _MAX_AUDIT_TEXT_LENGTH:
        sanitized = f"{sanitized[:497]}..."
    return sanitized


def _sanitize_audit_value(value: Any, sensitive_strings: set[str]) -> Any:
    if isinstance(value, dict):
        sanitized = {}
        for key, child in value.items():
            if _is_sensitive_detail_key(key):
                continue
            sanitized[key] = _sanitize_audit_value(child, sensitive_strings)
        return sanitized
    if isinstance(value, (list, tuple, set)):
        return [_sanitize_audit_value(child, sensitive_strings) for child in value]
    if isinstance(value, str):
        return _sanitize_audit_text(value, sensitive_strings)
    return value


def _sanitize_audit_details(
    details: dict[str, Any] | None, sensitive_strings: set[str] | None = None
) -> tuple[dict[str, Any], set[str]]:
    if not isinstance(details, dict):
        return {}, set()

    collected_strings: set[str] = set(sensitive_strings or set())
    _collect_sensitive_strings(details, collected_strings)
    sanitized = _sanitize_audit_value(details, collected_strings)
    return sanitized, collected_strings


class AuditEventType(Enum):
    """Types of audit events."""

    DOCUMENT_UPLOAD = "document_upload"
    DOCUMENT_DOWNLOAD = "document_download"
    DOCUMENT_VIEW = "document_view"
    DOCUMENT_DELETE = "document_delete"
    DOCUMENT_UPDATE = "document_update"
    DOCUMENT_SHARE = "document_share"
    USER_LOGIN = "user_login"
    USER_LOGOUT = "user_logout"
    SECURITY_VIOLATION = "security_violation"
    FILE_VALIDATION_FAILURE = "file_validation_failure"
    TOKEN_REFRESH = "token_refresh"
    STORAGE_ACCESS = "storage_access"
    SYSTEM_ERROR = "system_error"


class AuditSeverity(Enum):
    """Severity levels for audit events."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass
class AuditEvent:
    """Audit event record."""

    event_type: AuditEventType
    user_id: str | None
    timestamp: datetime
    severity: AuditSeverity
    ip_address: str | None
    user_agent: str | None
    resource_id: str | None
    resource_type: str | None
    action: str
    details: dict[str, Any]
    success: bool
    error_message: str | None = None

    def __post_init__(self):
        """Remove never-collected data before the event can be stored or exported."""
        sensitive_strings = {value for value in (self.ip_address, self.user_agent) if isinstance(value, str) and value}
        sanitized_details, detail_sensitive_strings = _sanitize_audit_details(self.details, sensitive_strings)
        sensitive_strings.update(detail_sensitive_strings)

        self.ip_address = None
        self.user_agent = None
        self.details = sanitized_details
        self.error_message = _sanitize_audit_text(self.error_message, sensitive_strings)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for logging."""
        return {
            "event_type": self.event_type.value,
            "user_id": self.user_id,
            "timestamp": self.timestamp.isoformat(),
            "severity": self.severity.value,
            "resource_id": self.resource_id,
            "resource_type": self.resource_type,
            "action": self.action,
            "details": self.details,
            "success": self.success,
            "error_message": self.error_message,
        }


_SHARED_AUDIT_LOGGER_NAME = "semptify.audit"
_INSTANCE_LOGGER_COUNTER = itertools.count(1)


class AuditLogger:
    """Centralized audit logging system."""

    def __init__(self, log_file: str | None = None):
        uses_shared_logger = log_file is None
        self.log_file = log_file or "logs/audit.log"
        self.events: list[AuditEvent] = []
        self.max_events = 10000  # Keep last 10k events in memory

        # Ensure log directory exists
        os.makedirs(os.path.dirname(self.log_file), exist_ok=True)

        if uses_shared_logger:
            logger_name = _SHARED_AUDIT_LOGGER_NAME
        else:
            logger_name = f"{_SHARED_AUDIT_LOGGER_NAME}.instance.{next(_INSTANCE_LOGGER_COUNTER)}"

        # Setup audit logger
        self.logger = logging.getLogger(logger_name)
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = uses_shared_logger

        log_path = os.path.abspath(self.log_file)
        handler = next(
            (
                existing
                for existing in self.logger.handlers
                if isinstance(existing, logging.FileHandler) and os.path.abspath(existing.baseFilename) == log_path
            ),
            None,
        )
        if handler is None:
            # Create file handler
            handler = logging.FileHandler(self.log_file)
            handler.setLevel(logging.INFO)

            # Create formatter
            formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
            handler.setFormatter(formatter)

            # Add handler to logger
            self.logger.addHandler(handler)

    def log_event(self, event: AuditEvent):
        """Log an audit event."""
        # Add to memory
        self.events.append(event)

        # Trim memory if needed
        if len(self.events) > self.max_events:
            self.events = self.events[-self.max_events :]

        # Log to file
        log_message = json.dumps(event.to_dict())

        if event.severity == AuditSeverity.CRITICAL:
            self.logger.critical(log_message)
        elif event.severity == AuditSeverity.HIGH:
            self.logger.error(log_message)
        elif event.severity == AuditSeverity.MEDIUM:
            self.logger.warning(log_message)
        else:
            self.logger.info(log_message)

    def document_uploaded(
        self,
        user_id: str,
        document_id: str,
        filename: str,
        file_size: int,
        file_type: str,
        ip_address: str,
        user_agent: str,
        success: bool = True,
        error: str = None,
    ):
        """Log document upload event."""
        event = AuditEvent(
            event_type=AuditEventType.DOCUMENT_UPLOAD,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.MEDIUM,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=document_id,
            resource_type="document",
            action="upload",
            details={"file_size": file_size, "file_type": file_type},
            success=success,
            error_message=_sanitize_audit_text(error, {filename}),
        )
        self.log_event(event)

    def document_downloaded(
        self,
        user_id: str,
        document_id: str,
        filename: str,
        ip_address: str,
        user_agent: str,
        success: bool = True,
        error: str = None,
    ):
        """Log document download event."""
        event = AuditEvent(
            event_type=AuditEventType.DOCUMENT_DOWNLOAD,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.MEDIUM,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=document_id,
            resource_type="document",
            action="download",
            details={},
            success=success,
            error_message=_sanitize_audit_text(error, {filename}),
        )
        self.log_event(event)

    def document_viewed(self, user_id: str, document_id: str, filename: str, ip_address: str, user_agent: str):
        """Log document view event."""
        event = AuditEvent(
            event_type=AuditEventType.DOCUMENT_VIEW,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.LOW,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=document_id,
            resource_type="document",
            action="view",
            details={},
            success=True,
        )
        self.log_event(event)

    def document_deleted(
        self,
        user_id: str,
        document_id: str,
        filename: str,
        ip_address: str,
        user_agent: str,
        success: bool = True,
        error: str = None,
    ):
        """Log document deletion event."""
        event = AuditEvent(
            event_type=AuditEventType.DOCUMENT_DELETE,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.HIGH,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=document_id,
            resource_type="document",
            action="delete",
            details={},
            success=success,
            error_message=_sanitize_audit_text(error, {filename}),
        )
        self.log_event(event)

    def file_validation_failed(
        self, user_id: str, filename: str, error_message: str, security_risk: str, ip_address: str, user_agent: str
    ):
        """Log file validation failure."""
        sanitized_error = _sanitize_audit_text(error_message, {filename})
        event = AuditEvent(
            event_type=AuditEventType.FILE_VALIDATION_FAILURE,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.HIGH,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=None,
            resource_type="file",
            action="validation_failed",
            details={"security_risk": security_risk, "validation_error": sanitized_error},
            success=False,
            error_message=sanitized_error,
        )
        self.log_event(event)

    def security_violation(
        self,
        user_id: str,
        violation_type: str,
        details: dict[str, Any],
        ip_address: str,
        user_agent: str,
        severity: AuditSeverity = AuditSeverity.HIGH,
    ):
        """Log security violation."""
        event = AuditEvent(
            event_type=AuditEventType.SECURITY_VIOLATION,
            user_id=user_id,
            timestamp=utc_now(),
            severity=severity,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=None,
            resource_type="security",
            action="violation",
            details={"violation_type": violation_type, **details},
            success=False,
        )
        self.log_event(event)

    def user_login(
        self, user_id: str, provider: str, ip_address: str, user_agent: str, success: bool = True, error: str = None
    ):
        """Log user login event."""
        event = AuditEvent(
            event_type=AuditEventType.USER_LOGIN,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.MEDIUM,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=None,
            resource_type="user",
            action="login",
            details={"provider": provider},
            success=success,
            error_message=error,
        )
        self.log_event(event)

    def user_logout(self, user_id: str, ip_address: str, user_agent: str):
        """Log user logout event."""
        event = AuditEvent(
            event_type=AuditEventType.USER_LOGOUT,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.LOW,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=None,
            resource_type="user",
            action="logout",
            details={},
            success=True,
        )
        self.log_event(event)

    def token_refreshed(self, user_id: str, provider: str, success: bool = True, error: str = None):
        """Log token refresh event."""
        event = AuditEvent(
            event_type=AuditEventType.TOKEN_REFRESH,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.MEDIUM,
            ip_address=None,
            user_agent=None,
            resource_id=None,
            resource_type="token",
            action="refresh",
            details={"provider": provider},
            success=success,
            error_message=error,
        )
        self.log_event(event)

    def system_error(self, error_message: str, context: dict[str, Any], user_id: str = None):
        """Log system error."""
        event = AuditEvent(
            event_type=AuditEventType.SYSTEM_ERROR,
            user_id=user_id,
            timestamp=utc_now(),
            severity=AuditSeverity.HIGH,
            ip_address=None,
            user_agent=None,
            resource_id=None,
            resource_type="system",
            action="error",
            details={"error_message": error_message, **context},
            success=False,
            error_message=error_message,
        )
        self.log_event(event)

    def get_user_events(self, user_id: str, limit: int = 100) -> list[AuditEvent]:
        """Get events for a specific user."""
        user_events = [event for event in self.events if event.user_id == user_id]
        return user_events[-limit:]

    def get_document_events(self, document_id: str, limit: int = 100) -> list[AuditEvent]:
        """Get events for a specific document."""
        doc_events = [event for event in self.events if event.resource_id == document_id]
        return doc_events[-limit:]

    def get_security_events(self, severity: AuditSeverity | None = None, limit: int = 100) -> list[AuditEvent]:
        """Get security events."""
        security_events = [event for event in self.events if event.event_type == AuditEventType.SECURITY_VIOLATION]

        if severity:
            security_events = [event for event in security_events if event.severity == severity]

        return security_events[-limit:]

    def get_events_by_type(self, event_type: AuditEventType, limit: int = 100) -> list[AuditEvent]:
        """Get events by type."""
        typed_events = [event for event in self.events if event.event_type == event_type]
        return typed_events[-limit:]

    def export_events(
        self, start_time: datetime | None = None, end_time: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Export events for compliance reporting."""
        events = self.events

        # Filter by time range
        if start_time:
            events = [event for event in events if event.timestamp >= start_time]
        if end_time:
            events = [event for event in events if event.timestamp <= end_time]

        return [event.to_dict() for event in events]

    def get_audit_summary(self, user_id: str | None = None) -> dict[str, Any]:
        """Get audit summary statistics."""
        events = self.events

        if user_id:
            events = [event for event in events if event.user_id == user_id]

        # Count by event type
        event_counts = {}
        for event in events:
            event_type = event.event_type.value
            event_counts[event_type] = event_counts.get(event_type, 0) + 1

        # Count by severity
        severity_counts = {}
        for event in events:
            severity = event.severity.value
            severity_counts[severity] = severity_counts.get(severity, 0) + 1

        # Success rate
        total_events = len(events)
        successful_events = len([event for event in events if event.success])
        success_rate = (successful_events / total_events * 100) if total_events > 0 else 0

        return {
            "total_events": total_events,
            "event_counts": event_counts,
            "severity_counts": severity_counts,
            "success_rate": success_rate,
            "time_range": {
                "earliest": min([event.timestamp for event in events]).isoformat() if events else None,
                "latest": max([event.timestamp for event in events]).isoformat() if events else None,
            },
        }


# Global audit logger instance
audit_logger = AuditLogger()


def get_audit_logger() -> AuditLogger:
    """Get the global audit logger instance."""
    return audit_logger


# Helper functions for common audit operations
def log_document_upload(
    user_id: str,
    document_id: str,
    filename: str,
    file_size: int,
    file_type: str,
    ip_address: str,
    user_agent: str,
    success: bool = True,
    error: str = None,
):
    """Log document upload."""
    audit_logger.document_uploaded(
        user_id, document_id, filename, file_size, file_type, ip_address, user_agent, success, error
    )


def log_document_access(user_id: str, document_id: str, filename: str, action: str, ip_address: str, user_agent: str):
    """Log document access (view/download)."""
    if action == "download":
        audit_logger.document_downloaded(user_id, document_id, filename, ip_address, user_agent)
    else:
        audit_logger.document_viewed(user_id, document_id, filename, ip_address, user_agent)


def log_security_event(
    user_id: str, event_type: str, details: dict[str, Any], ip_address: str, user_agent: str, severity: str = "high"
):
    """Log security event."""
    severity_enum = AuditSeverity[severity.upper()]
    audit_logger.security_violation(user_id, event_type, details, ip_address, user_agent, severity_enum)
