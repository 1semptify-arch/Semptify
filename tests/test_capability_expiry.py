"""Regression tests for time-limited capability grant expiry."""

import sys
from datetime import UTC, datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from app.core import capabilities as capabilities_module
from app.core.capabilities import get_user_capabilities, require_capability
from app.core.cookie_auth import sign_user_id
from app.core.database import get_session_factory
from app.models.models import User, UserCapability

TEST_MODULE = "app.modules.capability_expiry_test.router"
PERMANENT_MODULE = "app.modules.capability_expiry_permanent.router"
FUTURE_MODULE = "app.modules.capability_expiry_future.router"
FUTURE_NAIVE_MODULE = "app.modules.capability_expiry_future_naive.router"
EXPIRED_MODULE = "app.modules.capability_expiry_expired.router"
EXPIRED_NAIVE_MODULE = "app.modules.capability_expiry_expired_naive.router"
BOUNDARY_MODULE = "app.modules.capability_expiry_boundary.router"

FIXED_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.expirations = {}

    async def smembers(self, key):
        return set(self.data.get(key, set()))

    async def sadd(self, key, *values):
        members = self.data.setdefault(key, set())
        before = len(members)
        members.update(values)
        return len(members) - before

    async def expire(self, key, ttl):
        self.expirations[key] = ttl
        return key in self.data

    async def delete(self, key):
        self.expirations.pop(key, None)
        return self.data.pop(key, None) is not None


@pytest.fixture
def isolate_capability_cache(monkeypatch):
    redis = FakeRedis()

    async def fake_get_redis():
        return redis

    fake_module = ModuleType("app.core.redis_client")
    fake_module.get_redis = fake_get_redis
    monkeypatch.setitem(sys.modules, "app.core.redis_client", fake_module)
    return SimpleNamespace(redis=redis)


async def _add_user(user_id: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            User(
                id=user_id,
                primary_provider="google_drive",
                storage_user_id=user_id,
                default_role="tenant",
            )
        )
        await session.commit()


async def _add_capability(
    user_id: str,
    module_name: str,
    expires_at,
    *,
    is_active: bool = True,
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            UserCapability(
                user_id=user_id,
                module_name=module_name,
                is_active=is_active,
                source="admin_grant",
                granted_at=FIXED_NOW - timedelta(days=1),
                updated_at=FIXED_NOW - timedelta(days=1),
                expires_at=expires_at,
            )
        )
        await session.commit()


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


async def test_expired_and_boundary_rows_are_excluded_timezone_safely(isolate_capability_cache, monkeypatch):
    user_id = "GTexpiry01"
    await _add_user(user_id)
    non_utc = timezone(timedelta(hours=-5))

    await _add_capability(user_id, PERMANENT_MODULE, None)
    await _add_capability(user_id, FUTURE_MODULE, (FIXED_NOW + timedelta(hours=1)).astimezone(non_utc))
    await _add_capability(user_id, FUTURE_NAIVE_MODULE, (FIXED_NOW + timedelta(hours=2)).replace(tzinfo=None))
    await _add_capability(user_id, EXPIRED_MODULE, (FIXED_NOW - timedelta(seconds=1)).astimezone(non_utc))
    await _add_capability(user_id, EXPIRED_NAIVE_MODULE, (FIXED_NOW - timedelta(hours=1)).replace(tzinfo=None))
    await _add_capability(user_id, BOUNDARY_MODULE, FIXED_NOW)

    monkeypatch.setattr(capabilities_module, "utc_now", lambda: FIXED_NOW)
    assert await _active_modules(user_id) == {PERMANENT_MODULE, FUTURE_MODULE, FUTURE_NAIVE_MODULE}


async def test_expiring_capability_is_not_cached_past_expiry_and_gate_denies_after_expiry(
    isolate_capability_cache, monkeypatch
):
    user_id = "GTexpiry02"
    current_time = {"value": FIXED_NOW}
    monkeypatch.setattr(capabilities_module, "utc_now", lambda: current_time["value"])

    await _add_user(user_id)
    await _add_capability(user_id, PERMANENT_MODULE, None)
    await _add_capability(user_id, TEST_MODULE, FIXED_NOW + timedelta(minutes=2))

    assert await _active_modules(user_id) == {PERMANENT_MODULE, TEST_MODULE}
    assert isolate_capability_cache.redis.data == {}
    assert (await _protected_response(user_id)).status_code == 200

    current_time["value"] = FIXED_NOW + timedelta(minutes=2, microseconds=1)

    assert await _active_modules(user_id) == {PERMANENT_MODULE}
    response = await _protected_response(user_id)

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "capability_required"
    assert response.json()["detail"]["module"] == TEST_MODULE


async def test_legacy_unversioned_capability_cache_is_ignored(isolate_capability_cache, monkeypatch):
    user_id = "GTexpiry03"
    monkeypatch.setattr(capabilities_module, "utc_now", lambda: FIXED_NOW)

    await _add_user(user_id)
    await _add_capability(user_id, PERMANENT_MODULE, None)
    await _add_capability(user_id, TEST_MODULE, FIXED_NOW - timedelta(seconds=1))
    isolate_capability_cache.redis.data[f"capabilities:{user_id}"] = {PERMANENT_MODULE, TEST_MODULE}

    assert await _active_modules(user_id) == {PERMANENT_MODULE}
