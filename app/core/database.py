"""
Semptify Database Module
Async SQLAlchemy with SQLite (dev) / PostgreSQL (prod) support.
Includes connection pooling configuration for production.
"""

import logging
import os
from collections.abc import AsyncGenerator

logger = logging.getLogger(__name__)

try:
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from sqlalchemy.orm import DeclarativeBase
    from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool, StaticPool

    SQLALCHEMY_AVAILABLE = True
except ImportError:
    AsyncSession = object
    async_sessionmaker = None
    create_async_engine = None
    DeclarativeBase = object
    NullPool = None
    AsyncAdaptedQueuePool = None
    StaticPool = None
    SQLALCHEMY_AVAILABLE = False

from app.core.config import _requires_ssl, get_settings

# SQLite permits one writer per database file. Atomic upserts remove row-key
# races, but they do not make SQLite multi-writer; concurrent writers serialize
# at the file lock. sqlite3/aiosqlite's `timeout` connect argument installs a
# bounded busy timeout on every new connection. If the bound expires the write
# must fail honestly: retrying inside a request-owned AsyncSession can require
# a rollback that discards unrelated caller transaction state. PostgreSQL uses
# row locking and does not consume these SQLite connect arguments.
SQLITE_BUSY_TIMEOUT_SECONDS = 30.0


class Base(DeclarativeBase):
    """Base class for all ORM models."""

    pass


def _resolve_db_ssl(settings) -> object:
    """Resolve the asyncpg ``ssl`` connect arg.

    Priority:
    1. ``sslmode=require|verify-full`` in the raw DATABASE_URL → verified TLS
       (Neon / production).
    2. ``DB_SSL_MODE``: ``disable`` → off; ``require``/``verify-*`` → verified TLS.
    3. Otherwise (``prefer``, the default): localhost → off; any other host →
       encrypt but accept self-signed certs (LAN Postgres). Previously this was
       a localhost-only heuristic that forced verified TLS on LAN servers and
       crashed on their self-signed certs.
    """
    import ssl as _ssl

    mode = (settings.db_ssl_mode or "prefer").lower()
    if _requires_ssl() or mode in ("require", "verify-ca", "verify-full"):
        return True
    if mode == "disable":
        return False
    is_localhost = "localhost" in settings.database_url or "127.0.0.1" in settings.database_url
    if is_localhost:
        return False
    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    return ctx


# Engine and session factory (lazy initialization)
_engine = None
_async_session_factory = None


