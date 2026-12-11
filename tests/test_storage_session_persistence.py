"""Regression tests for durable storage sessions and OAuth state."""

import importlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.core.cookie_auth import sign_user_id
from app.core.database import get_session_factory
from app.core.utc import utc_now
from app.models.models import FunctionAccessToken, OAuthState, Session as SessionModel, StorageConfig

storage_router = importlib.import_module("app.modules.storage.router")

pytestmark = pytest.mark.asyncio


async def _seed_storage_session(db_session, user_id: str, access_token: str = "access-token") -> None:
    await storage_router.save_session_to_db(
        db_session,
        user_id=user_id,
        provider="google_drive",
        access_token=access_token,
        refresh_token="refresh-token",
        expires_at=utc_now() + timedelta(hours=1),
    )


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


async def test_storage_status_missing_cookie_is_unauthenticated(client):
    response = await client.get("/storage/status")

    assert response.status_code == 200
    assert response.json() == {"authenticated": False}


async def test_storage_status_rejects_raw_victim_user_id_without_leaking_token(client, db_session):
    victim_id = "GUvictim01"
    await _seed_storage_session(db_session, victim_id, access_token="victim-access-token")

    client.cookies.set("semptify_uid", victim_id)
    response = await client.get("/storage/status")

    assert response.status_code == 200
    data = response.json()
    assert data["authenticated"] is False
    assert data["reason"] == "invalid_cookie"
    assert "access_token" not in data
    assert data.get("user_id") is None


async def test_storage_status_rejects_tampered_signed_cookie_without_leaking_token(client, db_session):
    victim_id = "GUvictim02"
    await _seed_storage_session(db_session, victim_id, access_token="victim-access-token")
    signed_cookie = sign_user_id(victim_id)
    tampered_cookie = signed_cookie[:-1] + ("0" if signed_cookie[-1] != "0" else "1")

    client.cookies.set("semptify_uid", tampered_cookie)
    response = await client.get("/storage/status")

    assert response.status_code == 200
    data = response.json()
    assert data["authenticated"] is False
    assert data["reason"] == "invalid_cookie"
    assert "access_token" not in data


async def test_storage_status_accepts_valid_signed_cookie_and_uses_raw_user_id(client, db_session):
    user_id = "GUowner123"
    await _seed_storage_session(db_session, user_id, access_token="owner-access-token")

    client.cookies.set("semptify_uid", sign_user_id(user_id))
    response = await client.get("/storage/status")

    assert response.status_code == 200
    data = response.json()
    assert data["authenticated"] is True
    assert data["user_id"] == user_id
    assert data["provider"] == "google_drive"
    assert data["role"] == "tenant"
    assert data["access_token"] == "owner-access-token"


async def test_storage_session_missing_cookie_is_unauthenticated(client):
    response = await client.get("/storage/session")

    assert response.status_code == 200
    assert response.json() == {"authenticated": False}


async def test_storage_session_rejects_raw_victim_user_id(client, db_session):
    victim_id = "GUvictim03"
    await _seed_storage_session(db_session, victim_id, access_token="victim-access-token")

    client.cookies.set("semptify_uid", victim_id)
    response = await client.get("/storage/session")

    assert response.status_code == 200
    data = response.json()
    assert data == {"authenticated": False, "reason": "invalid_cookie"}
    assert "access_token" not in data


async def test_storage_session_accepts_valid_signed_cookie_without_access_token(client, db_session):
    user_id = "GUowner124"
    await _seed_storage_session(db_session, user_id, access_token="owner-access-token")

    client.cookies.set("semptify_uid", sign_user_id(user_id))
    response = await client.get("/storage/session")

    assert response.status_code == 200
    data = response.json()
    assert data["authenticated"] is True
    assert data["user_id"] == user_id
    assert data["session_present"] is True
    assert data["needs_reauth"] is False
    assert "access_token" not in data


async def test_storage_session_status_missing_cookie(client):
    response = await client.get("/storage/session/status")

    assert response.status_code == 200
    data = response.json()
    assert data["has_session"] is False
    assert data["is_valid"] is False


