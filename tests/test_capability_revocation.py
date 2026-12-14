"""Regression tests for durable capability revocation and re-login seeding."""

import importlib
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core import capabilities as capabilities_module
from app.core.capabilities import (
    get_user_capabilities,
    grant_capability,
    require_capability,
    revoke_capability,
    seed_capability_defaults,
)
from app.core.cookie_auth import sign_user_id
from app.core.database import get_session_factory
from app.core.product_manifest import CAPABILITY_DEFAULTS
from app.core.utc import utc_now
from app.models.models import OAuthState, User, UserCapability

TEST_MODULE = "app.modules.vault.router"
TENANT_DEFAULTS = CAPABILITY_DEFAULTS["tenant"]


@pytest.fixture(autouse=True)
def isolate_capability_redis(monkeypatch):
    async def empty_cache_get(user_id):
        return None

    async def empty_cache_set(user_id, modules):
        return None

    async def empty_cache_invalidate(user_id):
        return None

    async def empty_overlay_get(user_id):
        return None

    monkeypatch.setattr(capabilities_module, "_cache_get", empty_cache_get)
    monkeypatch.setattr(capabilities_module, "_cache_set", empty_cache_set)
    monkeypatch.setattr(capabilities_module, "_cache_invalidate", empty_cache_invalidate)
    monkeypatch.setattr(capabilities_module, "_overlay_get", empty_overlay_get)


async def _add_user(user_id: str, role: str = "tenant") -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            User(
                id=user_id,
                primary_provider="google_drive",
                storage_user_id=user_id,
                default_role=role,
            )
        )
        await session.commit()


async def _seed(user_id: str, role: str = "tenant") -> int:
    factory = get_session_factory()
    async with factory() as session:
        return await seed_capability_defaults(user_id, role, session)


async def _revoke(user_id: str, module_name: str = TEST_MODULE) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await revoke_capability(user_id, module_name, session, revoked_by="GAadmin001")


async def _grant(user_id: str, module_name: str = TEST_MODULE) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await grant_capability(user_id, module_name, session, granted_by="GAadmin001")


async def _rows(user_id: str, module_name: str | None = None) -> list[dict]:
    factory = get_session_factory()
    async with factory() as session:
        stmt = select(UserCapability).where(UserCapability.user_id == user_id)
        if module_name is not None:
            stmt = stmt.where(UserCapability.module_name == module_name)
        result = await session.execute(stmt.order_by(UserCapability.id))
        return [
            {
                "module_name": row.module_name,
                "is_active": row.is_active,
                "source": row.source,
            }
            for row in result.scalars().all()
        ]


async def _active_modules(user_id: str) -> set[str]:
    factory = get_session_factory()
    async with factory() as session:
        return await get_user_capabilities(user_id, session)


def _capability_app() -> FastAPI:
    app = FastAPI()

    @app.get("/protected", dependencies=[Depends(require_capability(TEST_MODULE))])
    async def protected():
        return {"ok": True}

    return app


async def _protected_response(user_id: str):
    async with AsyncClient(transport=ASGITransport(app=_capability_app()), base_url="http://test") as client:
        return await client.get("/protected", cookies={"semptify_uid": sign_user_id(user_id)})


async def test_first_time_default_seed_allows_gated_module():
    user_id = "GTfirst001"
    await _add_user(user_id)

    inserted = await _seed(user_id)

    assert inserted == len(TENANT_DEFAULTS)
    rows = await _rows(user_id)
    assert len(rows) == len(TENANT_DEFAULTS)
    assert {"module_name": TEST_MODULE, "is_active": True, "source": "role_default"} in rows

    response = await _protected_response(user_id)

    assert response.status_code == 200
    assert response.json() == {"ok": True}


async def test_revoked_default_is_not_resurrected_by_relogin_seed():
    user_id = "GTrevoke01"
    await _add_user(user_id)
    await _seed(user_id)

    await _revoke(user_id)
    inserted_on_relogin = await _seed(user_id)

    assert inserted_on_relogin == 0
    target_rows = await _rows(user_id, TEST_MODULE)
    assert len(target_rows) == 1
    assert target_rows[0]["is_active"] is False
    assert TEST_MODULE not in await _active_modules(user_id)

    response = await _protected_response(user_id)

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "capability_required"
    assert response.json()["detail"]["module"] == TEST_MODULE


