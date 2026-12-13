"""Regression tests for the canonical async Redis client integration."""

import fnmatch
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as redis_asyncio

from app.core import module_resolver, redis_client
from app.core.capabilities import attach_overlay, detach_overlay, get_overlay_modules, get_user_capabilities
from app.core.redis_client import close_redis, get_redis, redis_target_for_log
from app.services.filedored_service import ensure_filedored_folders


class FakeAsyncRedis:
    """Small async Redis test double covering the operations callers use."""

    def __init__(self):
        self.sets = {}
        self.values = {}
        self.expirations = {}

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def sadd(self, key, *values):
        members = self.sets.setdefault(key, set())
        before = len(members)
        members.update(values)
        return len(members) - before

    async def expire(self, key, ttl):
        self.expirations[key] = ttl
        return key in self.sets or key in self.values

    async def delete(self, key):
        existed = key in self.sets or key in self.values
        self.sets.pop(key, None)
        self.values.pop(key, None)
        self.expirations.pop(key, None)
        return 1 if existed else 0

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = value
        if ex is not None:
            self.expirations[key] = ex
        return True

    async def scan_iter(self, match=None):
        for key in list(self.sets) + list(self.values):
            if match is None or fnmatch.fnmatch(key, match):
                yield key


@pytest.fixture(autouse=True)
async def reset_shared_redis_client():
    await close_redis()
    yield
    await close_redis()


def _patch_redis(monkeypatch, fake):
    async def fake_get_redis():
        return fake

    monkeypatch.setattr(redis_client, "get_redis", fake_get_redis)


class TestRedisClient:
    async def test_returns_none_when_redis_url_is_not_configured(self, monkeypatch):
        monkeypatch.delenv("REDIS_URL", raising=False)

        assert await get_redis() is None

    async def test_configured_client_is_shared_decoded_and_closed(self, monkeypatch):
        client_closed = []

        class FakeClient:
            async def aclose(self):
                client_closed.append(True)

        fake_client = FakeClient()
        created = []

        def fake_from_url(url, **kwargs):
            created.append((url, kwargs))
            return fake_client

        monkeypatch.setenv("REDIS_URL", "redis://user:secret@redis.example:6380/2")
        monkeypatch.setattr(redis_asyncio, "from_url", fake_from_url)

        first = await get_redis()
        second = await get_redis()

        assert first is fake_client
        assert second is fake_client
        assert len(created) == 1
        url, kwargs = created[0]
        assert url == "redis://user:secret@redis.example:6380/2"
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["decode_responses"] is True
        assert kwargs["socket_connect_timeout"] == 2.0
        assert kwargs["socket_timeout"] == 5.0
        assert kwargs["health_check_interval"] == 30

        await close_redis()
        assert client_closed == [True]

    async def test_unsetting_redis_url_closes_existing_client(self, monkeypatch):
        client_closed = []

        class FakeClient:
            async def aclose(self):
                client_closed.append(True)

        monkeypatch.setattr(redis_asyncio, "from_url", lambda *args, **kwargs: FakeClient())
        monkeypatch.setenv("REDIS_URL", "redis://redis.example:6379/0")
        assert await get_redis() is not None

        monkeypatch.delenv("REDIS_URL")
        assert await get_redis() is None
        assert client_closed == [True]

    def test_log_target_never_includes_credentials(self):
        assert redis_target_for_log("redis://user:secret@redis.example:6380/2") == "redis://redis.example:6380/2"
        assert redis_target_for_log("rediss://:secret@tls.example:6380") == "rediss://tls.example:6380/0"

    def test_settings_binds_documented_redis_url(self, monkeypatch):
        monkeypatch.setenv("TESTING", "true")
        monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
        monkeypatch.setenv("REDIS_URL", "redis://redis.example:6379/0")

        from app.core.config import Settings

        assert Settings().redis_url == "redis://redis.example:6379/0"

    async def test_cache_manager_uses_memory_fallback_with_real_settings(self, monkeypatch):
        monkeypatch.delenv("REDIS_URL", raising=False)

        from app.core.cache import CacheManager
        from app.core.config import get_settings

        get_settings.cache_clear()
        try:
            manager = CacheManager()
            assert await manager.set("redis-integration-probe", {"ok": True}) is True
            assert await manager.get("redis-integration-probe") == {"ok": True}
            assert (await manager.get_stats())["backend"] == "memory"
        finally:
            get_settings.cache_clear()


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.execute_count = 0

    async def execute(self, _query):
        self.execute_count += 1
        return _FakeResult(self.rows)


