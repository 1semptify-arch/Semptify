"""Regression coverage for token refresh exception log sanitization."""

import importlib
import logging
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest

import app.core.auto_refresh as auto_refresh
from app.core.utc import utc_now

storage_router = importlib.import_module("app.modules.storage.router")

RAW_DECRYPT_ERROR = (
    "decrypt failure-marker=RAW-DECRYPT-SENTINEL tenant_context=tenant-alpha "
    "session_context=session-alpha endpoint_details=https://oauth-provider.invalid/token"
)
RAW_PROVIDER_ERROR = (
    "provider failure-marker=RAW-PROVIDER-SENTINEL tenant_context=tenant-beta "
    "session_context=session-beta endpoint_details=https://oauth-provider.invalid/token"
)
RAW_PROVIDER_RESPONSE = (
    "provider response failure-marker=RAW-RESPONSE-SENTINEL tenant_context=tenant-gamma "
    "session_context=session-gamma endpoint_details=https://oauth-provider.invalid/token"
)
RAW_OUTER_ERROR = (
    "outer failure-marker=RAW-OUTER-SENTINEL tenant_context=tenant-delta "
    "session_context=session-delta endpoint_details=https://oauth-provider.invalid/token"
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """These direct unit tests do not use the global database fixture."""
    yield


def _assert_no_raw_exception_material(log_text: str, *raw_values: str) -> None:
    for raw_value in raw_values:
        assert raw_value not in log_text
    for fragment in (
        "RAW-DECRYPT-SENTINEL",
        "RAW-PROVIDER-SENTINEL",
        "RAW-RESPONSE-SENTINEL",
        "RAW-OUTER-SENTINEL",
        "tenant_context=",
        "session_context=",
        "endpoint_details=",
        "oauth-provider.invalid",
    ):
        assert fragment not in log_text
    assert "Traceback" not in log_text
    assert "traceback" not in log_text


def test_decrypt_failure_log_is_class_only(monkeypatch, caplog):
    error = ValueError(RAW_DECRYPT_ERROR)
    monkeypatch.setattr(auto_refresh, "decrypt_value", Mock(side_effect=error))

    with caplog.at_level(logging.WARNING, logger="app.core.auto_refresh"):
        value, returned_error = auto_refresh._try_decrypt(
            "encrypted-value",
            "GUtenant01",
            "refresh token",
            key_version=1,
        )

    assert value is None
    assert returned_error is error
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_DECRYPT_ERROR)
    assert "Failed to decrypt refresh token" in log_text
    assert "exception_type=ValueError" in log_text
    assert "error_id=err_" in log_text


@pytest.mark.asyncio
async def test_provider_non_200_response_body_is_not_logged(monkeypatch, caplog):
    class FakeResponse:
        status_code = 502
        text = RAW_PROVIDER_RESPONSE

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(storage_router.httpx, "AsyncClient", FakeAsyncClient)

    with caplog.at_level(logging.ERROR, logger="app.modules.storage.router"):
        result = await storage_router.refresh_access_token(
            object(),
            "GUtenant01",
            "google_drive",
            "refresh-token-value",
        )

    assert result is None
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_PROVIDER_RESPONSE)
    assert "Token refresh failed for google_drive" in log_text
    assert "error_id=err_" in log_text
    assert "http_status=502" in log_text


@pytest.mark.asyncio
async def test_provider_refresh_exception_log_is_class_only(monkeypatch, caplog):
    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            raise RuntimeError(RAW_PROVIDER_ERROR)

    monkeypatch.setattr(storage_router.httpx, "AsyncClient", FakeAsyncClient)

    with caplog.at_level(logging.ERROR, logger="app.modules.storage.router"):
        result = await storage_router.refresh_access_token(
            object(),
            "GUtenant01",
            "google_drive",
            "refresh-token-value",
        )

    assert result is None
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_PROVIDER_ERROR)
    assert "Token refresh error for google_drive" in log_text
    assert "exception_type=RuntimeError" in log_text
    assert "error_id=err_" in log_text


class _ScalarResult:
    def __init__(self, row):
        self.row = row

    def scalar_one_or_none(self):
        return self.row


class _SessionDb:
    def __init__(self, row):
        self.row = row

    async def execute(self, *args, **kwargs):
        return _ScalarResult(self.row)


class _FailingDb:
    async def execute(self, *args, **kwargs):
        raise RuntimeError(RAW_OUTER_ERROR)


def _expired_session_row():
    return SimpleNamespace(
        refresh_token_encrypted="encrypted-refresh",
        access_token_encrypted="encrypted-access",
        key_version=1,
        expires_at=utc_now() - timedelta(hours=1),
    )


def _fake_decrypt(encrypted, user_id, key_version=None):
    if encrypted == "encrypted-refresh":
        return "refresh-token-value"
    if encrypted == "encrypted-access":
        return "access-token-value"
    raise AssertionError(f"unexpected encrypted input: {encrypted}")


@pytest.mark.asyncio
async def test_auto_refresh_provider_exception_log_is_class_only(monkeypatch, caplog):
    monkeypatch.setattr(auto_refresh, "decrypt_value", _fake_decrypt)
    monkeypatch.setattr(auto_refresh.token_manager, "store_token", lambda user_id, token: None)
    monkeypatch.setattr(
        storage_router,
        "refresh_access_token",
        AsyncMock(side_effect=RuntimeError(RAW_PROVIDER_ERROR)),
    )

    with caplog.at_level(logging.ERROR, logger="app.core.auto_refresh"):
        is_valid, token, status = await auto_refresh._refresh_from_db(
            "GUtenant01",
            _SessionDb(_expired_session_row()),
        )

    assert is_valid is False
    assert token is None
    assert status == auto_refresh.RefreshResult.PROVIDER_ERROR
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_PROVIDER_ERROR)
    assert "Async token refresh raised" in log_text
    assert "exception_type=RuntimeError" in log_text
    assert "error_id=err_" in log_text


@pytest.mark.asyncio
async def test_auto_refresh_outer_exception_log_is_class_only(caplog):
    with caplog.at_level(logging.ERROR, logger="app.core.auto_refresh"):
        is_valid, token, status = await auto_refresh._refresh_from_db("GUtenant01", _FailingDb())

    assert is_valid is False
    assert token is None
    assert status == auto_refresh.RefreshResult.PROVIDER_ERROR
    log_text = caplog.text
    _assert_no_raw_exception_material(log_text, RAW_OUTER_ERROR)
    assert "Error during silent refresh" in log_text
    assert "exception_type=RuntimeError" in log_text
    assert "error_id=err_" in log_text