async def test_empty_active_capability_set_fails_closed():
    revoked_user = "GTalloff01"
    unseeded_user = "GTnorows01"
    await _add_user(revoked_user)
    await _add_user(unseeded_user)
    await _seed(revoked_user)

    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(select(UserCapability).where(UserCapability.user_id == revoked_user))
        for row in result.scalars().all():
            row.is_active = False
            row.updated_at = utc_now()
        await session.commit()

    assert await _active_modules(revoked_user) == set()
    assert await _active_modules(unseeded_user) == set()

    revoked_response = await _protected_response(revoked_user)
    unseeded_response = await _protected_response(unseeded_user)

    assert revoked_response.status_code == 403
    assert revoked_response.json()["detail"]["error"] == "capability_required"
    assert unseeded_response.status_code == 403
    assert unseeded_response.json()["detail"]["error"] == "capability_required"


async def test_explicit_grant_restores_access_and_duplicate_rows_revoke_fully():
    user_id = "GTgrant001"
    await _add_user(user_id)
    await _seed(user_id)

    await _revoke(user_id)
    await _grant(user_id)

    target_rows = await _rows(user_id, TEST_MODULE)
    assert len(target_rows) == 1
    assert target_rows[0]["is_active"] is True
    assert target_rows[0]["source"] == "admin_grant"
    assert (await _protected_response(user_id)).status_code == 200

    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(UserCapability).where(
                UserCapability.user_id == user_id,
                UserCapability.module_name == TEST_MODULE,
            )
        )
        original = result.scalars().one()
        original.is_active = False
        session.add(
            UserCapability(
                user_id=user_id,
                module_name=TEST_MODULE,
                is_active=True,
                source="role_default",
                granted_at=utc_now(),
                updated_at=utc_now(),
            )
        )
        await session.commit()

    await _revoke(user_id)
    inserted_on_relogin = await _seed(user_id)

    duplicate_rows = await _rows(user_id, TEST_MODULE)
    assert len(duplicate_rows) == 2
    assert all(row["is_active"] is False for row in duplicate_rows)
    assert inserted_on_relogin == 0
    assert (await _protected_response(user_id)).status_code == 403


async def test_oauth_callback_relogin_keeps_revoked_module_denied(client, db_session, monkeypatch):
    storage_router = importlib.import_module("app.modules.storage.router")
    user_id = "GToauth001"
    provider_subject = "provider-subject-revoke"
    db_session.add(
        User(
            id=user_id,
            primary_provider="google_drive",
            storage_user_id=provider_subject,
            default_role="tenant",
        )
    )
    await db_session.commit()

    exchange = AsyncMock(
        return_value={
            "access_token": "oauth-access-token",
            "refresh_token": "oauth-refresh-token",
            "expires_in": 3600,
        }
    )
    identity = AsyncMock(return_value={"provider_subject": provider_subject})
    monkeypatch.setattr(storage_router, "_exchange_code", exchange)
    monkeypatch.setattr(storage_router, "_fetch_oauth_identity", identity)

    import app.services.storage as storage_services

    monkeypatch.setattr(storage_services, "get_provider", lambda *args, **kwargs: None)

    async def run_callback(state: str):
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
        return await client.get(f"/storage/callback/google_drive?code=oauth-code&state={state}")

    first_response = await run_callback("capability-relogin-state-1")
    assert first_response.status_code == 200
    assert "Redirecting" in first_response.text
    assert any(row["is_active"] for row in await _rows(user_id, TEST_MODULE))

    await _revoke(user_id)
    second_response = await run_callback("capability-relogin-state-2")

    assert second_response.status_code == 200
    assert "Redirecting" in second_response.text
    target_rows = await _rows(user_id, TEST_MODULE)
    assert len(target_rows) == 1
    assert target_rows[0]["is_active"] is False
    assert (await _protected_response(user_id)).status_code == 403
