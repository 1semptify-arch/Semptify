"""Regression tests for capability-gate identity resolution."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from app.core import auto_refresh, capabilities as capabilities_module, security as security_module
from app.core.capabilities import _get_db, require_capability
from app.core.cookie_auth import sign_user_id
from app.core.security import ACTIVE_SESSIONS, get_current_user
from app.core.user_context import StoredSession
from app.core.utc import utc_now

CAPABILITY_MODULE = "app.modules.capability_identity_test.router"
OTHER_MODULE = "app.modules.other_feature.router"
USER_ID = "GUtenant01"
ADMIN_ID = "GAadmin001"


async def _fake_db():
    yield None


@pytest.fixture(autouse=True)
def isolate_session_store(monkeypatch):
    """Keep session resolution in memory and restore any pre-existing sessions."""
    monkeypatch.setattr(security_module, "_get_redis", lambda: None)
    original = dict(ACTIVE_SESSIONS)
    ACTIVE_SESSIONS.clear()
    yield
    ACTIVE_SESSIONS.clear()
    ACTIVE_SESSIONS.update(original)


@pytest.fixture
def make_capability_app(monkeypatch):
    """Build a minimal app with the real capability dependency and isolated capability data."""

    def make(capabilities_by_user: dict[str, set[str]], overlays_by_user: dict[str, set[str]] | None = None) -> FastAPI:
        async def fake_get_user_capabilities(user_id: str, session) -> set[str]:
            return set(capabilities_by_user.get(user_id, set()))

        async def fake_overlay_get(user_id: str) -> set[str] | None:
            overlay = set((overlays_by_user or {}).get(user_id, set()))
            return overlay or None

        monkeypatch.setattr(capabilities_module, "get_user_capabilities", fake_get_user_capabilities)
        monkeypatch.setattr(capabilities_module, "_overlay_get", fake_overlay_get)

        app = FastAPI()
        app.dependency_overrides[_get_db] = _fake_db

        @app.get("/protected", dependencies=[Depends(require_capability(CAPABILITY_MODULE))])
        async def protected():
            return {"ok": True}

        @app.get("/whoami")
        async def whoami(user=Depends(get_current_user)):
            return {
                "user_id": user.user_id if user else None,
                "access_token": user.access_token if user else None,
            }

        return app

    return make


def _put_session(session_id: str, user_id: str, role: str) -> None:
    ACTIVE_SESSIONS[session_id] = StoredSession(
        session_id=session_id,
        user_id=user_id,
        provider="google_drive",
        storage_user_id=user_id,
        access_token="stored-access-token",
        role=role,
        expires_at=utc_now() + timedelta(hours=1),
    )


async def _get_protected(app: FastAPI, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/protected", **kwargs)


async def _get_whoami(app: FastAPI, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/whoami", **kwargs)


@pytest.mark.asyncio
async def test_bearer_session_without_capability_is_forbidden(make_capability_app):
    app = make_capability_app({USER_ID: {OTHER_MODULE}})
    _put_session("sess-user", USER_ID, "tenant")

    response = await _get_protected(app, headers={"Authorization": "Bearer sess-user"})

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "capability_required"
    assert response.json()["detail"]["module"] == CAPABILITY_MODULE


@pytest.mark.asyncio
async def test_x_session_id_without_capability_is_forbidden(make_capability_app):
    app = make_capability_app({USER_ID: {OTHER_MODULE}})
    _put_session("sess-user", USER_ID, "tenant")

    response = await _get_protected(app, headers={"X-Session-Id": "sess-user"})

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "capability_required"


@pytest.mark.asyncio
async def test_bearer_session_with_capability_is_allowed(make_capability_app):
    app = make_capability_app({USER_ID: {OTHER_MODULE, CAPABILITY_MODULE}})
    _put_session("sess-user", USER_ID, "tenant")

    response = await _get_protected(app, headers={"Authorization": "Bearer sess-user"})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_bearer_session_overlay_grant_is_allowed(make_capability_app):
    app = make_capability_app(
        {USER_ID: {OTHER_MODULE}},
        overlays_by_user={USER_ID: {CAPABILITY_MODULE}},
    )
    _put_session("sess-user", USER_ID, "tenant")

    response = await _get_protected(app, headers={"Authorization": "Bearer sess-user"})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_bearer_admin_session_is_allowed(make_capability_app):
    app = make_capability_app({ADMIN_ID: {OTHER_MODULE}})
    _put_session("sess-admin", ADMIN_ID, "admin")

    response = await _get_protected(app, headers={"Authorization": "Bearer sess-admin"})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_signed_uid_cookie_without_capability_is_forbidden(make_capability_app):
    app = make_capability_app({USER_ID: {OTHER_MODULE}})

    response = await _get_protected(app, cookies={"semptify_uid": sign_user_id(USER_ID)})

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "capability_required"


@pytest.mark.asyncio
async def test_signed_uid_cookie_with_capability_is_allowed(make_capability_app):
    app = make_capability_app({USER_ID: {OTHER_MODULE, CAPABILITY_MODULE}})

    response = await _get_protected(app, cookies={"semptify_uid": sign_user_id(USER_ID)})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_anonymous_request_still_defers_to_downstream_auth(make_capability_app):
    app = make_capability_app({USER_ID: {OTHER_MODULE}})

    response = await _get_protected(app)

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_get_current_user_still_accepts_bearer_session(make_capability_app):
    app = make_capability_app({USER_ID: {OTHER_MODULE}})
    _put_session("sess-user", USER_ID, "tenant")

    response = await _get_whoami(app, headers={"Authorization": "Bearer sess-user"})

    assert response.status_code == 200
    assert response.json() == {"user_id": USER_ID, "access_token": "stored-access-token"}


@pytest.mark.asyncio
async def test_function_token_is_not_bearer_login_identity(make_capability_app):
    from app.core.database import get_db_session
    from app.core.security import _function_token_hash
    from app.models.models import FunctionAccessToken

    app = make_capability_app({USER_ID: {CAPABILITY_MODULE}})
    issued = await security_module.issue_function_access_token(USER_ID)

    try:
        validation = await security_module.verify_function_access_token(USER_ID, issued["token"])
        assert validation["valid"] is True

        response = await _get_whoami(app, headers={"Authorization": f"Bearer {issued['token']}"})

        assert response.status_code == 200
        assert response.json() == {"user_id": None, "access_token": None}
    finally:
        async with get_db_session() as session:
            row = await session.get(FunctionAccessToken, _function_token_hash(issued["token"]))
            if row is not None:
                await session.delete(row)
                await session.commit()


@pytest.mark.asyncio
async def test_get_current_user_still_enriches_signed_uid_cookie(make_capability_app, monkeypatch):
    async def fake_ensure_valid_token(user_id: str):
        assert user_id == USER_ID
        return True, SimpleNamespace(access_token="fresh-access-token"), "ok"

    monkeypatch.setattr(auto_refresh, "ensure_valid_token", fake_ensure_valid_token)
    app = make_capability_app({USER_ID: {OTHER_MODULE}})

    response = await _get_whoami(app, cookies={"semptify_uid": sign_user_id(USER_ID)})

    assert response.status_code == 200
    assert response.json() == {"user_id": USER_ID, "access_token": "fresh-access-token"}
