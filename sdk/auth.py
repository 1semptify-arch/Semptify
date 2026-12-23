"""
Semptify SDK - Authentication Client

Helpers for the real storage-OAuth contract. OAuth itself is a browser
redirect flow; the SDK never mints or signs its own identity cookie.
"""

from dataclasses import dataclass

from .base import AUTH_COOKIE_NAME, BaseClient
from .exceptions import AuthenticationError, SemptifyError, UnsupportedOperationError


@dataclass
class UserInfo:
    """User information exposed by the storage session endpoints.

    Semptify intentionally does not store OAuth email/profile fields. Those
    attributes remain optional compatibility fields and are normally ``None``.
    """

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


class AuthClient(BaseClient):
    """Client for storage authentication operations."""

    def get_providers(self) -> list[StorageProvider]:
        """Get enabled storage providers from the live JSON endpoint."""
        response = self.get("/storage/providers/json")
        known = {"id", "name", "icon", "enabled", "connected"}
        return [StorageProvider(**{k: v for k, v in p.items() if k in known}) for p in response.get("providers", [])]

    def get_auth_url(self, provider: str, role: str | None = None, return_to: str | None = None) -> str:
        """
        Start storage OAuth and return the provider authorization URL.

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
        """
        Complete OAuth from an unconsumed provider callback.

        This is an advanced/manual flow: ``code`` and ``state`` must come from
        the callback query string before a browser has already consumed that
        callback. The callback response is HTML, not JSON; success is proven
        by the server-issued signed cookie in ``Set-Cookie``. The normal SDK
        flow is to complete OAuth in a browser and construct the client with
        the resulting signed cookie.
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
        """
        Get the user described by the current signed cookie.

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
