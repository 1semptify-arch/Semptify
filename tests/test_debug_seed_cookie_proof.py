"""Cookie-proof regression coverage for /debug/seed-test-user and the SDK cookie adapter.

Invariant (AGENTS.md — "Standing Security Rule: Cookie Issuance Requires Fresh
Cryptographic Proof", declared dev exception): the dev seed fixture may mint an
auth cookie only in an explicitly local development instance —
SECURITY_MODE=open AND SEMPTIFY_ENV=development AND no DEPLOY_TARGET. Every
other combination must fail closed before any state change: 404, no database
write, no Set-Cookie.

The SDK cookie adapter is covered here too because the same standing rule
makes core the single issuing authority: the adapter must produce exactly the
core cookie contract (attributes + atomic idle marker), never a parallel one.
"""

from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine as create_sync_engine, event as sa_event, text

import app.modules.context_engine.explanation_entries as explanation_entries
import app.modules.context_engine.retrieval as retrieval
from app.core.config import get_settings
from app.core.context_envelope import Pillar
from app.core.cookie_auth import verify_user_id
from app.core.database import Base, close_db, get_db, get_session_factory
from app.core.oauth_token_manager import token_manager
from app.core.session_idle import verify_idle_marker
from app.modules.debug import router as debug_router
from app.modules.debug.router import DEV_SEED_USER_ID
from app.modules.ui_composer.explanation import get_explanation_for_guide

BASE_URL = "http://testserver"
JOURNAL_CREATE_PATH = "/gui/record/journal/create"


@pytest.fixture
async def seed_client():
    """Minimal app mounting only the debug router — no other middleware or
    route can emit a cookie, so Set-Cookie assertions are airtight."""
    app = FastAPI()
    app.include_router(debug_router.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url=BASE_URL) as ac:
        yield ac
    token_manager.tokens.pop(DEV_SEED_USER_ID, None)


async def _seed_row_exists() -> bool:
    factory = get_session_factory()
    async with factory() as db:
        result = await db.execute(text("SELECT id FROM users WHERE id = :uid"), {"uid": DEV_SEED_USER_ID})
        return result.scalar_one_or_none() is not None


