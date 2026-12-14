"""Regression coverage for adjacent token-refresh exception sanitization."""

import importlib
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.requests import Request

import app.core.auto_refresh as auto_refresh
import app.core.config as config_module
import app.core.oauth_token_manager as oauth_token_manager
from app.core.oauth_token_manager import OAuthToken, token_manager
from app.core.stateless_oauth import StatelessOAuthManager
from app.core.utc import utc_now

security_module = importlib.import_module("app.core.security")

RAW_PROVIDER_RESPONSE = (
    "provider response failure-marker=RAW-ADJACENT-RESPONSE-SENTINEL tenant_context=tenant-epsilon "
    "session_context=session-epsilon endpoint_details=https://oauth-provider.invalid/token"
)
RAW_STATELESS_ERROR = (
    "stateless failure-marker=RAW-ADJACENT-STATELESS-SENTINEL tenant_context=tenant-zeta "
    "session_context=session-zeta endpoint_details=https://oauth-provider.invalid/token"
)
RAW_MANAGER_ERROR = (
    "manager failure-marker=RAW-ADJACENT-MANAGER-SENTINEL tenant_context=tenant-eta "
    "session_context=session-eta endpoint_details=https://oauth-provider.invalid/token"
)
RAW_CALLBACK_ERROR = (
    "callback failure-marker=RAW-ADJACENT-CALLBACK-SENTINEL tenant_context=tenant-theta "
    "session_context=session-theta endpoint_details=https://oauth-provider.invalid/token"
)
RAW_SECURITY_ERROR = (
    "security failure-marker=RAW-ADJACENT-SECURITY-SENTINEL tenant_context=tenant-iota "
    "session_context=session-iota endpoint_details=https://oauth-provider.invalid/token"
)
RAW_VAULT_ERROR = (
    "vault failure-marker=RAW-ADJACENT-VAULT-SENTINEL tenant_context=tenant-kappa "
    "session_context=session-kappa endpoint_details=https://oauth-provider.invalid/token"
)
RAW_REFRESH_TOKEN = "raw-refresh-token-value"


@pytest.fixture(autouse=True)
def setup_test_database():
    """These direct dependency tests do not use the global database fixture."""
    yield


def _assert_no_raw_exception_material(log_text: str, *raw_values: str) -> None:
    for raw_value in raw_values:
        assert raw_value not in log_text
    for fragment in (
        "RAW-ADJACENT-RESPONSE-SENTINEL",
        "RAW-ADJACENT-STATELESS-SENTINEL",
        "RAW-ADJACENT-MANAGER-SENTINEL",
        "RAW-ADJACENT-CALLBACK-SENTINEL",
        "RAW-ADJACENT-SECURITY-SENTINEL",
        "RAW-ADJACENT-VAULT-SENTINEL",
        "tenant_context=",
        "session_context=",
        "endpoint_details=",
        "oauth-provider.invalid",
        RAW_REFRESH_TOKEN,
    ):
        assert fragment not in log_text
    assert "Traceback" not in log_text
    assert "traceback" not in log_text


class FakeResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text


def _fake_async_client(*, response=None, error=None):
    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.post_calls = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self.exit_exc_type = exc_type
            return False

        async def post(self, *args, **kwargs):
            self.post_calls.append((args, kwargs))
            if error is not None:
                raise error
            return response

    return FakeAsyncClient


def _oauth_client_settings() -> SimpleNamespace:
    return SimpleNamespace(
        google_drive_client_id="google-client-id",
        google_drive_client_secret="google-client-secret",
        dropbox_app_key="dropbox-app-key",
        dropbox_app_secret="dropbox-app-secret",
        onedrive_client_id="onedrive-client-id",
        onedrive_client_secret="onedrive-client-secret",
    )