def get_engine():
    """
    Get or create the async engine with proper connection pooling.

    Pool settings:
    - PostgreSQL: NullPool on Render (so an idle instance holds zero
      connections and the Neon compute can scale to zero), QueuePool
      elsewhere — see DB_POOL_MODE in app.core.config
    - SQLite: NullPool (SQLite doesn't support concurrent connections well)
    """
    if not SQLALCHEMY_AVAILABLE:
        raise RuntimeError("SQLAlchemy is not installed in this environment")
    global _engine
    if _engine is None:
        settings = get_settings()
        is_sqlite = "sqlite" in settings.database_url

        # Connection pool configuration
        pool_config = {}
        if is_sqlite:
            # SQLite: disable pooling for file DBs (they cannot share connections
            # across threads/processes) and use a single StaticPool for in-memory
            # DBs so the same :memory: instance is reused across checkouts.
            if ":memory:" in settings.database_url:
                pool_config = {
                    "poolclass": StaticPool,
                    "connect_args": {
                        "check_same_thread": False,
                        "timeout": SQLITE_BUSY_TIMEOUT_SECONDS,
                    },
                }
            else:
                pool_config = {
                    "poolclass": NullPool,
                    "connect_args": {
                        "check_same_thread": False,
                        "timeout": SQLITE_BUSY_TIMEOUT_SECONDS,
                    },
                }
        else:
            # PostgreSQL: use async-compatible connection pooling
            # SSL is resolved by _resolve_db_ssl (URL sslmode > DB_SSL_MODE > host heuristic)
            connect_args = {
                "ssl": _resolve_db_ssl(settings),
                # asyncpg timeouts: without these a suspended/unreachable
                # Postgres can hang pre-ping and queries indefinitely.
                "timeout": 10,  # connect timeout (Neon resumes from suspend
                # well inside this window)
                "command_timeout": 30,  # per-statement timeout
                "server_settings": {"application_name": "semptify_fastapi"},
            }
            from app.core.runtime_profile import get_active_profile

            if get_active_profile().db_null_pool:
                # No held connections: open a fresh connection per request and
                # close it afterward. Held pool connections count as activity
                # and keep Neon's scale-to-zero from suspending the compute
                # (~20 CU-hrs/mo on the free tier). Recycle/pre-ping are moot —
                # nothing survives between requests to go stale. Trade-off:
                # each DB-touching request pays connect latency, plus a
                # one-shot resume (~0.5-1.5s) when Neon wakes from suspend.
                pool_config = {
                    "poolclass": NullPool,
                    "connect_args": connect_args,
                }
            else:
                pool_config = {
                    "poolclass": AsyncAdaptedQueuePool,
                    "pool_size": 5,  # Base connections
                    "max_overflow": 10,  # Extra connections under load
                    "pool_timeout": 30,  # Seconds to wait for connection
                    # Neon drops idle connections at ~300s; recycle below that so the
                    # pool proactively replaces connections before the server kills
                    # them (Render cold-start bursts post-deploy left startup-warmed
                    # connections dead by the first request).
                    "pool_recycle": 280,
                    "pool_pre_ping": True,  # Verify connections before use
                    "connect_args": connect_args,
                }

            pool_mode = (settings.db_pool_mode or "auto").lower()
            if pool_mode == "auto":
                pool_mode = "nullpool" if os.getenv("RENDER") else "queue"

            if pool_mode == "nullpool":
                # NullPool: connections are opened per checkout and closed on
                # return, so an idle instance holds zero open connections and
                # Neon's autosuspend (5 min default) can scale the compute to
                # zero. Previously the pool held 5 idle connections 24/7 —
                # a single request kept them warm — costing ~20 CU-hrs/mo.
                pool_config = {
                    "poolclass": NullPool,
                    "connect_args": connect_args,
                }
            else:
                pool_config = {
                    "poolclass": AsyncAdaptedQueuePool,
                    "pool_size": settings.db_pool_size,  # Base connections
                    "max_overflow": settings.db_max_overflow,  # Extra connections under load
                    "pool_timeout": 30,  # Seconds to wait for connection
                    # Neon drops idle connections at ~300s; recycle below that so the
                    # pool proactively replaces connections before the server kills
                    # them (Render cold-start bursts post-deploy left startup-warmed
                    # connections dead by the first request).
                    "pool_recycle": 280,
                    "pool_pre_ping": True,  # Verify connections before use
                    "connect_args": connect_args,
                }

        _engine = create_async_engine(
            settings.database_url,
            echo=settings.debug,
            **pool_config,
        )
    return _engine


def get_session_factory():
    """Get or create the session factory."""
    if not SQLALCHEMY_AVAILABLE:
        raise RuntimeError("SQLAlchemy is not installed in this environment")
    global _async_session_factory
    if _async_session_factory is None:
        _async_session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )
    return _async_session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency for database sessions.

    Usage:
        @router.get("/items")
        async def get_items(db: AsyncSession = Depends(get_db)):
            result = await db.execute(select(Item))
            return result.scalars().all()
    """
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db():
    """
    Initialize the database - create all tables.
    Call this on startup.
    """

    # Tables that require explicit opt-in or a separate Alembic migration.
    # They are excluded from auto create_all to avoid permission errors on
    # restricted DB users (e.g. Neon free tier).
    _OPTIONAL_TABLES = {
        "pattern_records",
        "fems_cases",
        "fems_documents",
        "fems_chunks",
        "fems_phone_numbers",
        "fems_document_phones",
        "fems_quarantine",
    }

    engine = get_engine()
    async with engine.begin() as conn:
        # Only create tables that are not in the optional/migration-only set
        target_tables = [t for t in Base.metadata.sorted_tables if t.name not in _OPTIONAL_TABLES]
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=target_tables))


async def close_db():
    """
    Close database connections.
    Call this on shutdown.
    """
    global _engine, _async_session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _async_session_factory = None


from contextlib import asynccontextmanager

# Register FEMS models with SQLAlchemy Base
try:
    import app.modules.fems.models  # noqa: F401
except ImportError:
    pass

# Register Info Donation models with SQLAlchemy Base
try:
    import app.modules.info_donation.models  # noqa: F401
except ImportError:
    pass

# Register Settlement Awareness models with SQLAlchemy Base
try:
    import app.modules.settlement_awareness.models  # noqa: F401
except ImportError:
    pass


@asynccontextmanager
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Async context manager for database sessions.
    Use this in services/background tasks (not FastAPI routes).

    Usage:
        async with get_db_session() as db:
            user = await db.get(User, user_id)
    """
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
