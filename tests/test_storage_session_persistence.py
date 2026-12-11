"""Regression tests for durable storage sessions and OAuth state."""

import importlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.core.database import get_session_factory
from app.core.utc import utc_now
from app.models.models import OAuthState, Session as SessionModel

storage_router = importlib.import_module("app.modules.storage.router")

pytestmark = pytest.mark.asyncio


async def test_storage_router_has_no_process_local_session_state():
    assert not hasattr(storage_router, "SESSIONS")
    assert not hasattr(storage_router, "OAUTH_STATES")


async def test_session_round_trip_uses_database_across_connections(db_session):
    user_id = "GUmulti01"
    expires_at = utc_now() + timedelta(hours=1)

    await storage_router.save_session_to_db(
        db_session,
        user_id=user_id,
        provider="google_drive",
        access_token="access-token-1",
        refresh_token="refresh-token-1",
        expires_at=expires_at,
    )

    factory = get_session_factory()
    async with factory() as second_connection:
        loaded = await storage_router.get_session_from_db(second_connection, user_id)

    assert loaded is not None
    assert loaded["user_id"] == user_id
    assert loaded["provider"] == "google_drive"
    assert loaded["access_token"] == "access-token-1"
    assert loaded["refresh_token"] == "refresh-token-1"

    result = await db_session.execute(select(SessionModel).where(SessionModel.user_id == user_id))
    row = result.scalar_one()
    assert row.access_token_encrypted != "access-token-1"
    assert row.refresh_token_encrypted != "refresh-token-1"


async def test_get_session_ignores_legacy_inmemory_session(db_session, monkeypatch):
    user_id = "GUlegacy1"
    monkeypatch.setattr(
        storage_router,
        "SESSIONS",
        {
            user_id: {
                "user_id": user_id,
                "provider": "google_drive",
                "access_token": "legacy-access-token",
                "refresh_token": "legacy-refresh-token",
            }
        },
        raising=False,
    )

    assert await storage_router.get_session_from_db(db_session, user_id) is None


async def test_initiate_oauth_persists_state_in_database(client, db_session, monkeypatch):
    monkeypatch.setattr(
        storage_router,
        "_get_settings",
        lambda: SimpleNamespace(public_base_url=None, google_drive_client_id="test-client-id"),
    )

    response = await client.get("/storage/auth/google_drive?role=tenant", follow_redirects=False)

    assert response.status_code == 302
    location = response.headers["location"]
    state = parse_qs(urlparse(location).query)["state"][0]

    result = await db_session.execute(select(OAuthState).where(OAuthState.id == state))
    row = result.scalar_one_or_none()
    assert row is not None
    assert row.provider == "google_drive"
    assert row.role == "tenant"
    assert row.expires_at is not None


async def test_oauth_callback_rejects_state_not_in_db_even_if_legacy_memory_present(client, monkeypatch):
    state = "legacy-only-state"
    monkeypatch.setattr(
        storage_router,
        "OAUTH_STATES",
        {
            state: {
                "provider": "google_drive",
                "role": "tenant",
                "created_at": utc_now(),
                "expires_at": utc_now() + timedelta(minutes=15),
            }
        },
        raising=False,
    )
    exchange = AsyncMock(return_value={"access_token": "should-not-be-used"})
    monkeypatch.setattr(storage_router, "_exchange_code", exchange)

    response = await client.get(f"/storage/callback/google_drive?code=oauth-code&state={state}")

    assert response.status_code == 200
    assert "oauth_callback_failed" in response.text
    exchange.assert_not_awaited()


async def test_oauth_callback_consumes_db_state_and_persists_session(client, db_session, monkeypatch):
    state = "db-backed-state"
    db_session.add(
        OAuthState(
            id=state,
            provider="google_drive",
            role="tenant",
            created_at=utc_now(),
            expires_at=utc_now() + timedelta(minutes=15),
        )
    )
    await db_session.commit()

    exchange = AsyncMock(
        return_value={
            "access_token": "multi-instance-access-token",
            "refresh_token": "multi-instance-refresh-token",
            "expires_in": 3600,
        }
    )
    identity = AsyncMock(return_value={"provider_subject": "provider-subject-1"})
    monkeypatch.setattr(storage_router, "_exchange_code", exchange)
    monkeypatch.setattr(storage_router, "_fetch_oauth_identity", identity)

    import app.services.storage as storage_services

    monkeypatch.setattr(storage_services, "get_provider", lambda *args, **kwargs: None)

    response = await client.get(f"/storage/callback/google_drive?code=oauth-code&state={state}")

    assert response.status_code == 200
    assert "Redirecting" in response.text

    replay_response = await client.get(f"/storage/callback/google_drive?code=oauth-code&state={state}")
    assert replay_response.status_code == 200
    assert "oauth_callback_failed" in replay_response.text

    exchange.assert_awaited_once()
    identity.assert_awaited_once()

    result = await db_session.execute(select(OAuthState).where(OAuthState.id == state))
    assert result.scalar_one_or_none() is None

    result = await db_session.execute(select(SessionModel))
    session_row = result.scalar_one()
    assert session_row.provider == "google_drive"
    assert session_row.access_token_encrypted != "multi-instance-access-token"
    assert session_row.refresh_token_encrypted != "multi-instance-refresh-token"

    loaded = await storage_router.get_session_from_db(db_session, session_row.user_id)
    assert loaded is not None
    assert loaded["access_token"] == "multi-instance-access-token"
    assert loaded["refresh_token"] == "multi-instance-refresh-token"

    set_cookies = response.headers.get_list("set-cookie")
    assert any(cookie.startswith("semptify_uid=") for cookie in set_cookies)
