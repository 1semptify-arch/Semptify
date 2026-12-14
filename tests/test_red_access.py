"""Focused tests for RED traffic-light storage validation."""

import importlib
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import app.services.storage as storage_services
from app.core.stateless_oauth import StatelessOAuthManager
from app.core.user_context import StorageProvider, UserContext
from app.services.storage.local_disk import DEV_TOKEN

security_module = importlib.import_module("app.core.security")


@pytest.fixture(autouse=True)
def setup_test_database():
    """No-op override: these dependency-unit tests never touch the DB.

    The global conftest fixture otherwise runs full SQLAlchemy create_all for
    every test, which costs minutes on Windows without exercising anything here.
    """
    yield


def _user(access_token: str = "mock_access_token") -> UserContext:
    return UserContext(
        user_id="GUowner123",
        provider=StorageProvider.GOOGLE_DRIVE,
        storage_user_id="storage-user",
        access_token=access_token,
    )


@pytest.mark.anyio
async def test_red_access_returns_user_when_provider_confirms_token(monkeypatch):
    validation = AsyncMock(return_value=True)
    monkeypatch.setattr(StatelessOAuthManager, "validate_token_with_provider", validation)
    user = _user()

    result = await security_module.red_access(SimpleNamespace(), user)

    assert result is user
    validation.assert_awaited_once_with("google_drive", "mock_access_token")


@pytest.mark.anyio
async def test_red_access_rejects_when_provider_says_token_invalid(monkeypatch):
    validation = AsyncMock(return_value=False)
    monkeypatch.setattr(StatelessOAuthManager, "validate_token_with_provider", validation)

    with pytest.raises(HTTPException) as exc_info:
        await security_module.red_access(SimpleNamespace(), _user())

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail["error"] == "token_expired"
    assert exc_info.value.detail["level"] == "red"


@pytest.mark.anyio
async def test_red_access_fails_closed_when_validation_setup_errors(monkeypatch, caplog):
    validation = AsyncMock(return_value=True)
    monkeypatch.setattr(StatelessOAuthManager, "validate_token_with_provider", validation)
    sensitive_parts = (
        "zqxTenantTrace41",
        "vwrSessionTrace92",
        "/tenant-private/ReallySensitiveName.pdf",
        "provider-endpoint-prism",
    )

    def _broken_storage_factory(*args, **kwargs):
        raise RuntimeError("storage factory unavailable " + " ".join(sensitive_parts))

    monkeypatch.setattr(storage_services, "get_provider", _broken_storage_factory)

    with caplog.at_level(logging.WARNING, logger="semptify.security"):
        with pytest.raises(HTTPException) as exc_info:
            await security_module.red_access(SimpleNamespace(), _user())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "storage_validation_unavailable"
    validation.assert_not_called()

    security_records = [
        record
        for record in caplog.records
        if record.name == "semptify.security" and "RED access provider check failed" in record.getMessage()
    ]
    assert len(security_records) == 1
    log_message = security_records[0].getMessage()
    for sensitive_part in sensitive_parts:
        assert sensitive_part not in log_message
    assert "storage factory unavailable" not in log_message
    assert re.search(r"error_id=err_[A-Za-z0-9]{16}", log_message)
    assert "exception_type=RuntimeError" in log_message
    assert "cause_type=None" in log_message
    assert "http_status=None" in log_message
    assert "Traceback" not in caplog.text


@pytest.mark.anyio
async def test_red_access_accepts_dev_godmode_only_in_open_mode(monkeypatch):
    validation = AsyncMock(return_value=False)
    monkeypatch.setattr(StatelessOAuthManager, "validate_token_with_provider", validation)

    result = await security_module.red_access(SimpleNamespace(), _user(DEV_TOKEN))

    assert result.access_token == DEV_TOKEN
    validation.assert_not_called()

    monkeypatch.setattr(
        security_module,
        "get_settings",
        lambda: SimpleNamespace(security_mode="enforced"),
    )

    with pytest.raises(HTTPException) as exc_info:
        await security_module.red_access(SimpleNamespace(), _user(DEV_TOKEN))

    assert exc_info.value.status_code == 401
    validation.assert_awaited_once_with("google_drive", DEV_TOKEN)
