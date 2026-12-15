"""Canonical shared async Redis client for optional cache/overlay state.

Redis is an optional production backend in Semptify. When REDIS_URL is blank,
capability and module-resolution caching intentionally fall back to their
uncached database/computed paths, while admin overlays fail closed because they
must not appear to persist when they cannot. When REDIS_URL is configured, the
capability, module-resolution, and filedored callers share the client created
here instead of constructing parallel connections.

The sync session store in app.core.security and the higher-level JSON cache in
app.core.cache are separate legacy surfaces; new low-level async Redis callers
should use this module rather than adding another connection factory.
"""

import asyncio
import inspect
import logging
import os
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_REDIS_CONNECT_TIMEOUT_SECONDS = 2.0
_REDIS_SOCKET_TIMEOUT_SECONDS = 5.0
_REDIS_HEALTH_CHECK_INTERVAL_SECONDS = 30

_client: Any | None = None
_client_url: str | None = None
_client_lock = asyncio.Lock()


def configured_redis_url() -> str:
    """Return the configured Redis URL, or an empty string when disabled."""
    return os.getenv("REDIS_URL", "").strip()


def redis_target_for_log(url: str) -> str:
    """Return a credential-free Redis target description safe for logs."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or "unknown-host"
        port = f":{parsed.port}" if parsed.port else ""
        database = parsed.path.strip("/") or "0"
        scheme = parsed.scheme or "redis"
        return f"{scheme}://{host}{port}/{database}"
    except Exception:
        return "redis://<invalid-url>"


async def _close_client(client: Any) -> None:
    """Close a redis-py client across versions with sync/async close methods."""
    close = getattr(client, "aclose", None) or getattr(client, "close", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        logger.warning("Redis client close failed: %s", type(exc).__name__)


async def _close_shared_client() -> None:
    """Clear the shared client before closing it; safe when none exists."""
    global _client, _client_url

    client = _client
    _client = None
    _client_url = None
    if client is not None:
        await _close_client(client)


async def get_redis() -> Any | None:
    """Return the shared async Redis client, or None when Redis is disabled.

    The client is created lazily. redis-py's asyncio client does not perform I/O
    during construction, so this function does not prove that the server is
    reachable; callers retain their existing fail-closed/fallback behavior for
    operation errors.
    """
    global _client, _client_url

    url = configured_redis_url()
    async with _client_lock:
        if not url:
            await _close_shared_client()
            return None

        if _client is not None and _client_url == url:
            return _client

        if _client is not None:
            await _close_shared_client()

        try:
            import redis.asyncio as aioredis
        except ImportError:
            logger.warning("Redis is configured but the redis package is not installed")
            return None

        _client = aioredis.from_url(
            url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=_REDIS_CONNECT_TIMEOUT_SECONDS,
            socket_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
            health_check_interval=_REDIS_HEALTH_CHECK_INTERVAL_SECONDS,
        )
        _client_url = url
        logger.info("Async Redis client configured: %s", redis_target_for_log(url))
        return _client


async def close_redis() -> None:
    """Close and clear the shared client.

    Safe to call when no client exists. Tests use this to avoid leaking
    connections across event loops; embedding applications may call it during
    graceful shutdown.
    """
    async with _client_lock:
        await _close_shared_client()