@pytest.mark.asyncio
async def test_stateless_token_storage_exception_logs_are_class_only(caplog):
    class FailingVault:
        def __init__(self):
            self.calls = []

        async def download_file(self, path):
            self.calls.append(("download", path))
            raise RuntimeError(RAW_VAULT_ERROR)

        async def upload_file(self, **kwargs):
            self.calls.append(("upload", kwargs))
            raise RuntimeError(RAW_VAULT_ERROR)

    manager = StatelessOAuthManager(vault_service=FailingVault())

    with caplog.at_level(logging.ERROR, logger="app.core.stateless_oauth"):
        tokens = await manager.get_oauth_tokens("GUtenant01", "google_drive")
        stored = await manager.store_oauth_tokens(
            "GUtenant01",
            "google_drive",
            "access-token-value",
            refresh_token=RAW_REFRESH_TOKEN,
            expires_at=1,
        )

    assert tokens is None
    assert stored is False
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_VAULT_ERROR)
    assert "Failed to retrieve OAuth tokens from cloud storage" in log_text
    assert "Failed to store OAuth tokens in cloud storage" in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=RuntimeError" in log_text


@pytest.mark.asyncio
async def test_stateless_non200_response_body_is_not_logged_or_returned(monkeypatch, caplog):
    monkeypatch.setattr(config_module, "get_settings", lambda: _oauth_client_settings())
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _fake_async_client(response=FakeResponse(502, RAW_PROVIDER_RESPONSE)),
    )
    manager = StatelessOAuthManager(vault_service=object())

    with caplog.at_level(logging.ERROR, logger="app.core.stateless_oauth"):
        result = await manager._refresh_with_provider("google_drive", RAW_REFRESH_TOKEN)

    assert not result.success
    assert result.error == "http_502"
    assert RAW_PROVIDER_RESPONSE not in (result.error or "")
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_PROVIDER_RESPONSE)
    assert "Token refresh failed for provider=google_drive" in log_text
    assert "error_id=err_" in log_text
    assert "http_status=502" in log_text


@pytest.mark.asyncio
async def test_stateless_exception_text_is_not_logged_or_returned(monkeypatch, caplog):
    monkeypatch.setattr(config_module, "get_settings", lambda: _oauth_client_settings())
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _fake_async_client(error=RuntimeError(RAW_STATELESS_ERROR)),
    )
    manager = StatelessOAuthManager(vault_service=object())

    with caplog.at_level(logging.ERROR, logger="app.core.stateless_oauth"):
        result = await manager._refresh_with_provider("google_drive", RAW_REFRESH_TOKEN)

    assert not result.success
    assert result.error == "exception:RuntimeError"
    assert RAW_STATELESS_ERROR not in (result.error or "")
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_STATELESS_ERROR)
    assert "Token refresh error for provider=google_drive" in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=RuntimeError" in log_text


@pytest.mark.asyncio
async def test_stateless_outer_refresh_result_propagates_only_safe_category(monkeypatch, caplog):
    monkeypatch.setattr(config_module, "get_settings", lambda: _oauth_client_settings())
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _fake_async_client(response=FakeResponse(502, RAW_PROVIDER_RESPONSE)),
    )
    manager = StatelessOAuthManager(vault_service=object())
    expired_tokens = {
        "access_token": "expired-access-token",
        "refresh_token": RAW_REFRESH_TOKEN,
        "expires_at": 1,
    }
    manager.get_oauth_tokens = AsyncMock(return_value=expired_tokens)
    manager.store_oauth_tokens = AsyncMock(return_value=True)

    with caplog.at_level(logging.WARNING, logger="app.core.stateless_oauth"):
        result = await manager.refresh_token_if_needed("GUtenant01", "google_drive")

    assert not result.success
    assert result.error == "refresh_failed:http_502"
    assert RAW_PROVIDER_RESPONSE not in (result.error or "")
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_PROVIDER_RESPONSE)
    assert "http_502" in log_text


@pytest.mark.asyncio
async def test_token_manager_callback_exception_log_is_class_only(monkeypatch, caplog):
    manager = oauth_token_manager.OAuthTokenManager()
    token = OAuthToken(
        access_token="expired-access-token",
        refresh_token=RAW_REFRESH_TOKEN,
        expires_at=utc_now() - timedelta(minutes=10),
        provider="google_drive",
    )

    async def failing_refresh_callback(refresh_token: str):
        assert refresh_token == RAW_REFRESH_TOKEN
        raise RuntimeError(RAW_MANAGER_ERROR)

    manager.refresh_callbacks["google_drive"] = failing_refresh_callback

    with caplog.at_level(logging.ERROR, logger="app.core.oauth_token_manager"):
        result = await manager._arefresh_token("GUtenant01", token)

    assert result is None
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_MANAGER_ERROR)
    assert "Error refreshing token for user GUtenant01" in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=RuntimeError" in log_text