def _set_cookies(response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _assert_no_auth_cookie(response) -> None:
    for header in _set_cookies(response):
        assert not header.startswith("semptify_uid="), f"refusal path leaked an auth cookie: {header}"


@pytest.fixture
def clean_dev_env(monkeypatch):
    """Explicit full local-dev mode: open security (conftest), development
    env, no deploy target."""
    monkeypatch.setenv("SEMPTIFY_ENV", "development")
    monkeypatch.delenv("DEPLOY_TARGET", raising=False)


# --- Failure ordering: every non-dev-mode combination fails closed ----------


async def test_seed_blocked_when_semptify_env_production(seed_client, monkeypatch):
    monkeypatch.setenv("SEMPTIFY_ENV", "production")
    monkeypatch.delenv("DEPLOY_TARGET", raising=False)

    r = await seed_client.post("/debug/seed-test-user", follow_redirects=False)

    assert r.status_code == 404
    _assert_no_auth_cookie(r)
    assert not _set_cookies(r), "refusal must emit no cookies at all"
    assert not await _seed_row_exists(), "refusal must happen before any state change"


async def test_seed_blocked_when_semptify_env_unset(seed_client, monkeypatch):
    """Unset SEMPTIFY_ENV defaults to production — fails closed, not open."""
    monkeypatch.delenv("SEMPTIFY_ENV", raising=False)
    monkeypatch.delenv("DEPLOY_TARGET", raising=False)

    r = await seed_client.post("/debug/seed-test-user", follow_redirects=False)

    assert r.status_code == 404
    _assert_no_auth_cookie(r)
    assert not await _seed_row_exists()


async def test_seed_blocked_when_deploy_target_set(seed_client, monkeypatch):
    """Even in otherwise-full dev mode, a deployment target can never seed."""
    monkeypatch.setenv("SEMPTIFY_ENV", "development")
    monkeypatch.setenv("DEPLOY_TARGET", "render_mvp")

    r = await seed_client.post("/debug/seed-test-user", follow_redirects=False)

    assert r.status_code == 404
    _assert_no_auth_cookie(r)
    assert not await _seed_row_exists()


async def test_seed_blocked_when_security_enforced(seed_client, monkeypatch, clean_dev_env):
    monkeypatch.setattr(debug_router, "get_settings", lambda: SimpleNamespace(security_mode="enforced"))

    r = await seed_client.post("/debug/seed-test-user", follow_redirects=False)

    assert r.status_code == 404
    _assert_no_auth_cookie(r)
    assert not await _seed_row_exists()


async def test_seed_get_blocked_in_production_mode_too(seed_client, monkeypatch):
    """The one-click GET path is gated identically — no method loophole."""
    monkeypatch.setenv("SEMPTIFY_ENV", "production")
    monkeypatch.delenv("DEPLOY_TARGET", raising=False)

    r = await seed_client.get("/debug/seed-test-user", follow_redirects=False)

    assert r.status_code == 404
    _assert_no_auth_cookie(r)
    assert not await _seed_row_exists()


# --- The declared exception: full local-dev mode issues exactly one session --


async def test_seed_issues_signed_cookie_in_explicit_dev_mode(seed_client, clean_dev_env):
    r = await seed_client.get("/debug/seed-test-user", follow_redirects=False)

    assert r.status_code == 302
    assert r.headers["location"] == JOURNAL_CREATE_PATH

    uid_cookie = r.cookies.get("semptify_uid")
    assert uid_cookie, "dev mode must issue the auth cookie"
    assert verify_user_id(uid_cookie) == DEV_SEED_USER_ID

    idle_cookie = r.cookies.get("semptify_idle")
    assert idle_cookie, "core issuance must attach the atomic idle marker"
    assert verify_idle_marker(idle_cookie, DEV_SEED_USER_ID, 3600) == "ok"

    assert await _seed_row_exists()


async def test_empty_explanation_table_seeds_in_one_batch(monkeypatch):
    """First-use hydration must not pay one model call per workbook row."""
    monkeypatch.setattr(explanation_entries, "_SEED_CHECKED", False)
    batch_calls = []

    async def fake_embed_texts(texts):
        batch_calls.append(list(texts))
        return [[0.1] * 384 for _ in texts]

    monkeypatch.setattr(explanation_entries, "embed_texts", fake_embed_texts)

    rows = await explanation_entries.get_explanation_entries(jurisdiction="MN", limit=1000)

    assert len(batch_calls) == 1
    assert len(rows) == len(batch_calls[0]) > 0
    assert all(row.embedding == [0.1] * 384 for row in rows)


async def test_seed_followthrough_skips_missing_explanation_table(monkeypatch, tmp_path, clean_dev_env):
    """Fresh scratch DBs can lack the migration-managed explanation table.

    The guide page's explanation row is optional enrichment: when that table is
    absent, following the seed redirect must still complete without a late-step
    500 while preserving the seeded cookie/session behavior asserted above.
    """
    db_file = tmp_path / "missing_explanations.db"
    sync_engine = create_sync_engine(f"sqlite:///{db_file.as_posix()}")

    @sa_event.listens_for(sync_engine, "connect")
    def _test_db_no_durability(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=MEMORY")
        cur.execute("PRAGMA synchronous=OFF")
        cur.close()

    tables = [table for table in Base.metadata.sorted_tables if table.name != "context_explanation_entries"]
    try:
        Base.metadata.create_all(sync_engine, tables=tables)
    finally:
        sync_engine.dispose()

    import sqlite3

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='context_explanation_entries'"
        ).fetchone() is None

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()
    await close_db()

    async def fake_embed(_text):
        return [0.1] * 384

    monkeypatch.setattr(retrieval, "embed_text", fake_embed)

    app = FastAPI()
    app.include_router(debug_router.router)

    @app.get(JOURNAL_CREATE_PATH)
    async def guide_late_step(request: Request, db=Depends(get_db)):
        data = await get_explanation_for_guide(
            request,
            SimpleNamespace(module="journal", group_name="journal_create"),
            Pillar.RECORD,
            "Write a dated journal note about a housing situation.",
            ["journal", "note", "log", "record"],
            db=db,
        )
        return {"explanation": data["explanation"]}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url=BASE_URL) as client:
        response = await client.post("/debug/seed-test-user", follow_redirects=True)

    assert [h.status_code for h in response.history] == [302]
    assert response.status_code == 200
    assert response.json() == {"explanation": None}


# --- SDK adapter: single issuing authority, no parallel cookie contract -----


def test_sdk_set_auth_cookie_delegates_to_core_issuance():
    from fastapi import Response

    from app.sdk.auth.cookie import set_auth_cookie as sdk_set_auth_cookie

    response = Response()
    signed = sdk_set_auth_cookie(response, "GUowner123", secure=False)

    assert verify_user_id(signed) == "GUowner123"

    cookies = [v.decode() for k, v in response.raw_headers if k.lower() == b"set-cookie"]
    auth = next((c for c in cookies if c.startswith("semptify_uid=")), None)
    idle = next((c for c in cookies if c.startswith("semptify_idle=")), None)

    assert auth is not None, "adapter must write the auth cookie"
    assert idle is not None, "delegation to core must attach the atomic idle marker"

    # Core contract: 1-year lifetime (not the old divergent SDK 30 days),
    # path=/, samesite=lax, and deliberately JS-readable (no httponly) because
    # client-side navigation reads semptify_uid.
    assert "Max-Age=31536000" in auth
    assert "Path=/" in auth
    assert "samesite=lax" in auth.lower()
    assert "httponly" not in auth.lower()

    # The value embedded in the cookie is the value the adapter returned —
    # one signature, one contract.
    assert signed in auth
