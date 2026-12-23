"""
Semptify SDK - Base HTTP Client

Provides the core HTTP functionality for all SDK clients.
"""

import json
from typing import Any

import httpx

from .exceptions import (
    AuthenticationError,
    NotFoundError,
    RateLimitError,
    SemptifyError,
    SemptifyPermissionError,
    ServerError,
    StorageRequiredError,
    ValidationError,
)

AUTH_COOKIE_NAME = "semptify_uid"


def validate_signed_cookie(value: str | None) -> str | None:
    """Validate the external shape of a server-issued auth cookie.

    The SDK cannot verify the HMAC locally (the signing secret is server-side),
    but it can reject the common unsafe mistake of passing a raw user id where
    the required ``<user_id>.<signature>`` cookie value belongs.
    """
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
    """Base HTTP client with error handling and signed-cookie authentication."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        timeout: float = 30.0,
        user_id: str | None = None,
        signed_cookie: str | None = None,
    ):
        """
        Initialize the base client.

        Args:
            base_url: The Semptify API base URL
            timeout: Request timeout in seconds
            user_id: Optional non-authenticating user metadata
            signed_cookie: Server-issued ``semptify_uid`` cookie value in
                ``<user_id>.<signature>`` form. This is the only cookie auth
                credential the SDK sends.
        """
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

    def _seed_client_cookies(self, client) -> None:
        """Seed an injected transport client with the current signed cookie.

        The credential belongs to the SDK client, not to whichever transport
        is attached — swapping transports must never silently drop auth.
        """
        if client is not None and self.signed_cookie:
            client.cookies.delete(AUTH_COOKIE_NAME)
            client.cookies.set(AUTH_COOKIE_NAME, self.signed_cookie, path="/")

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

        This method is retained for compatibility with older client code. It
        does not authenticate the client and never writes ``semptify_uid``.
        Use ``set_signed_cookie()`` with the server-issued cookie instead.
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
        """
        Handle HTTP response and raise appropriate exceptions.

        Args:
            response: The HTTP response

        Returns:
            Parsed JSON response data

        Raises:
            SemptifyError: On API errors
        """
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

    # Async methods
    async def aget(self, path: str, params: dict | None = None) -> dict[str, Any]:
        """Make an async GET request."""
        response = await self.async_client.get(path, params=params)
        return self._handle_response(response)

    async def apost(
        self,
        path: str,
        json: dict | None = None,
        data: dict | None = None,
        files: dict | None = None,
    ) -> dict[str, Any]:
        """Make an async POST request."""
        response = await self.async_client.post(path, json=json, data=data, files=files)
        return self._handle_response(response)

    async def aput(self, path: str, json: dict | None = None) -> dict[str, Any]:
        """Make an async PUT request."""
        response = await self.async_client.put(path, json=json)
        return self._handle_response(response)

    async def adelete(self, path: str) -> dict[str, Any]:
        """Make an async DELETE request."""
        response = await self.async_client.delete(path)
        return self._handle_response(response)

    def close(self) -> None:
        """Close the HTTP client."""
        if self._client:
            self._client.close()
            self._client = None

    async def aclose(self) -> None:
        """Close the async HTTP client."""
        if self._async_client:
            await self._async_client.aclose()
            self._async_client = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()
