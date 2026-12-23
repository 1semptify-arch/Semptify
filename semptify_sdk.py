#!/usr/bin/env python
"""
Semptify SDK - Single File Implementation

A comprehensive Python client for the Semptify 5.0 API.
All functionality in a single file for easy integration.

Usage:
    from semptify_sdk import SemptifyClient

    client = SemptifyClient(
        "http://localhost:8000",
        signed_cookie="<user_id>.<server-issued-signature>",
    )
    doc = client.documents.upload("lease.pdf")
    analysis = client.copilot.analyze_case()
"""

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

import httpx

# =============================================================================
# EXCEPTIONS
# =============================================================================


class SemptifyError(Exception):
    """Base exception for all Semptify SDK errors."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        response_data: dict | None = None,
        request_id: str | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response_data = response_data
        self.request_id = request_id


class AuthenticationError(SemptifyError):
    """Authentication failed."""

    def __init__(self, message: str = "Authentication required", redirect_url: str | None = None, **kwargs):
        kwargs.setdefault("status_code", 401)
        super().__init__(message, **kwargs)
        self.redirect_url = redirect_url


class SemptifyPermissionError(SemptifyError):
    """Permission denied for the authenticated user."""

    def __init__(self, message: str = "Permission denied", required_role: str | None = None, **kwargs):
        kwargs.setdefault("status_code", 403)
        super().__init__(message, **kwargs)
        self.required_role = required_role


class NotFoundError(SemptifyError):
    """Resource not found."""

    def __init__(
        self,
        resource_type: str = "Resource",
        resource_id: str | None = None,
        message: str | None = None,
        **kwargs,
    ):
        if message is None:
            message = f"{resource_type} not found"
            if resource_id:
                message = f"{resource_type} '{resource_id}' not found"
        kwargs.setdefault("status_code", 404)
        super().__init__(message, **kwargs)
        self.resource_type = resource_type
        self.resource_id = resource_id


class ValidationError(SemptifyError):
    """Validation error."""

    def __init__(self, message: str = "Validation error", errors: list | None = None, **kwargs):
        kwargs.setdefault("status_code", 422)
        super().__init__(message, **kwargs)
        self.errors = errors or []


class RateLimitError(SemptifyError):
    """Rate limit exceeded."""

    def __init__(self, message: str, retry_after: int, **kwargs):
        kwargs.setdefault("status_code", 429)
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class ServerError(SemptifyError):
    """Server error."""

    def __init__(self, message: str = "Internal server error", **kwargs):
        kwargs.setdefault("status_code", 500)
        super().__init__(message, **kwargs)


class StorageRequiredError(AuthenticationError):
    """Storage connection required."""

    def __init__(self, message: str, redirect_url: str, **kwargs):
        kwargs.setdefault("status_code", 401)
        super().__init__(message, redirect_url=redirect_url, **kwargs)


class UnsupportedOperationError(SemptifyError):
    """SDK operation has no supported server-side equivalent."""

    pass


# =============================================================================
# DATA MODELS
# =============================================================================


@dataclass
class UserInfo:
    """User information."""

    user_id: str
    provider: str
    email: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    role: str = "user"


@dataclass
class StorageProvider:
    """Storage provider information."""

    id: str
    name: str
    icon: str
    enabled: bool = True
    connected: bool = False


@dataclass
class Document:
    """Document information."""

    id: str
    filename: str
    document_type: str
    file_size: int
    content_type: str
    created_at: datetime | None
    updated_at: datetime | None
    storage_provider: str
    storage_path: str
    metadata: dict[str, Any] | None = None


@dataclass
class IntakeDocument:
    """Canonical vault-first intake result normalized for SDK callers.

    Extraction and issues are count payloads, not detailed server-side
    tenant-content lists.
    """

    id: str
    filename: str
    status: str
    document_type: str | None = None
    vault_id: str | None = None
    extracted_data: dict[str, Any] | None = None
    segments: list[dict[str, Any]] | None = None
    timeline_events: int = 0
    issues_found: int = 0
    message: str | None = None

    def __post_init__(self):
        if self.extracted_data is None:
            self.extracted_data = {}
        if self.segments is None:
            self.segments = []


@dataclass
class TimelineEvent:
    """Timeline event."""

    id: str
    title: str
    description: str
    event_type: str
    event_date: datetime
    created_at: datetime
    is_evidence: bool = False
    metadata: dict[str, Any] | None = None


@dataclass
class Complaint:
    """Complaint information."""

    id: str
    complaint_type: str
    title: str
    description: str
    status: str
    created_at: datetime
    target_agency: str | None = None
    violations: list[str] | None = None


@dataclass
class Briefcase:
    """Briefcase information."""

    id: str
    name: str
    description: str | None = None
    case_type: str | None = None
    status: str = "active"
    item_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class VaultDocument:
    """A certified document in the tenant-owned vault."""

    id: str
    filename: str
    original_filename: str
    file_size: int
    mime_type: str
    sha256_hash: str | None = None
    certificate_id: str | None = None
    uploaded_at: datetime | None = None
    event_date: datetime | None = None
    received_date: datetime | None = None
    document_type: str | None = None
    storage_provider: str = ""
    storage_path: str = ""
    processed: bool = False


# =============================================================================
# BASE HTTP CLIENT
# =============================================================================

AUTH_COOKIE_NAME = "semptify_uid"


def validate_signed_cookie(value: str | None) -> str | None:
    """Validate the external shape of a server-issued auth cookie."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("signed_cookie must be a string")
    user_id, separator, signature = value.rpartition(".")
    if not separator or not user_id or not signature:
        raise ValueError(
            "signed_cookie must be the server-issued semptify_uid value in "
            "'<user_id>.<signature>' form; a raw user ID is not authentication"
        )
    return value


