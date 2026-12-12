"""Regression tests for durable storage sessions and OAuth state."""

import asyncio
import importlib
from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql, sqlite

from app.core.database import get_engine, get_session_factory
from app.core.utc import utc_now
from app.models.models import OAuthState, Session as SessionModel

storage_router = importlib.import_module("app.modules.storage.router")

pytestmark = pytest.mark.asyncio


def _session_upsert_values(user_id: str = "GUcompile1") -> dict:
    now = utc_now()
    return {
        "user_id": user_id,
        "provider": "google_drive",
        "access_token_encrypted": "encrypted-access",
        "refresh_token_encrypted": "encrypted-refresh",
        "key_version": 0,
        "authenticated_at": now,
        "last_activity": now,
        "expires_at": now + timedelta(hours=1),
    }


async def _save_numbered_session(factory, user_id: str, index: int) -> None:
    async with factory() as session:
        await storage_router.save_session_to_db(
            session,
            user_id=user_id,
            provider="google_drive",
            access_token=f"access-token-{index}",
            refresh_token=f"refresh-token-{index}",
            expires_at=utc_now() + timedelta(hours=1),
        )


async def test_session_upsert_uses_atomic_conflict_write_for_supported_dialects():
    values = _session_upsert_values()

    for dialect_name, dialect in (
        ("postgresql", postgresql.dialect()),
        ("sqlite", sqlite.dialect()),
    ):
        statement = storage_router._build_session_upsert(dialect_name, values)
        compiled = str(statement.compile(dialect=dialect)).upper()

        assert "ON CONFLICT" in compiled
        assert "DO UPDATE" in compiled
        assert "ROLE_AUTHORIZED_AT" not in compiled


async def test_session_upsert_rejects_unsupported_database_dialects():
    with pytest.raises(RuntimeError, match="Unsupported database dialect"):
        storage_router._build_session_upsert("mysql", _session_upsert_values())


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


async def test_save_session_write_emits_atomic_upsert_statement(db_session):
    statements = []

    def capture_insert(conn, cursor, statement, parameters, context, executemany):
        if "INSERT INTO SESSIONS" in statement.upper():
            statements.append(statement.upper())

    engine = get_engine()
    event.listen(engine.sync_engine, "before_cursor_execute", capture_insert)
    try:
        await storage_router.save_session_to_db(
            db_session,
            user_id="GUatomic00",
            provider="google_drive",
            access_token="access-token-upsert",
            refresh_token="refresh-token-upsert",
            expires_at=utc_now() + timedelta(hours=1),
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture_insert)

    assert statements
    assert all("ON CONFLICT" in statement and "DO UPDATE" in statement for statement in statements)


async def test_concurrent_first_session_save_is_atomic_and_coherent():
    user_id = "GUatomic01"
    factory = get_session_factory()
    writes = [(f"access-token-{index}", f"refresh-token-{index}") for index in range(8)]

    results = await asyncio.gather(
        *(_save_numbered_session(factory, user_id, index) for index in range(8)),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [str(error) for error in errors]

    async with factory() as verify_session:
        result = await verify_session.execute(select(SessionModel).where(SessionModel.user_id == user_id))
        rows = result.scalars().all()
        loaded = await storage_router.get_session_from_db(verify_session, user_id)

    assert len(rows) == 1
    assert loaded is not None
    assert (loaded["access_token"], loaded["refresh_token"]) in writes


async def test_concurrent_session_updates_keep_token_pairs_coherent():
    user_id = "GUatomic02"
    factory = get_session_factory()

    async with factory() as session:
        await storage_router.save_session_to_db(
            session,
            user_id=user_id,
            provider="google_drive",
            access_token="access-token-initial",
            refresh_token="refresh-token-initial",
            expires_at=utc_now() + timedelta(hours=1),
        )

    writes = [(f"access-token-{index}", f"refresh-token-{index}") for index in range(8)]
    results = await asyncio.gather(
        *(_save_numbered_session(factory, user_id, index) for index in range(8)),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [str(error) for error in errors]

    async with factory() as verify_session:
        loaded = await storage_router.get_session_from_db(verify_session, user_id)

    assert loaded is not None
    assert (loaded["access_token"], loaded["refresh_token"]) in writes


async def test_save_session_upsert_is_visible_when_row_is_already_in_identity_map(db_session):
    user_id = "GUatomic03"

    await storage_router.save_session_to_db(
        db_session,
        user_id=user_id,
        provider="google_drive",
        access_token="access-token-old",
        refresh_token="refresh-token-old",
        expires_at=utc_now() + timedelta(hours=1),
    )
    first = await storage_router.get_session_from_db(db_session, user_id)
    assert first is not None
    assert first["access_token"] == "access-token-old"

    await storage_router.save_session_to_db(
        db_session,
        user_id=user_id,
        provider="google_drive",
        access_token="access-token-new",
        refresh_token="refresh-token-new",
        expires_at=utc_now() + timedelta(hours=2),
    )
    loaded = await storage_router.get_session_from_db(db_session, user_id)

    assert loaded is not None
    assert loaded["access_token"] == "access-token-new"
    assert loaded["refresh_token"] == "refresh-token-new"


async def test_save_session_upsert_preserves_role_authorization_timestamp(db_session):
    user_id = "GUatomic04"

    await storage_router.save_session_to_db(
        db_session,
        user_id=user_id,
        provider="google_drive",
        access_token="access-token-initial",
        refresh_token="refresh-token-initial",
        expires_at=utc_now() + timedelta(hours=1),
    )
    result = await db_session.execute(select(SessionModel).where(SessionModel.user_id == user_id))
    row = result.scalar_one()
    expected_role_authorized_at = utc_now()
    row.role_authorized_at = expected_role_authorized_at
    await db_session.commit()

    await storage_router.save_session_to_db(
        db_session,
        user_id=user_id,
        provider="google_drive",
        access_token="access-token-updated",
        refresh_token="refresh-token-updated",
        expires_at=utc_now() + timedelta(hours=2),
    )

    factory = get_session_factory()
    async with factory() as verify_session:
        result = await verify_session.execute(select(SessionModel).where(SessionModel.user_id == user_id))
        stored = result.scalar_one()

    assert stored.role_authorized_at is not None
    stored_role_authorized_at = stored.role_authorized_at
    if stored_role_authorized_at.tzinfo is None:
        stored_role_authorized_at = stored_role_authorized_at.replace(tzinfo=UTC)
    assert stored_role_authorized_at == expected_role_authorized_at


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
