"""Regression tests for durable storage sessions and OAuth state."""

import asyncio
import importlib
import inspect
import logging
import re
from datetime import UTC, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import event, select, text
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql, sqlite

import app.core.database as database_core
from app.core.cookie_auth import sign_user_id
from app.core.database import get_engine, get_session_factory
from app.core.utc import utc_now
from app.models.models import FunctionAccessToken, OAuthState, Session as SessionModel, StorageConfig

storage_router = importlib.import_module("app.modules.storage.router")

pytestmark = pytest.mark.asyncio


def _oauth_error_query(response) -> dict:
    match = re.search(r"window\.location\.href = [\"']([^\"']+)", response.text)
    assert match, response.text[:500]
    return parse_qs(urlparse(match.group(1)).query)


def _assert_oauth_log_is_sanitized(log_text: str, sentinel: str, exception_type: str = "RuntimeError") -> None:
    assert sentinel not in log_text
    assert "Traceback" not in log_text
    assert f"exception_type={exception_type}" in log_text
    assert "error_id=err_" in log_text


def _force_providers_fallback(monkeypatch) -> None:
    """Hide only the static reconnect page so the endpoint uses its fallback renderer."""
    real_exists = Path.exists

    def exists_except_reconnect_page(path: Path) -> bool:
        if path.name == "providers-reconnect.html" and path.parent.name == "onboarding":
            return False
        return real_exists(path)

    monkeypatch.setattr(Path, "exists", exists_except_reconnect_page)


def _storage_router_log_text(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records if record.name == "app.modules.storage.router")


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


async def test_sqlite_engine_sets_bounded_busy_timeout():
    engine = get_engine()
    assert engine.dialect.name == "sqlite"

    async with engine.connect() as connection:
        result = await connection.execute(text("PRAGMA busy_timeout"))
        busy_timeout_ms = result.scalar_one()

    assert busy_timeout_ms == int(database_core.SQLITE_BUSY_TIMEOUT_SECONDS * 1000)