def user_id_from_signed_cookie(value: str | None) -> str | None:
    """Extract the unsigned user-id prefix from a shaped signed cookie."""
    validated = validate_signed_cookie(value)
    if not validated:
        return None
    return validated.rpartition(".")[0]


class BaseClient:
    """Base HTTP client with error handling and authentication."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        timeout: float = 30.0,
        user_id: str | None = None,
        signed_cookie: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.user_id = user_id
        self.signed_cookie = validate_signed_cookie(signed_cookie)
        if self.signed_cookie:
            self.user_id = user_id_from_signed_cookie(self.signed_cookie)
        self._client: httpx.Client | None = None
        self._async_client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.Client:
        """Get or create sync HTTP client."""
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout,
                cookies=self._get_cookies(),
            )
        return self._client

    @client.setter
    def client(self, client: httpx.Client) -> None:
        """Set the sync HTTP client, carrying the auth credential onto it."""
        self._client = client
        self._seed_client_cookies(client)

    def _seed_client_cookies(self, client) -> None:
        """Seed an injected transport client with the current signed cookie.

        The credential belongs to the SDK client, not to whichever transport
        is attached — swapping transports must never silently drop auth.
        """
        if client is not None and self.signed_cookie:
            client.cookies.delete(AUTH_COOKIE_NAME)
            client.cookies.set(AUTH_COOKIE_NAME, self.signed_cookie, path="/")

    @property
    def async_client(self) -> httpx.AsyncClient:
        """Get or create async HTTP client."""
        if self._async_client is None:
            self._async_client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                cookies=self._get_cookies(),
            )
        return self._async_client

    @async_client.setter
    def async_client(self, client: httpx.AsyncClient) -> None:
        """Set the async HTTP client, carrying the auth credential onto it."""
        self._async_client = client
        self._seed_client_cookies(client)

    def _get_cookies(self) -> dict[str, str]:
        """Get authentication cookies.

        A raw ``user_id`` is deliberately never copied into ``semptify_uid``:
        the server only accepts the HMAC-signed value it issued itself.
        """
        if self.signed_cookie:
            return {AUTH_COOKIE_NAME: self.signed_cookie}
        return {}

    def set_signed_cookie(self, signed_cookie: str | None) -> None:
        """Set or clear the server-issued signed authentication cookie."""
        validated = validate_signed_cookie(signed_cookie)
        self.signed_cookie = validated
        if validated:
            self.user_id = user_id_from_signed_cookie(validated)

        for client in (self._client, self._async_client):
            if client is None:
                continue
            client.cookies.delete(AUTH_COOKIE_NAME)
            if validated:
                client.cookies.set(AUTH_COOKIE_NAME, validated, path="/")

    def set_user_id(self, user_id: str | None) -> None:
        """Set non-authenticating user metadata.

        Retained for compatibility with older client code. It does not
        authenticate the client and never writes ``semptify_uid``. Use
        ``set_signed_cookie()`` with the server-issued cookie instead.
        """
        self.user_id = user_id

    @staticmethod
    def _extract_error_details(data: dict[str, Any], response: httpx.Response) -> tuple[str, str | None, str | None, list]:
        """Extract message/code/redirect/details from FastAPI error shapes."""
        detail = data.get("detail")
        error_code = data.get("error") if isinstance(data.get("error"), str) else None
        redirect_url = data.get("redirect_url") if isinstance(data.get("redirect_url"), str) else None
        message = data.get("message") if isinstance(data.get("message"), str) else None
        validation_errors: list = []

        if isinstance(detail, dict):
            if isinstance(detail.get("error"), str):
                error_code = detail.get("error")
            if isinstance(detail.get("redirect_url"), str):
                redirect_url = detail.get("redirect_url")
            detail_message = detail.get("message") or detail.get("detail")
            if isinstance(detail_message, str) and detail_message:
                message = detail_message
        elif isinstance(detail, list):
            validation_errors = detail
            message = message or "Request validation failed"
        elif isinstance(detail, str) and detail:
            message = detail

        if not message:
            message = error_code or response.text or "Unknown error"
        return message, error_code, redirect_url, validation_errors

    def _handle_response(self, response: httpx.Response) -> dict[str, Any]:
        """Handle HTTP response and raise appropriate exceptions."""
        request_id = response.headers.get("x-request-id")

        # Success responses
        if response.status_code < 400:
            if response.headers.get("content-type", "").startswith("application/json"):
                return response.json()
            return {"content": response.text, "status_code": response.status_code}

        # Parse error response
        try:
            data = response.json()
        except json.JSONDecodeError:
            data = {"message": response.text}
        if not isinstance(data, dict):
            data = {"message": str(data)}

        error_msg, error_code, redirect_url, validation_errors = self._extract_error_details(data, response)

        if error_code == "storage_required":
            raise StorageRequiredError(
                message=error_msg,
                redirect_url=redirect_url or "/storage/providers",
                status_code=response.status_code,
                response_data=data,
                request_id=request_id,
            )

        if response.status_code == 401:
            raise AuthenticationError(
                message=error_msg,
                redirect_url=redirect_url,
                status_code=401,
                response_data=data,
                request_id=request_id,
            )

        if response.status_code == 403:
            raise SemptifyPermissionError(
                message=error_msg,
                status_code=403,
                response_data=data,
                request_id=request_id,
            )

        if response.status_code == 404:
            raise NotFoundError(
                resource_type="Resource",
                message=error_msg if error_msg != "Unknown error" else None,
                response_data=data,
                request_id=request_id,
            )

        if response.status_code == 422:
            raise ValidationError(
                message=error_msg,
                errors=validation_errors,
                response_data=data,
                request_id=request_id,
            )

        if response.status_code == 429:
            try:
                retry_after = int(response.headers.get("retry-after", 60))
            except (TypeError, ValueError):
                retry_after = 60
            raise RateLimitError(
                message=error_msg,
                retry_after=retry_after,
                response_data=data,
                request_id=request_id,
            )

        if response.status_code >= 500:
            raise ServerError(
                message=error_msg,
                status_code=response.status_code,
                response_data=data,
                request_id=request_id,
            )

        raise SemptifyError(
            message=error_msg,
            status_code=response.status_code,
            response_data=data,
            request_id=request_id,
        )

    def _handle_binary_response(self, response: httpx.Response) -> bytes:
        """Return bytes for a successful response or raise the mapped API error."""
        if response.status_code >= 400:
            self._handle_response(response)
        return response.content

    def get(self, path: str, params: dict | None = None) -> dict[str, Any]:
        """Make a GET request."""
        response = self.client.get(path, params=params)
        return self._handle_response(response)

    def post(
        self,
        path: str,
        json: dict | None = None,
        data: dict | None = None,
        files: dict | None = None,
    ) -> dict[str, Any]:
        """Make a POST request."""
        response = self.client.post(path, json=json, data=data, files=files)
        return self._handle_response(response)

    def put(self, path: str, json: dict | None = None) -> dict[str, Any]:
        """Make a PUT request."""
        response = self.client.put(path, json=json)
        return self._handle_response(response)

    def patch(self, path: str, json: dict | None = None) -> dict[str, Any]:
        """Make a PATCH request."""
        response = self.client.patch(path, json=json)
        return self._handle_response(response)

    def delete(self, path: str) -> dict[str, Any]:
        """Make a DELETE request."""
        response = self.client.delete(path)
        return self._handle_response(response)


# =============================================================================
# SERVICE CLIENTS
# =============================================================================


class AuthClient(BaseClient):
    """Client for the real storage-OAuth authentication contract.

    OAuth is a browser redirect flow; the SDK never mints or signs its own
    identity cookie. Semptify intentionally does not store OAuth
    email/profile fields, so those UserInfo attributes are normally ``None``.
    """

    def get_providers(self) -> list[StorageProvider]:
        """Get enabled storage providers from the live JSON endpoint."""
        response = self.get("/storage/providers/json")
        known = {"id", "name", "icon", "enabled", "connected"}
        return [StorageProvider(**{k: v for k, v in p.items() if k in known}) for p in response.get("providers", [])]

    def get_auth_url(self, provider: str, role: str | None = None, return_to: str | None = None) -> str:
        """Start storage OAuth and return the provider authorization URL.

        The caller must open that URL in a browser. Semptify stores the OAuth
        state server-side and only the browser/callback path can receive the
        signed ``semptify_uid`` cookie. ``provider`` is one of the live ids
        returned by ``get_providers()`` (for example ``google_drive``).
        """
        params = {}
        if role:
            params["role"] = role
        if return_to:
            params["return_to"] = return_to

        response = self.client.get(f"/storage/auth/{provider}", params=params, follow_redirects=False)
        if response.status_code in (302, 307):
            location = response.headers.get("location", "")
            if location:
                return location
            raise SemptifyError("OAuth initiation redirected without a Location header")
        if response.status_code >= 400:
            self._handle_response(response)
        raise SemptifyError(
            f"OAuth initiation for provider '{provider}' did not return a redirect",
            status_code=response.status_code,
        )

    def complete_oauth(self, provider: str, code: str, state: str) -> UserInfo:
        """Complete OAuth from an unconsumed provider callback.

        Advanced/manual flow: ``code`` and ``state`` must come from the
        callback query string before a browser has consumed that callback.
        The callback response is HTML, not JSON; success is proven by the
        server-issued signed cookie in ``Set-Cookie``. The normal SDK flow is
        to complete OAuth in a browser and construct the client with the
        resulting signed cookie.
        """
        response = self.client.get(
            f"/storage/callback/{provider}",
            params={"code": code, "state": state},
            follow_redirects=False,
        )
        if response.status_code >= 400:
            self._handle_response(response)

        signed_cookie = response.cookies.get(AUTH_COOKIE_NAME)
        if not signed_cookie:
            raise AuthenticationError(
                "OAuth callback did not issue a signed semptify_uid cookie. "
                "The state/code pair may already have been consumed; use the "
                "signed cookie from the browser session instead."
            )
        self.set_signed_cookie(signed_cookie)

        session = self.get("/storage/session/status")
        user_id = session.get("user_id") or self.user_id
        if not user_id:
            raise AuthenticationError("OAuth completed but the server did not return a session identity")
        return UserInfo(
            user_id=user_id,
            provider=session.get("provider") or provider,
            role=session.get("role") or "user",
        )

    def get_current_user(self) -> UserInfo | None:
        """Get the user described by the current signed cookie.

        Returns ``None`` when no valid cookie/session identity exists. Network
        and server errors are not hidden behind a false unauthenticated result.
        """
        response = self.get("/storage/session")
        if not response.get("user_id"):
            return None
        return UserInfo(
            user_id=response.get("user_id", ""),
            provider=response.get("provider", ""),
            role=response.get("role") or "user",
        )

    def logout(self) -> bool:
        """Log out through the live storage endpoint and clear the local cookie."""
        response = self.post("/storage/logout")
        self.set_signed_cookie(None)
        self.user_id = None
        return bool(response.get("success", True))

    def validate_session(self) -> bool:
        """Validate the current storage token through the live endpoint."""
        response = self.post("/storage/validate")
        return bool(response.get("valid", False))

    def switch_role(self, role: str) -> UserInfo:
        """Role switching is not a supported external SDK operation."""
        raise UnsupportedOperationError(
            "switch_role has no live server endpoint. Roles are established by "
            "server-controlled identity/verification flows, not by client request."
        )


VAULT_UPLOAD_PATH = "/api/vault/upload"
DC_INTAKE_UPLOAD_AUTO_PATH = "/api/dc/intake/upload/auto"
DOCUMENTS_PROCESS_PATH = "/api/documents/process"
DOCUMENTS_LIST_PATH = "/api/documents/"


class DocumentClient(BaseClient):
    """Document management service client."""

    @staticmethod
    def _parse_iso_datetime(value: str | None) -> datetime | None:
        """Parse an API ISO timestamp without inventing a replacement time."""
        if not value:
            return None
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @classmethod
    def _document_from_response(cls, response: dict[str, Any], fallback_filename: str = "") -> Document:
        """Map the real vault/documents response shapes onto the SDK document model."""
        uploaded_at = cls._parse_iso_datetime(response.get("uploaded_at") or response.get("created_at"))
        updated_at = cls._parse_iso_datetime(response.get("updated_at"))
        filename = response.get("filename") or response.get("original_filename") or fallback_filename
        return Document(
            id=response.get("id", ""),
            filename=filename,
            document_type=response.get("document_type") or response.get("doc_type") or "",
            file_size=response.get("file_size", 0),
            content_type=response.get("content_type") or response.get("mime_type", ""),
            created_at=uploaded_at,
            updated_at=updated_at,
            storage_provider=response.get("storage_provider", ""),
            storage_path=response.get("storage_path", ""),
            metadata=response.get("metadata", {}),
        )

    def upload(self, file_path: str, document_type: str = "general", access_token: str | None = None) -> Document:
        """Upload a document to the tenant vault without running analysis.

        This uses the service-level vault upload route. Use ``intake_upload``
        for the canonical one-step tenant upload+read flow, or call
        ``process_vault_document`` with the returned vault id when the full
        documents pipeline is needed.
        """
        with open(file_path, "rb") as f:
            files = {"file": (Path(file_path).name, f, "application/octet-stream")}
            data = {"document_type": document_type, "access_token": access_token or "auto"}
            response = self.post(VAULT_UPLOAD_PATH, files=files, data=data)

        document = self._document_from_response(response, fallback_filename=Path(file_path).name)
        if not document.document_type:
            document.document_type = document_type
        return document

    def intake_upload(self, file_path: str) -> IntakeDocument:
        """Upload a document through the canonical vault-first intake route."""
        with open(file_path, "rb") as f:
            files = {"file": (Path(file_path).name, f, "application/octet-stream")}
            response = self.post(DC_INTAKE_UPLOAD_AUTO_PATH, files=files)

        return IntakeDocument(
            id=response.get("id", ""),
            filename=response.get("filename", Path(file_path).name),
            status=response.get("status", "received"),
            document_type=response.get("document_type") or response.get("doc_type"),
            vault_id=response.get("vault_id"),
            extracted_data=response.get("extracted_data") or {},
            segments=response.get("segments") or [],
            timeline_events=response.get("timeline_events", 0),
            issues_found=response.get("issues_found", 0),
            message=response.get("message"),
        )

    def process_vault_document(self, vault_id: str, case_number: str | None = None) -> dict[str, Any]:
        """Process an already-vaulted document through the documents pipeline."""
        data = {"vault_id": vault_id}
        if case_number:
            data["case_number"] = case_number
        return self.post(DOCUMENTS_PROCESS_PATH, data=data)

    def get(self, document_id: str) -> Document:
        """Get a process-local pipeline document by its ephemeral processing id."""
        response = BaseClient.get(self, f"/api/documents/{document_id}")
        return self._document_from_response(response)

    def list(self, limit: int = 50, offset: int = 0) -> list[Document]:
        """List documents."""
        response = BaseClient.get(self, DOCUMENTS_LIST_PATH)
        rows = response if isinstance(response, list) else response.get("documents", [])
        return [self._document_from_response(doc_data) for doc_data in rows[offset : offset + limit]]

    def delete(self, document_id: str) -> bool:
        """Delete a durable vault document.

        ``/api/documents`` has no delete route. Deletion is owned by the vault
        API and restricted server-side to the tenant who owns the document.

        Args:
            document_id: Durable vault document ID (not a process-local pipeline id)
        """
        BaseClient.delete(self, f"/api/vault/{document_id}")
        return True

    def download(self, document_id: str, output_path: str | Path | None = None) -> bytes:
        """Download original bytes for a durable vault document.

        Args:
            document_id: Durable vault document ID (not a process-local pipeline id)
            output_path: Optional local path to write the bytes
        """
        response = self.client.get(f"/api/documents/{document_id}/download")
        content = self._handle_binary_response(response)
        if output_path:
            Path(output_path).write_bytes(content)
        return content


class TimelineClient(BaseClient):
    """Timeline and deadline service client."""

    def create_event(
        self, title: str, description: str, event_type: str, event_date: datetime, is_evidence: bool = False
    ) -> TimelineEvent:
        """Create a timeline event."""
        response = self.post(
            "/api/timeline/events",
            json={
                "title": title,
                "description": description,
                "event_type": event_type,
                "event_date": event_date.isoformat(),
                "is_evidence": is_evidence,
            },
        )

        return TimelineEvent(
            id=response.get("id", ""),
            title=response.get("title", ""),
            description=response.get("description", ""),
            event_type=response.get("event_type", ""),
            event_date=datetime.fromisoformat(response.get("event_date", "")),
            created_at=datetime.fromisoformat(response.get("created_at", "")),
            is_evidence=response.get("is_evidence", False),
            metadata=response.get("metadata", {}),
        )

    def get_events(self, limit: int = 50) -> list[TimelineEvent]:
        """Get timeline events."""
        response = self.get("/api/timeline/events", params={"limit": limit})
        events = []
        for event_data in response.get("events", []):
            events.append(
                TimelineEvent(
                    id=event_data.get("id", ""),
                    title=event_data.get("title", ""),
                    description=event_data.get("description", ""),
                    event_type=event_data.get("event_type", ""),
                    event_date=datetime.fromisoformat(event_data.get("event_date", "")),
                    created_at=datetime.fromisoformat(event_data.get("created_at", "")),
                    is_evidence=event_data.get("is_evidence", False),
                    metadata=event_data.get("metadata", {}),
                )
            )
        return events

    def get_deadlines(self, days_ahead: int = 30) -> list[TimelineEvent]:
        """Get upcoming deadlines."""
        response = self.get("/api/timeline/deadlines", params={"days_ahead": days_ahead})
        deadlines = []
        for deadline_data in response.get("deadlines", []):
            deadlines.append(
                TimelineEvent(
                    id=deadline_data.get("id", ""),
                    title=deadline_data.get("title", ""),
                    description=deadline_data.get("description", ""),
                    event_type=deadline_data.get("event_type", ""),
                    event_date=datetime.fromisoformat(deadline_data.get("event_date", "")),
                    created_at=datetime.fromisoformat(deadline_data.get("created_at", "")),
                    is_evidence=deadline_data.get("is_evidence", False),
                    metadata=deadline_data.get("metadata", {}),
                )
            )
        return deadlines


class CopilotClient(BaseClient):
    """AI copilot service client."""

    def analyze_case(self, document_ids: list[str] | None = None) -> dict[str, Any]:
        """Analyze case with AI."""
        data = {}
        if document_ids:
            data["document_ids"] = document_ids

        response = self.post("/api/copilot/analyze_case", json=data)
        return response

    def analyze_document(self, document_id: str) -> dict[str, Any]:
        """Analyze a specific document."""
        response = self.post(f"/api/copilot/analyze_document/{document_id}")
        return response

    def get_recommendations(self, case_context: dict | None = None) -> list[dict[str, Any]]:
        """Get AI recommendations."""
        data = {}
        if case_context:
            data["case_context"] = case_context

        response = self.post("/api/copilot/recommendations", json=data)
        return response.get("recommendations", [])

    def chat(self, message: str, context: dict | None = None) -> dict[str, Any]:
        """Chat with AI copilot."""
        data = {"message": message}
        if context:
            data["context"] = context

        response = self.post("/api/copilot/chat", json=data)
        return response


class ComplaintClient(BaseClient):
    """Complaint management service client."""

    def create(
        self,
        complaint_type: str,
        title: str,
        description: str,
        target_agency: str | None = None,
        violations: list[str] | None = None,
    ) -> Complaint:
        """Create a complaint."""
        data = {
            "complaint_type": complaint_type,
            "title": title,
            "description": description,
        }
        if target_agency:
            data["target_agency"] = target_agency
        if violations:
            data["violations"] = violations

        response = self.post("/api/complaints", json=data)
        return Complaint(
            id=response.get("id", ""),
            complaint_type=response.get("complaint_type", ""),
            title=response.get("title", ""),
            description=response.get("description", ""),
            status=response.get("status", ""),
            created_at=datetime.fromisoformat(response.get("created_at", "")),
            target_agency=response.get("target_agency"),
            violations=response.get("violations", []),
        )

    def get(self, complaint_id: str) -> Complaint:
        """Get complaint information."""
        response = self.get(f"/api/complaints/{complaint_id}")
        return Complaint(
            id=response.get("id", ""),
            complaint_type=response.get("complaint_type", ""),
            title=response.get("title", ""),
            description=response.get("description", ""),
            status=response.get("status", ""),
            created_at=datetime.fromisoformat(response.get("created_at", "")),
            target_agency=response.get("target_agency"),
            violations=response.get("violations", []),
        )

    def list(self, status: str | None = None) -> list[Complaint]:
        """List complaints."""
        params = {}
        if status:
            params["status"] = status

        response = self.get("/api/complaints", params=params)
        complaints = []
        for complaint_data in response.get("complaints", []):
            complaints.append(
                Complaint(
                    id=complaint_data.get("id", ""),
                    complaint_type=complaint_data.get("complaint_type", ""),
                    title=complaint_data.get("title", ""),
                    description=complaint_data.get("description", ""),
                    status=complaint_data.get("status", ""),
                    created_at=datetime.fromisoformat(complaint_data.get("created_at", "")),
                    target_agency=complaint_data.get("target_agency"),
                    violations=complaint_data.get("violations", []),
                )
            )
        return complaints


class BriefcaseClient(BaseClient):
    """Briefcase management service client."""

    def create(self, name: str, description: str | None = None, case_type: str | None = None) -> Briefcase:
        """Create a briefcase."""
        data = {"name": name}
        if description:
            data["description"] = description
        if case_type:
            data["case_type"] = case_type

        response = self.post("/api/briefcases", json=data)
        return Briefcase(
            id=response.get("id", ""),
            name=response.get("name", ""),
            description=response.get("description"),
            case_type=response.get("case_type"),
            status=response.get("status", "active"),
            item_count=response.get("item_count", 0),
            created_at=datetime.fromisoformat(response.get("created_at", "")) if response.get("created_at") else None,
            updated_at=datetime.fromisoformat(response.get("updated_at", "")) if response.get("updated_at") else None,
        )

    def get(self, briefcase_id: str) -> Briefcase:
        """Get briefcase information."""
        response = self.get(f"/api/briefcases/{briefcase_id}")
        return Briefcase(
            id=response.get("id", ""),
            name=response.get("name", ""),
            description=response.get("description"),
            case_type=response.get("case_type"),
            status=response.get("status", "active"),
            item_count=response.get("item_count", 0),
            created_at=datetime.fromisoformat(response.get("created_at", "")) if response.get("created_at") else None,
            updated_at=datetime.fromisoformat(response.get("updated_at", "")) if response.get("updated_at") else None,
        )

    def list(self) -> list[Briefcase]:
        """List briefcases."""
        response = self.get("/api/briefcases")
        briefcases = []
        for briefcase_data in response.get("briefcases", []):
            briefcases.append(
                Briefcase(
                    id=briefcase_data.get("id", ""),
                    name=briefcase_data.get("name", ""),
                    description=briefcase_data.get("description"),
                    case_type=briefcase_data.get("case_type"),
                    status=briefcase_data.get("status", "active"),
                    item_count=briefcase_data.get("item_count", 0),
                    created_at=datetime.fromisoformat(briefcase_data.get("created_at", ""))
                    if briefcase_data.get("created_at")
                    else None,
                    updated_at=datetime.fromisoformat(briefcase_data.get("updated_at", ""))
                    if briefcase_data.get("updated_at")
                    else None,
                )
            )
        return briefcases


VAULT_LIST_PATH = "/api/vault/"


def _vault_document_path(document_id: str) -> str:
    return f"/api/vault/{document_id}"


def _parse_vault_datetime(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


def _vault_document_from_response(response: dict, fallback_filename: str = "") -> VaultDocument:
    filename = response.get("filename") or response.get("original_filename") or fallback_filename
    return VaultDocument(
        id=response.get("id") or response.get("vault_id") or "",
        filename=filename,
        original_filename=response.get("original_filename") or filename,
        file_size=response.get("file_size", 0),
        mime_type=response.get("mime_type") or response.get("content_type", ""),
        sha256_hash=response.get("sha256_hash"),
        certificate_id=response.get("certificate_id"),
        uploaded_at=_parse_vault_datetime(response.get("uploaded_at") or response.get("created_at")),
        event_date=_parse_vault_datetime(response.get("event_date")),
        received_date=_parse_vault_datetime(response.get("received_date")),
        document_type=response.get("document_type") or response.get("doc_type"),
        storage_provider=response.get("storage_provider", ""),
        storage_path=response.get("storage_path", ""),
        processed=response.get("processed", False),
    )


class VaultClient(BaseClient):
    """Client for live vault document operations.

    The server-side vault stores certified documents in the tenant's own cloud
    storage; it has no item-permission, client-side encryption, lock/unlock,
    or vault-wide audit API. The old ``add_item``/``list_items`` surface
    targeted routes that never existed and has been removed.
    """

    def upload(
        self,
        file: str | Path | BinaryIO,
        filename: str | None = None,
        document_type: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        access_token: str | None = None,
    ) -> VaultDocument:
        """Upload a document to the tenant-owned vault.

        This is the service-level storage operation: it stores and certifies
        bytes but does not run the document-intelligence pipeline. Use
        ``DocumentClient.intake_upload()`` for the canonical upload+read flow,
        then ``DocumentClient.process_vault_document()`` when full processing
        is needed.
        """
        if isinstance(file, (str, Path)):
            file_path = Path(file)
            filename = filename or file_path.name
            content = file_path.read_bytes()
        else:
            content = file.read()
            filename = filename or getattr(file, "name", "document")

        files = {"file": (filename, content)}
        data = {"access_token": access_token or "auto"}
        if document_type:
            data["document_type"] = document_type
        if description:
            data["description"] = description
        if tags:
            data["tags"] = ",".join(tags)

        response = self.post(VAULT_UPLOAD_PATH, files=files, data=data)
        return _vault_document_from_response(response, fallback_filename=filename)

    def list_files(
        self,
        document_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[VaultDocument]:
        """List certified user-visible vault documents.

        This lists document metadata under the tenant's Vault document store.
        It does not enumerate hidden ``.semptify`` system folders or arbitrary
        cloud-storage paths. ``limit``/``offset`` are client-side slices
        because the live route returns the filtered vault document list.
        """
        params = {}
        if document_type:
            params["document_type"] = document_type

        response = BaseClient.get(self, VAULT_LIST_PATH, params=params)
        rows = response.get("documents", []) if isinstance(response, dict) else []
        return [_vault_document_from_response(row) for row in rows[offset : offset + limit]]

    def download(self, document_id: str, output_path: str | Path | None = None) -> bytes:
        """Download original bytes for a vault document.

        Args:
            document_id: Durable vault document id (not a process-local id)
            output_path: Optional local path to write the bytes
        """
        response = self.client.get(f"{_vault_document_path(document_id)}/download")
        content = self._handle_binary_response(response)
        if output_path:
            Path(output_path).write_bytes(content)
        return content

    def delete(self, document_id: str) -> bool:
        """Delete a vault document through the live destructive vault route.

        The server restricts this operation to tenant-owned documents and
        requires RED/high-assurance access. Certificates are retained for the
        audit trail according to the vault route contract.
        """
        BaseClient.delete(self, _vault_document_path(document_id))
        return True


# =============================================================================
# MAIN SEMPTIFY CLIENT
# =============================================================================


class SemptifyClient:
    """
    Main Semptify SDK client - Single File Implementation

    Provides unified access to all Semptify API services.

    Example:
        ```python
        from semptify_sdk import SemptifyClient

        # Initialize client with the server-issued signed cookie
        client = SemptifyClient(
            "http://localhost:8000",
            signed_cookie="<user_id>.<server-issued-signature>",
        )

        # Upload a document
        doc = client.documents.upload("lease.pdf")

        # Get AI analysis
        analysis = client.copilot.analyze_case()

        # Check deadlines
        deadlines = client.timeline.get_deadlines()
        ```
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        api_key: str | None = None,
        timeout: float = 30.0,
        user_id: str | None = None,
        signed_cookie: str | None = None,
    ):
        """Initialize the Semptify client.

        Args:
            base_url: Base URL of the Semptify API
            api_key: Optional legacy bearer session id; not a general-purpose
                API key and not a substitute for storage OAuth
            timeout: Request timeout in seconds
            user_id: Optional non-authenticating user metadata
            signed_cookie: Server-issued ``semptify_uid`` value in
                ``<user_id>.<signature>`` form
        """
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.user_id = user_id
        self.signed_cookie = validate_signed_cookie(signed_cookie)
        if self.signed_cookie:
            self.user_id = user_id_from_signed_cookie(self.signed_cookie)

        # Initialize HTTP clients
        self._client: httpx.Client | None = None
        self._async_client: httpx.AsyncClient | None = None

        # Initialize service clients (lazy)
        self._auth: AuthClient | None = None
        self._documents: DocumentClient | None = None
        self._timeline: TimelineClient | None = None
        self._copilot: CopilotClient | None = None
        self._complaints: ComplaintClient | None = None
        self._briefcase: BriefcaseClient | None = None
        self._vault: VaultClient | None = None

        # Current user info
        self._current_user: UserInfo | None = None

    def _get_headers(self) -> dict[str, str]:
        """Get default headers for requests."""
        headers = {
            "Accept": "application/json",
            "User-Agent": "Semptify-SDK/5.0.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _get_cookies(self) -> dict[str, str]:
        """Get the signed auth cookie, never a raw user id."""
        if self.signed_cookie:
            return {AUTH_COOKIE_NAME: self.signed_cookie}
        return {}

    @property
    def client(self) -> httpx.Client:
        """Get or create the sync HTTP client."""
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                headers=self._get_headers(),
                timeout=self.timeout,
                cookies=self._get_cookies(),
                follow_redirects=True,
            )
        return self._client

    @property
    def async_client(self) -> httpx.AsyncClient:
        """Get or create the async HTTP client."""
        if self._async_client is None:
            self._async_client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=self._get_headers(),
                timeout=self.timeout,
                cookies=self._get_cookies(),
                follow_redirects=True,
            )
        return self._async_client

    def set_signed_cookie(self, signed_cookie: str | None) -> None:
        """Set or clear the server-issued signed authentication cookie."""
        validated = validate_signed_cookie(signed_cookie)
        self.signed_cookie = validated
        if validated:
            self.user_id = user_id_from_signed_cookie(validated)

        for client in (self._client, self._async_client):
            if client is None:
                continue
            client.cookies.delete(AUTH_COOKIE_NAME)
            if validated:
                client.cookies.set(AUTH_COOKIE_NAME, validated, path="/")

        for service in (
            self._auth,
            self._documents,
            self._timeline,
            self._copilot,
            self._complaints,
            self._briefcase,
            self._vault,
        ):
            if service is None:
                continue
            service.signed_cookie = validated
            if validated:
                service.user_id = self.user_id

    def _create_service_client(self, client_class):
        """Create a service client with shared HTTP client."""
        instance = client_class.__new__(client_class)
        instance.base_url = self.base_url
        instance.timeout = self.timeout
        instance.user_id = self.user_id
        instance.signed_cookie = self.signed_cookie
        instance._client = None
        instance._async_client = None
        # Share the HTTP clients
        instance.client = self.client
        instance.async_client = self.async_client
        return instance

    @property
    def auth(self) -> AuthClient:
        """Authentication service client."""
        if self._auth is None:
            self._auth = self._create_service_client(AuthClient)
        return self._auth

    @property
    def documents(self) -> DocumentClient:
        """Document management service client."""
        if self._documents is None:
            self._documents = self._create_service_client(DocumentClient)
        return self._documents

    @property
    def timeline(self) -> TimelineClient:
        """Timeline and deadline service client."""
        if self._timeline is None:
            self._timeline = self._create_service_client(TimelineClient)
        return self._timeline

    @property
    def copilot(self) -> CopilotClient:
        """AI copilot service client."""
        if self._copilot is None:
            self._copilot = self._create_service_client(CopilotClient)
        return self._copilot

    @property
    def complaints(self) -> ComplaintClient:
        """Complaint management service client."""
        if self._complaints is None:
            self._complaints = self._create_service_client(ComplaintClient)
        return self._complaints

    @property
    def briefcase(self) -> BriefcaseClient:
        """Briefcase management service client."""
        if self._briefcase is None:
            self._briefcase = self._create_service_client(BriefcaseClient)
        return self._briefcase

    @property
    def vault(self) -> VaultClient:
        """Vault (secure storage) service client."""
        if self._vault is None:
            self._vault = self._create_service_client(VaultClient)
        return self._vault

    @property
    def current_user(self) -> UserInfo | None:
        """Get the current authenticated user."""
        return self._current_user

    def login(self, provider: str, code: str, state: str) -> UserInfo:
        """Complete OAuth login from an unconsumed callback code/state pair.

        The normal integration path is browser OAuth plus construction with
        the resulting signed cookie. See ``AuthClient.complete_oauth``.
        """
        self._current_user = self.auth.complete_oauth(provider, code, state)
        if self.auth.signed_cookie:
            self.set_signed_cookie(self.auth.signed_cookie)
        self.user_id = self._current_user.user_id
        return self._current_user

    def validate_session(self) -> bool:
        """Validate the current session against the live storage endpoints."""
        if self.auth.validate_session():
            self._current_user = self.auth.get_current_user()
            if self._current_user:
                self.user_id = self._current_user.user_id
            return True
        return False

    def logout(self) -> bool:
        """Log out the current user."""
        success = self.auth.logout()
        self._current_user = None
        self.user_id = None
        self.set_signed_cookie(None)
        return success

    def close(self):
        """Close HTTP clients."""
        if self._client:
            self._client.close()
        if self._async_client:
            import asyncio

            if asyncio.get_event_loop().is_running():
                # If in async context, create a task to close
                asyncio.create_task(self._async_client.aclose())
            else:
                # If not in async context, run the coroutine
                asyncio.run(self._async_client.aclose())

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()


# =============================================================================
# VERSION AND EXPORTS
# =============================================================================

__version__ = "5.0.0"
__all__ = [
    "SemptifyClient",
    "AuthClient",
    "DocumentClient",
    "TimelineClient",
    "CopilotClient",
    "ComplaintClient",
    "BriefcaseClient",
    "VaultClient",
    "UserInfo",
    "StorageProvider",
    "Document",
    "IntakeDocument",
    "TimelineEvent",
    "Complaint",
    "Briefcase",
    "VaultDocument",
    "SemptifyError",
    "AuthenticationError",
    "SemptifyPermissionError",
    "NotFoundError",
    "ValidationError",
    "RateLimitError",
    "ServerError",
    "StorageRequiredError",
    "UnsupportedOperationError",
]
