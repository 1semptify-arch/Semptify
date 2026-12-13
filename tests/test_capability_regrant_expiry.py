"""Regression tests for capability regrant expiry semantics."""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core import capabilities as capabilities_module
from app.core.capabilities import can_load_module, grant_capability
from app.core.database import get_session_factory
from app.models.models import User, UserCapability

TEST_MODULE = "app.modules.capability_regrant_test.router"
PERMANENT_MODULE = "app.modules.capability_regrant_permanent.router"
FIXED_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def capability_cache(monkeypatch):
    """Isolate capability caching while mirroring the real no-empty-set write behavior."""
    data = {}
    writes = []
    invalidations = []

    async def fake_cache_get(user_id):
        return data.get(user_id)

    async def fake_cache_set(user_id, modules):
        writes.append((user_id, set(modules)))
        if modules:
            data[user_id] = set(modules)

    async def fake_cache_invalidate(user_id):
        invalidations.append(user_id)
        data.pop(user_id, None)

    monkeypatch.setattr(capabilities_module, "_cache_get", fake_cache_get)
    monkeypatch.setattr(capabilities_module, "_cache_set", fake_cache_set)
    monkeypatch.setattr(capabilities_module, "_cache_invalidate", fake_cache_invalidate)
    return SimpleNamespace(data=data, writes=writes, invalidations=invalidations)


@pytest.fixture
def fixed_clock(monkeypatch):
    current = {"value": FIXED_NOW}
    monkeypatch.setattr(capabilities_module, "utc_now", lambda: current["value"])
    return current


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


async def _add_capability(user_id: str, module_name: str, expires_at, *, is_active: bool = True) -> None:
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


async def _grant(user_id: str, module_name: str = TEST_MODULE, *, expires_at=None) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await grant_capability(user_id, module_name, session, granted_by="GAadmin001", expires_at=expires_at)


async def _can_load(user_id: str, module_name: str = TEST_MODULE) -> bool:
    factory = get_session_factory()
    async with factory() as session:
        return await can_load_module(user_id, module_name, session)


async def _capability_row(user_id: str, module_name: str = TEST_MODULE) -> dict:
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(UserCapability).where(
                UserCapability.user_id == user_id,
                UserCapability.module_name == module_name,
            )
        )
        row = result.scalar_one()
        return {
            "is_active": row.is_active,
            "expires_at": row.expires_at,
            "source": row.source,
            "granted_by": row.granted_by,
        }


async def test_permanent_regrant_after_expiry_clears_time_limit_and_restores_access(
    capability_cache, fixed_clock
):
    user_id = "GUregrant1"
    await _add_user(user_id)
    await _add_capability(user_id, TEST_MODULE, FIXED_NOW - timedelta(seconds=1))

    assert await _can_load(user_id) is False

    await _grant(user_id)

    row = await _capability_row(user_id)
    assert row["is_active"] is True
    assert row["expires_at"] is None
    assert await _can_load(user_id) is True
    assert capability_cache.invalidations.count(user_id) >= 1


async def test_permanent_regrant_before_expiry_clears_time_limit_and_survives_old_expiry(
    capability_cache, fixed_clock
):
    user_id = "GUregrant2"
    await _add_user(user_id)
    await _add_capability(user_id, TEST_MODULE, FIXED_NOW + timedelta(minutes=2))

    assert await _can_load(user_id) is True
    await _grant(user_id)

    row = await _capability_row(user_id)
    assert row["expires_at"] is None

    fixed_clock["value"] = FIXED_NOW + timedelta(minutes=3)
    assert await _can_load(user_id) is True


async def test_time_limited_regrant_replaces_expiry_and_still_expires_timezone_safely(
    capability_cache, fixed_clock
):
    user_id = "GUregrant3"
    await _add_user(user_id)
    await _add_capability(user_id, TEST_MODULE, FIXED_NOW + timedelta(minutes=2))

    non_utc = timezone(timedelta(hours=-5))
    replacement_input = (FIXED_NOW + timedelta(hours=1)).astimezone(non_utc)
    await _grant(user_id, expires_at=replacement_input)

    row = await _capability_row(user_id)
    assert row["expires_at"] == FIXED_NOW + timedelta(hours=1)
    assert row["expires_at"].tzinfo is not None
    assert await _can_load(user_id) is True

    fixed_clock["value"] = FIXED_NOW + timedelta(minutes=3)
    assert await _can_load(user_id) is True

    fixed_clock["value"] = FIXED_NOW + timedelta(hours=1, microseconds=1)
    assert await _can_load(user_id) is False


async def test_time_limited_initial_grant_persists_expiry_and_boundary_is_expired(
    capability_cache, fixed_clock
):
    user_id = "GUregrant4"
    await _add_user(user_id)

    naive_utc_expiry = (FIXED_NOW + timedelta(minutes=5)).replace(tzinfo=None)
    await _grant(user_id, expires_at=naive_utc_expiry)

    row = await _capability_row(user_id)
    assert row["expires_at"] == FIXED_NOW + timedelta(minutes=5)
    assert row["expires_at"].tzinfo is not None
    assert await _can_load(user_id) is True

    fixed_clock["value"] = FIXED_NOW + timedelta(minutes=5)
    assert await _can_load(user_id) is False


async def test_time_limited_grants_are_not_cached_past_expiry(capability_cache, fixed_clock):
    user_id = "GUregrant5"
    await _add_user(user_id)
    await _add_capability(user_id, PERMANENT_MODULE, None)
    await _grant(user_id, expires_at=FIXED_NOW + timedelta(minutes=2))

    assert await _can_load(user_id) is True
    assert await _can_load(user_id, PERMANENT_MODULE) is True
    assert capability_cache.data == {}

    fixed_clock["value"] = FIXED_NOW + timedelta(minutes=2, microseconds=1)

    assert await _can_load(user_id) is False
    assert await _can_load(user_id, PERMANENT_MODULE) is True
    assert capability_cache.data.get(user_id) == {PERMANENT_MODULE}


def test_capability_cache_key_is_versioned_for_expiry_semantics():
    assert capabilities_module._cache_key("GUcache001") == "capabilities:v2:GUcache001"