@pytest.mark.parametrize(
    ("provider", "register_callback", "label"),
    [
        ("google_drive", oauth_token_manager.register_google_refresh_callback, "Google"),
        ("dropbox", oauth_token_manager.register_dropbox_refresh_callback, "Dropbox"),
        ("onedrive", oauth_token_manager.register_onedrive_refresh_callback, "OneDrive"),
    ],
)
@pytest.mark.asyncio
async def test_registered_provider_callback_non200_response_body_is_not_logged(
    monkeypatch,
    caplog,
    provider,
    register_callback,
    label,
):
    monkeypatch.setattr(token_manager, "refresh_callbacks", dict(token_manager.refresh_callbacks))
    monkeypatch.setattr(oauth_token_manager, "get_settings", lambda: _oauth_client_settings())
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _fake_async_client(response=FakeResponse(502, RAW_PROVIDER_RESPONSE)),
    )
    register_callback()
    callback = token_manager.refresh_callbacks[provider]

    with caplog.at_level(logging.ERROR, logger="app.core.oauth_token_manager"):
        result = await callback(RAW_REFRESH_TOKEN)

    assert result is None
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_PROVIDER_RESPONSE)
    assert f"{label} token refresh failed" in log_text
    assert "error_id=err_" in log_text
    assert "http_status=502" in log_text


@pytest.mark.parametrize(
    ("provider", "register_callback", "label"),
    [
        ("google_drive", oauth_token_manager.register_google_refresh_callback, "Google"),
        ("dropbox", oauth_token_manager.register_dropbox_refresh_callback, "Dropbox"),
        ("onedrive", oauth_token_manager.register_onedrive_refresh_callback, "OneDrive"),
    ],
)
@pytest.mark.asyncio
async def test_registered_provider_callback_exception_log_is_class_only(
    monkeypatch,
    caplog,
    provider,
    register_callback,
    label,
):
    monkeypatch.setattr(token_manager, "refresh_callbacks", dict(token_manager.refresh_callbacks))
    monkeypatch.setattr(oauth_token_manager, "get_settings", lambda: _oauth_client_settings())
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _fake_async_client(error=RuntimeError(RAW_CALLBACK_ERROR)),
    )
    register_callback()
    callback = token_manager.refresh_callbacks[provider]

    with caplog.at_level(logging.ERROR, logger="app.core.oauth_token_manager"):
        result = await callback(RAW_REFRESH_TOKEN)

    assert result is None
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_CALLBACK_ERROR)
    assert f"{label} token refresh error" in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=RuntimeError" in log_text


def _security_request() -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/protected",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "query_string": b"",
        "server": ("test", 80),
        "scheme": "http",
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_security_refresh_fallback_exception_log_is_class_only(monkeypatch, caplog):
    monkeypatch.setattr("app.core.cookie_auth.verify_user_id", lambda cookie: "GUtenant01")
    monkeypatch.setattr(
        auto_refresh,
        "ensure_valid_token",
        AsyncMock(side_effect=RuntimeError(RAW_SECURITY_ERROR)),
    )

    with caplog.at_level(logging.WARNING, logger="semptify.security"):
        context = await security_module.get_current_user(
            _security_request(),
            semptify_session=None,
            semptify_uid="signed-cookie",
            semptify_idle=None,
            credentials=None,
            settings=SimpleNamespace(),
        )

    assert context is not None
    assert context.user_id == "GUtenant01"
    assert context.access_token == "no-token"
    assert RAW_SECURITY_ERROR not in str(context)
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_SECURITY_ERROR)
    assert "Token refresh failed for GUtena***" in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=RuntimeError" in log_text