async def test_storage_session_status_rejects_invalid_cookie(client, db_session):
    victim_id = "GUvictim04"
    await _seed_storage_session(db_session, victim_id, access_token="victim-access-token")
    db_session.add(
        StorageConfig(
            user_id=victim_id,
            primary_provider="google_drive",
            connected_providers="google_drive",
        )
    )
    await db_session.commit()

    client.cookies.set("semptify_uid", victim_id)
    response = await client.get("/storage/session/status")

    assert response.status_code == 200
    data = response.json()
    assert data["has_session"] is True
    assert data["is_valid"] is False
    assert data.get("user_id") is None


async def test_storage_session_status_accepts_valid_signed_cookie_with_db_session_and_storage(client, db_session):
    user_id = "GUowner125"
    await _seed_storage_session(db_session, user_id, access_token="owner-access-token")
    db_session.add(
        StorageConfig(
            user_id=user_id,
            primary_provider="google_drive",
            connected_providers="google_drive",
        )
    )
    await db_session.commit()

    client.cookies.set("semptify_uid", sign_user_id(user_id))
    response = await client.get("/storage/session/status")

    assert response.status_code == 200
    data = response.json()
    assert data["has_session"] is True
    assert data["is_valid"] is True
    assert data["user_id"] == user_id
    assert data["provider"] == "google_drive"
    assert data["role"] == "tenant"
    assert data["has_storage"] is True


async def test_prepare_reconnect_raw_victim_user_id_cannot_delete_session(client, db_session, monkeypatch):
    victim_id = "GUvictim05"
    await _seed_storage_session(db_session, victim_id, access_token="victim-access-token")
    monkeypatch.setattr(storage_router, "validate_token_with_provider", AsyncMock(return_value=False))
    monkeypatch.setattr(storage_router, "refresh_access_token", AsyncMock(return_value=None))

    client.cookies.set("semptify_uid", victim_id)
    response = await client.post("/storage/prepare-reconnect")

    assert response.status_code == 200
    assert response.json()["ready_for_reconnect"] is True
    result = await db_session.execute(select(SessionModel).where(SessionModel.user_id == victim_id))
    assert result.scalar_one_or_none() is not None


async def test_function_token_issue_rejects_raw_victim_user_id(client, db_session):
    victim_id = "GUvictim06"
    await _seed_storage_session(db_session, victim_id, access_token="victim-access-token")

    client.cookies.set("semptify_uid", victim_id)
    response = await client.post("/storage/function-token/issue")

    assert response.status_code == 401
    assert "token" not in response.json()


async def test_function_token_issue_verify_roundtrip_uses_durable_rows(client, db_session, monkeypatch):
    user_id = "GUowner126"
    await _seed_storage_session(db_session, user_id, access_token="owner-access-token")
    monkeypatch.setattr(storage_router, "_vault_access_ready", AsyncMock(return_value=(True, "enabled")))

    client.cookies.set("semptify_uid", sign_user_id(user_id))
    issue_response = await client.post("/storage/function-token/issue")

    assert issue_response.status_code == 200
    issued = issue_response.json()
    assert issued["success"] is True
    assert issued["token"]

    factory = get_session_factory()
    async with factory() as second_connection:
        result = await second_connection.execute(select(FunctionAccessToken))
        token_row = result.scalar_one()
    assert token_row.user_id == user_id
    assert token_row.token_hash != issued["token"]
    assert issued["token"] not in str(token_row.__dict__)
    assert token_row.context["reason"] == "vault_functions"

    verify_response = await client.get(
        "/storage/function-token/verify",
        headers={"X-Function-Token": issued["token"]},
    )

    assert verify_response.status_code == 200
    verified = verify_response.json()
    assert verified["valid"] is True
    assert verified["user_id"] == user_id
    assert verified["needs_reauth"] is False
    assert verified["context"]["document_ids"] == ["*"]

    logout_response = await client.post("/storage/logout")
    assert logout_response.status_code == 200

    async with factory() as third_connection:
        result = await third_connection.execute(select(FunctionAccessToken))
        revoked_row = result.scalar_one()
    assert revoked_row.revoked_at is not None
