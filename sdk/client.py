"""
Semptify SDK - Main Client

Unified client for Semptify API operations.
"""

from typing import Any

import httpx

from .auth import AuthClient, UserInfo
from .base import AUTH_COOKIE_NAME, user_id_from_signed_cookie, validate_signed_cookie
from .briefcase import BriefcaseClient
from .complaints import ComplaintClient
from .copilot import CopilotClient
from .documents import DocumentClient
from .timeline import TimelineClient
from .vault import VaultClient


class SemptifyClient:
    """
    Main Semptify SDK client.

    Authentication uses the server-issued signed ``semptify_uid`` cookie.
    OAuth itself is a browser redirect flow; this client never fabricates or
    signs identity cookies locally.

    Example:
        ```python
        from sdk import SemptifyClient

        client = SemptifyClient(
            "http://localhost:8000",
            signed_cookie="<user_id>.<server-issued-signature>",
        )

        doc = client.documents.upload("lease.pdf")
        analysis = client.copilot.analyze_case()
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
        """
        Initialize the Semptify client.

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
        """Vault document service client."""
        if self._vault is None:
            self._vault = self._create_service_client(VaultClient)
        return self._vault

    @property
    def current_user(self) -> UserInfo | None:
        """Get the current authenticated user."""
        return self._current_user

    def login(self, provider: str, code: str, state: str) -> UserInfo:
        """
        Complete OAuth login from an unconsumed callback code/state pair.

        The normal integration path is browser OAuth plus construction with
        the resulting signed cookie. See ``AuthClient.complete_oauth``.
        """
        self._current_user = self.auth.complete_oauth(provider, code, state)
        if self.auth.signed_cookie:
            self.set_signed_cookie(self.auth.signed_cookie)
        self.user_id = self._current_user.user_id
        return self._current_user

    def logout(self) -> bool:
        """
        Logout the current user.

        Returns:
            True if logout successful
        """
        result = self.auth.logout()
        self._current_user = None
        self.user_id = None
        self.set_signed_cookie(None)
        return result

    def validate_session(self) -> bool:
        """
        Validate the current session.

        Returns:
            True if session is valid
        """
        if self.auth.validate_session():
            self._current_user = self.auth.get_current_user()
            if self._current_user:
                self.user_id = self._current_user.user_id
            return True
        return False

    def health_check(self) -> dict[str, Any]:
        """
        Check API health status.

        Returns:
            Health status information
        """
        response = self.client.get("/health")
        return response.json()

    async def ahealth_check(self) -> dict[str, Any]:
        """
        Check API health status (async).

        Returns:
            Health status information
        """
        response = await self.async_client.get("/health")
        return response.json()

    def close(self):
        """Close HTTP clients and cleanup resources."""
        if self._client:
            self._client.close()
            self._client = None
        if self._async_client:
            import asyncio

            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    loop.create_task(self._async_client.aclose())
                else:
                    loop.run_until_complete(self._async_client.aclose())
            except RuntimeError:
                pass
            self._async_client = None

    async def aclose(self):
        """Close HTTP clients and cleanup resources (async)."""
        if self._client:
            self._client.close()
            self._client = None
        if self._async_client:
            await self._async_client.aclose()
            self._async_client = None

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()
        return False

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.aclose()
        return False

    def __repr__(self) -> str:
        """String representation."""
        user_info = f", user={self._current_user.user_id}" if self._current_user else ""
        return f"SemptifyClient(base_url={self.base_url!r}{user_info})"