async def test_sqlite_same_user_session_write_burst_serializes_without_lock_errors():
    """Regression: 50 concurrent first writes for one user must serialize.

    Before the bounded busy timeout this burst produced explicit
    'database is locked' OperationalErrors in a scratch file-backed DB.
    """
    user_id = "GUburst50w"
    factory = get_session_factory()
    writes = [(f"access-token-{index}", f"refresh-token-{index}") for index in range(50)]

    results = await asyncio.gather(
        *(_save_numbered_session(factory, user_id, index) for index in range(50)),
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


async def test_storage_entry_redirect_encodes_same_site_return_to(client):
    return_to = "/dc/read/doc_123?view=plain"
    client.cookies.set("semptify_uid", sign_user_id("GUowner123"))

    response = await client.get("/storage/entry", params={"return_to": return_to}, follow_redirects=False)

    assert response.status_code == 302
    location = response.headers["location"]
    parsed = urlparse(location)
    assert parsed.path == "/storage/reconnect"
    assert parse_qs(parsed.query)["return_to"] == [return_to]


async def test_storage_entry_redirect_drops_external_return_to(client):
    client.cookies.set("semptify_uid", sign_user_id("GUowner123"))

    response = await client.get(
        "/storage/entry",
        params={"return_to": "https://evil.example/phish"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "/storage/reconnect"


async def test_initiate_oauth_persists_only_same_site_return_to(client, db_session, monkeypatch):
    monkeypatch.setattr(
        storage_router,
        "_get_settings",
        lambda: SimpleNamespace(public_base_url=None, google_drive_client_id="test-client-id"),
    )
    return_to = "/dc/read/doc_123?view=plain"

    response = await client.get(
        "/storage/auth/google_drive",
        params={"role": "tenant", "return_to": return_to},
        follow_redirects=False,
    )

    assert response.status_code == 302
    state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
    result = await db_session.execute(select(OAuthState).where(OAuthState.id == state))
    row = result.scalar_one()
    assert row.return_to == return_to

    external_response = await client.get(
        "/storage/auth/google_drive",
        params={"role": "tenant", "return_to": "https://evil.example/phish"},
        follow_redirects=False,
    )

    assert external_response.status_code == 302
    external_state = parse_qs(urlparse(external_response.headers["location"]).query)["state"][0]
    result = await db_session.execute(select(OAuthState).where(OAuthState.id == external_state))
    external_row = result.scalar_one()
    assert external_row.return_to is None


async def test_reconnect_silent_reauth_urlencodes_return_to(client, monkeypatch):
    return_to = "/dc/read/doc_123?view=plain&x=1"
    user_id = "GUowner123"
    monkeypatch.setattr(storage_router, "get_valid_session", AsyncMock(return_value=None))
    client.cookies.set("semptify_uid", sign_user_id(user_id))

    response = await client.get("/storage/reconnect", params={"return_to": return_to}, follow_redirects=False)

    assert response.status_code == 302
    location = response.headers["location"]
    parsed = urlparse(location)
    assert parsed.path == "/storage/auth/google_drive"
    query = parse_qs(parsed.query)
    assert query["existing_uid"] == [user_id]
    assert query["return_to"] == [return_to]


async def test_oauth_callback_restores_same_site_return_to_with_escaped_query(client, db_session, monkeypatch):
    state = "db-backed-return-state"
    return_to = "/dc/read/doc_123?view=plain&x=1"
    db_session.add(
        OAuthState(
            id=state,
            provider="google_drive",
            role="tenant",
            return_to=return_to,
            created_at=utc_now(),
            expires_at=utc_now() + timedelta(minutes=15),
        )
    )
    await db_session.commit()

    monkeypatch.setattr(
        storage_router,
        "_exchange_code",
        AsyncMock(
            return_value={
                "access_token": "return-access-token",
                "refresh_token": "return-refresh-token",
                "expires_in": 3600,
            }
        ),
    )
    monkeypatch.setattr(storage_router, "_fetch_oauth_identity", AsyncMock(return_value={"provider_subject": "provider-subject-return"}))

    from app.modules.onboarding import gates as onboarding_gates

    gate_calls = []

    async def vault_ready(*args, **kwargs):
        gate_calls.append((args, kwargs))
        return True

    monkeypatch.setattr(onboarding_gates, "check_gate", vault_ready)

    import app.services.storage as storage_services

    monkeypatch.setattr(storage_services, "get_provider", lambda *args, **kwargs: None)

    response = await client.get(f"/storage/callback/google_drive?code=oauth-code&state={state}")

    assert response.status_code == 200
    assert "url=/dc/read/doc_123?view=plain&amp;x=1" in response.text
    assert "url=https://" not in response.text
    assert gate_calls


async def test_generate_providers_html_sanitizes_direct_error_info():
    sentinel = "crafted-provider-error-DO-NOT-REFLECT"
    html = storage_router._generate_providers_html(
        error_info={
            "code": f"oauth_callback_failed<script>{sentinel}",
            "message": f"<img src=x onerror=alert(1)>{sentinel}\r\nFORGED-LOG-LINE",
            "provider": f"google_drive<script>{sentinel}",
        }
    )

    assert sentinel not in html
    assert "FORGED-LOG-LINE" not in html
    assert "onerror=alert" not in html
    assert storage_router.OAUTH_CALLBACK_ERROR_MESSAGE in html
    assert "Error code: unknown | Provider: unknown" in html


async def test_storage_providers_fallback_crafted_error_query_is_not_reflected_or_logged(client, monkeypatch, caplog):
    _force_providers_fallback(monkeypatch)
    sentinel = "crafted-providers-query-DO-NOT-REFLECT"
    params = {
        "error": f"oauth_callback_failed<script>{sentinel}\r\nFORGED-ERROR-LINE",
        "message": f"<img src=x onerror=alert(1)>{sentinel}\r\nFORGED-MESSAGE-LINE",
        "provider": f"google_drive<script>{sentinel}\r\nFORGED-PROVIDER-LINE",
    }

    with caplog.at_level(logging.WARNING, logger="app.modules.storage.router"):
        response = await client.get("/storage/providers", params=params)

    assert response.status_code == 200
    assert sentinel not in response.text
    assert "FORGED-ERROR-LINE" not in response.text
    assert "FORGED-MESSAGE-LINE" not in response.text
    assert "FORGED-PROVIDER-LINE" not in response.text
    assert "onerror=alert" not in response.text
    assert storage_router.OAUTH_CALLBACK_ERROR_MESSAGE in response.text
    assert "Error code: unknown | Provider: unknown" in response.text

    router_logs = _storage_router_log_text(caplog)
    assert sentinel not in router_logs
    assert "FORGED-ERROR-LINE" not in router_logs
    assert "FORGED-MESSAGE-LINE" not in router_logs
    assert "FORGED-PROVIDER-LINE" not in router_logs
    assert "error_code=unknown" in router_logs
    assert "provider=unknown" in router_logs


async def test_storage_providers_fallback_preserves_finite_oauth_error_values(client, monkeypatch):
    _force_providers_fallback(monkeypatch)
    trusted_message = "Invalid or expired state. Please try connecting your storage again."

    response = await client.get(
        "/storage/providers",
        params={
            "error": "oauth_callback_failed",
            "message": trusted_message,
            "provider": "google_drive",
        },
    )

    assert response.status_code == 200
    assert trusted_message in response.text
    assert "Error code: oauth_callback_failed | Provider: google_drive" in response.text


async def test_initiate_oauth_unexpected_error_is_sanitized(client, monkeypatch, caplog):
    sentinel = "tenant-private-path-OAUTH-INITIATE-DO-NOT-LEAK"

    async def fail_cleanup(_db):
        raise RuntimeError(f"provider cleanup failed for {sentinel}")

    monkeypatch.setattr(storage_router, "_cleanup_expired_states", fail_cleanup)

    with caplog.at_level(logging.ERROR, logger="app.modules.storage.router"):
        response = await client.get("/storage/auth/google_drive?role=tenant", follow_redirects=False)

    assert response.status_code == 200
    assert "oauth_initiation_failed" in response.text
    assert sentinel not in response.text

    query = _oauth_error_query(response)
    assert query["error"] == ["oauth_initiation_failed"]
    assert query["provider"] == ["google_drive"]
    assert sentinel not in str(query)

    _assert_oauth_log_is_sanitized(caplog.text, sentinel)


async def test_oauth_callback_unexpected_error_is_sanitized(client, db_session, monkeypatch, caplog):
    sentinel = "tenant-private-path-OAUTH-CALLBACK-DO-NOT-LEAK"
    state = "callback-unexpected-state"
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

    exchange = AsyncMock(side_effect=RuntimeError(f"provider token endpoint exposed {sentinel}"))
    monkeypatch.setattr(storage_router, "_exchange_code", exchange)

    with caplog.at_level(logging.ERROR, logger="app.modules.storage.router"):
        response = await client.get(f"/storage/callback/google_drive?code=oauth-code&state={state}")

    assert response.status_code == 200
    assert "oauth_callback_failed" in response.text
    assert sentinel not in response.text

    query = _oauth_error_query(response)
    assert query["error"] == ["oauth_callback_failed"]
    assert query["provider"] == ["google_drive"]
    assert sentinel not in str(query)

    _assert_oauth_log_is_sanitized(caplog.text, sentinel)


async def test_oauth_callback_untrusted_http_detail_is_not_logged_or_reflected(client, db_session, monkeypatch, caplog):
    sentinel = "provider-controlled-body-OAUTH-HTTP-DETAIL-DO-NOT-LEAK"
    state = "callback-http-detail-state"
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
        side_effect=HTTPException(
            status_code=400,
            detail={
                "error": "token_exchange_failed",
                "message": f"Token exchange failed for google_drive: {sentinel}",
            },
        )
    )
    monkeypatch.setattr(storage_router, "_exchange_code", exchange)

    with caplog.at_level(logging.WARNING, logger="app.modules.storage.router"):
        response = await client.get(f"/storage/callback/google_drive?code=oauth-code&state={state}")

    assert response.status_code == 200
    assert "oauth_callback_failed" in response.text
    assert sentinel not in response.text

    query = _oauth_error_query(response)
    assert query["error"] == ["oauth_callback_failed"]
    assert query["message"] == ["The storage provider could not complete the connection. Please try again."]
    assert sentinel not in str(query)

    assert sentinel not in caplog.text
    assert "Traceback" not in caplog.text
    assert "status_code=400" in caplog.text


async def test_oauth_error_url_preserves_safe_return_to():
    error_url = storage_router._oauth_error_url(
        "google_drive",
        "Connection failed & needs retry",
        "/dc/read/doc_123?view=plain",
    )

    parsed = urlparse(error_url)
    query = parse_qs(parsed.query)
    assert parsed.path == "/storage/providers"
    assert query["error"] == ["oauth_callback_failed"]
    assert query["provider"] == ["google_drive"]
    assert query["message"] == ["Connection failed & needs retry"]
    assert query["return_to"] == ["/dc/read/doc_123?view=plain"]


async def test_oauth_callback_invalid_state_keeps_safe_user_message(client):
    response = await client.get("/storage/callback/google_drive?code=oauth-code&state=missing-state")

    assert response.status_code == 200
    query = _oauth_error_query(response)
    assert query["error"] == ["oauth_callback_failed"]
    assert query["provider"] == ["google_drive"]
    assert query["message"] == ["Invalid or expired state. Please try connecting your storage again."]


async def test_oauth_callback_error_redirect_normalizes_unknown_provider(client):
    response = await client.get("/storage/callback/not-a-real-provider?code=oauth-code&state=missing-state")

    assert response.status_code == 200
    query = _oauth_error_query(response)
    assert query["error"] == ["oauth_callback_failed"]
    assert query["provider"] == ["unknown"]
    assert "not-a-real-provider" not in response.text


async def test_exchange_code_non_200_does_not_read_or_propagate_provider_error(monkeypatch):
    sentinel = "provider-response-body-TOKEN-EXCHANGE-DO-NOT-LEAK"
    created_clients = []

    class ProviderErrorResponse:
        status_code = 502

        def __init__(self):
            self.json_reads = 0
            self.text_reads = 0

        def json(self):
            self.json_reads += 1
            return {"error_description": f"provider rejected tenant path {sentinel}"}

        @property
        def text(self):
            self.text_reads += 1
            return f"provider raw body {sentinel}"

    class ProviderErrorClient:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.posts = []
            self.response = None
            created_clients.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback_obj):
            self.exit_exception_type = exc_type
            return False

        async def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            self.response = ProviderErrorResponse()
            return self.response

    monkeypatch.setattr(storage_router.httpx, "AsyncClient", ProviderErrorClient)

    with pytest.raises(HTTPException) as exc_info:
        await storage_router._exchange_code("google_drive", "oauth-code", "http://test/storage/callback/google_drive")

    assert exc_info.value.status_code == 400
    detail_text = str(exc_info.value.detail)
    assert sentinel not in detail_text
    assert "The storage provider could not complete the connection. Please try again." in detail_text

    client = created_clients[-1]
    assert client.posts
    assert client.response is not None
    assert client.response.json_reads == 0
    assert client.response.text_reads == 0


async def test_oauth_error_handlers_have_no_raw_exception_or_traceback_logging():
    source = "".join(
        inspect.getsource(func)
        for func in (
            storage_router.initiate_oauth,
            storage_router.oauth_callback,
            storage_router._exchange_code,
        )
    )

    assert "traceback.print_exc" not in source
    assert "logger.exception" not in source
    assert "exc_info=True" not in source
    assert "error_msg" not in source
    assert "response.text" not in source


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