class TestCapabilityRedisIntegration:
    async def test_capability_set_is_cached_and_reused(self, monkeypatch):
        fake = FakeAsyncRedis()
        _patch_redis(monkeypatch, fake)
        modules = [
            ("app.modules.alpha.router", None),
            ("app.modules.beta.router", None),
        ]
        session = _FakeSession(modules)

        first = await get_user_capabilities("GUcache01", session)
        second = await get_user_capabilities("GUcache01", session)

        assert first == {"app.modules.alpha.router", "app.modules.beta.router"}
        assert second == first
        assert session.execute_count == 1
        assert len(fake.sets) == 1
        cached_key, cached_modules = next(iter(fake.sets.items()))
        assert cached_modules == first
        assert cached_key.startswith("capabilities:")
        assert fake.expirations[cached_key] == 3600

    async def test_grant_and_revoke_invalidate_cached_capabilities(self, monkeypatch):
        fake = FakeAsyncRedis()
        _patch_redis(monkeypatch, fake)

        from app.core.capabilities import grant_capability, revoke_capability
        from app.core.database import get_session_factory
        from app.models.models import User

        user_id = "GUcache02"
        module_name = "app.modules.cache_invalidation_test.router"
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

            await grant_capability(user_id, module_name, session, granted_by="GUadmin01")
            assert await get_user_capabilities(user_id, session) == {module_name}
            assert len(fake.sets) == 1

            await revoke_capability(user_id, module_name, session, revoked_by="GUadmin01")
            assert fake.sets == {}
            assert await get_user_capabilities(user_id, session) == set()

    async def test_overlay_fails_closed_when_redis_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(redis_client, "get_redis", AsyncMock(return_value=None))

        with pytest.raises(RuntimeError, match="Redis unavailable"):
            await attach_overlay("GUtarget01", ["app.modules.alpha.router"], "GUadmin01")

    async def test_overlay_detach_fails_loudly_when_redis_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(redis_client, "get_redis", AsyncMock(return_value=None))

        with pytest.raises(RuntimeError, match="overlay detach cannot be confirmed"):
            await detach_overlay("GUtarget02", "GUadmin01")

    async def test_overlay_attach_read_and_detach_use_redis(self, monkeypatch):
        fake = FakeAsyncRedis()
        _patch_redis(monkeypatch, fake)
        modules = ["app.modules.zeta.router", "app.modules.alpha.router"]

        await attach_overlay("GUtarget02", modules, "GUadmin01")

        assert await get_overlay_modules("GUtarget02") == sorted(modules)
        overlay_key = next(iter(fake.sets))
        assert overlay_key == "overlay:GUtarget02"
        assert fake.sets[overlay_key] == set(modules)
        assert fake.expirations[overlay_key] == 3600

        await detach_overlay("GUtarget02", "GUadmin01")
        assert await get_overlay_modules("GUtarget02") == []


class TestModuleResolverRedisIntegration:
    async def test_resolution_cache_is_context_scoped_and_invalidation_uses_redis(self, monkeypatch):
        fake = FakeAsyncRedis()
        _patch_redis(monkeypatch, fake)
        calls = 0
        base_modules = {"app.modules.alpha.router"}
        expanded_modules = {"app.modules.alpha.router", "app.modules.beta.router"}

        async def fake_resolve(role, jurisdiction, gates, device=None):
            nonlocal calls
            calls += 1
            if "vault_initialized" in set(gates):
                return set(expanded_modules)
            return set(base_modules)

        monkeypatch.setattr(module_resolver, "resolve_modules", fake_resolve)

        first = await module_resolver.resolve_modules_for_user(
            "GUresolve01",
            "tenant",
            "MN",
            {"storage_connected"},
        )
        second = await module_resolver.resolve_modules_for_user(
            "GUresolve01",
            "tenant",
            "MN",
            {"storage_connected"},
        )
        expanded = await module_resolver.resolve_modules_for_user(
            "GUresolve01",
            "tenant",
            "MN",
            {"storage_connected", "vault_initialized"},
        )

        assert first == base_modules
        assert second == base_modules
        assert expanded == expanded_modules
        assert calls == 2
        cache_keys = set(fake.values)
        assert len(cache_keys) == 2
        assert all(key.startswith("module_resolver:GUresolve01:") for key in cache_keys)
        assert sorted(fake.values.values()) == [
            "app.modules.alpha.router",
            "app.modules.alpha.router,app.modules.beta.router",
        ]
        assert all(fake.expirations[key] == 300 for key in cache_keys)

        await module_resolver.invalidate_user_cache("GUresolve01")
        assert fake.values == {}

        await module_resolver.resolve_modules_for_user("GUresolve01", "tenant", "MN", {"storage_connected"})
        assert len(fake.values) == 1
        await module_resolver.invalidate_all_caches()
        assert fake.values == {}

    async def test_cache_write_failure_returns_resolution_without_recomputing(self, monkeypatch):
        fake = FakeAsyncRedis()
        _patch_redis(monkeypatch, fake)
        calls = 0
        expected = {"app.modules.alpha.router"}

        async def failing_set(*args, **kwargs):
            raise RuntimeError("synthetic redis write failure")

        async def fake_resolve(role, jurisdiction, gates, device=None):
            nonlocal calls
            calls += 1
            return set(expected)

        monkeypatch.setattr(fake, "set", failing_set)
        monkeypatch.setattr(module_resolver, "resolve_modules", fake_resolve)

        result = await module_resolver.resolve_modules_for_user(
            "GUresolve02",
            "tenant",
            "MN",
            {"storage_connected"},
        )

        assert result == expected
        assert calls == 1
        assert fake.values == {}


class TestFiledoredRedisIntegration:
    async def test_folder_ready_flag_avoids_repeated_provider_work(self, monkeypatch):
        fake = FakeAsyncRedis()
        _patch_redis(monkeypatch, fake)

        folder_result = SimpleNamespace(
            all_ok=True,
            folders=[SimpleNamespace(path="Semptify5.0/filedored", status="ok")],
            failed=[],
        )
        vault_client = SimpleNamespace(user_id="GUfiledored01", create_calls=0)

        async def create_folders():
            vault_client.create_calls += 1
            return folder_result

        vault_client.create_folders = create_folders

        first = await ensure_filedored_folders(vault_client)
        second = await ensure_filedored_folders(vault_client)

        assert first["status"] == "complete"
        assert second == {"status": "already_ready", "folders_created": [], "folders_failed": []}
        assert vault_client.create_calls == 1
        flag_key = "semptify:filedored_ready:GUfiledored01"
        assert fake.values[flag_key] == "1"
        assert fake.expirations[flag_key] == 60 * 60 * 24 * 30
