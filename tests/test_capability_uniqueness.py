"""Regression tests for the user capability one-row invariant."""

import asyncio
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core import capabilities as capabilities_module
from app.core.capabilities import grant_capability, seed_capability_defaults
from app.core.database import get_session_factory
from app.core.product_manifest import CAPABILITY_DEFAULTS
from app.core.utc import utc_now
from app.models.models import User, UserCapability

UNIQUE_TEST_DEFAULTS = [
    "app.modules.capability_unique_alpha.router",
    "app.modules.capability_unique_beta.router",
    "app.modules.capability_unique_gamma.router",
]
TEST_MODULE = UNIQUE_TEST_DEFAULTS[0]


@pytest.fixture(autouse=True)
def isolate_capability_cache(monkeypatch):
    invalidated_user_ids = []

    async def record_cache_invalidate(user_id):
        invalidated_user_ids.append(user_id)

    monkeypatch.setattr(capabilities_module, "_cache_invalidate", record_cache_invalidate)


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


async def _capability_rows(user_id: str) -> list[dict]:
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(UserCapability).where(UserCapability.user_id == user_id).order_by(UserCapability.module_name)
        )
        return [
            {
                "module_name": row.module_name,
                "is_active": row.is_active,
                "source": row.source,
                "granted_by": row.granted_by,
            }
            for row in result.scalars().all()
        ]


async def test_concurrent_first_login_seeding_keeps_one_row_per_module(monkeypatch):
    monkeypatch.setitem(CAPABILITY_DEFAULTS, "tenant", list(UNIQUE_TEST_DEFAULTS))
    user_id = "GUunique01"
    await _add_user(user_id)
    factory = get_session_factory()

    async def seed_once() -> int:
        async with factory() as session:
            return await seed_capability_defaults(user_id, "tenant", session)

    inserted_counts = await asyncio.gather(*(seed_once() for _ in range(4)))

    assert sum(inserted_counts) == len(UNIQUE_TEST_DEFAULTS)
    rows = await _capability_rows(user_id)
    assert len(rows) == len(UNIQUE_TEST_DEFAULTS)
    assert {row["module_name"] for row in rows} == set(UNIQUE_TEST_DEFAULTS)
    assert all(row["is_active"] is True for row in rows)
    assert all(row["source"] == "role_default" for row in rows)

    async with factory() as session:
        assert await seed_capability_defaults(user_id, "tenant", session) == 0
    assert len(await _capability_rows(user_id)) == len(UNIQUE_TEST_DEFAULTS)


async def test_concurrent_grants_keep_one_capability_row():
    user_id = "GUunique02"
    await _add_user(user_id)
    factory = get_session_factory()

    async def grant_once(granted_by: str) -> None:
        async with factory() as session:
            await grant_capability(user_id, TEST_MODULE, session, granted_by=granted_by)

    await asyncio.gather(grant_once("GAadmin001"), grant_once("GAadmin002"))

    rows = await _capability_rows(user_id)
    assert len(rows) == 1
    assert rows[0]["module_name"] == TEST_MODULE
    assert rows[0]["is_active"] is True
    assert rows[0]["source"] == "admin_grant"
    assert rows[0]["granted_by"] in {"GAadmin001", "GAadmin002"}


async def test_duplicate_capability_insert_is_rejected(db_session):
    user_id = "GUunique03"
    db_session.add(
        User(
            id=user_id,
            primary_provider="google_drive",
            storage_user_id=user_id,
            default_role="tenant",
        )
    )
    db_session.add(
        UserCapability(
            user_id=user_id,
            module_name=TEST_MODULE,
            is_active=True,
            source="role_default",
            granted_at=utc_now(),
            updated_at=utc_now(),
        )
    )
    await db_session.commit()

    db_session.add(
        UserCapability(
            user_id=user_id,
            module_name=TEST_MODULE,
            is_active=True,
            source="role_default",
            granted_at=utc_now(),
            updated_at=utc_now(),
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


def _load_unique_migration():
    migration_path = Path(__file__).parents[1] / "alembic" / "versions" / "20261212_unique_user_capability_rows.py"
    spec = importlib.util.spec_from_file_location("unique_user_capability_rows_migration", migration_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _legacy_schema() -> tuple[sa.MetaData, sa.Table, sa.Table]:
    metadata = sa.MetaData()
    users = sa.Table(
        "users",
        metadata,
        sa.Column("id", sa.String(128), primary_key=True),
    )
    capabilities = sa.Table(
        "user_capabilities",
        metadata,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(256), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("module_name", sa.String(256), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("granted_by", sa.String(256), nullable=True),
        sa.Index("ix_user_capabilities_user_id", "user_id"),
        sa.Index("ix_user_capabilities_module_name", "module_name"),
        sa.Index("ix_user_capabilities_is_active", "is_active"),
        sa.Index("ix_user_capabilities_source", "source"),
        sa.Index("ix_user_capabilities_expires_at", "expires_at"),
    )
    return metadata, users, capabilities


def test_migration_dedupes_legacy_rows_and_enforces_uniqueness(tmp_path):
    metadata, users, capabilities = _legacy_schema()
    db_path = tmp_path / "legacy_capabilities.db"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    metadata.create_all(engine)

    base = datetime(2026, 1, 1, tzinfo=UTC)
    with engine.begin() as conn:
        for user_id in ("legacy-active", "legacy-revoked", "legacy-resurrected", "legacy-raced", "legacy-single"):
            conn.execute(users.insert().values(id=user_id))
        conn.execute(
            capabilities.insert(),
            [
                # Mixed duplicates: an explicit non-default grant newer than
                # the revocation survives as evidence-backed reactivation.
                {
                    "id": 1,
                    "user_id": "legacy-active",
                    "module_name": TEST_MODULE,
                    "is_active": True,
                    "source": "role_default",
                    "granted_at": base,
                    "updated_at": base,
                    "granted_by": None,
                },
                {
                    "id": 2,
                    "user_id": "legacy-active",
                    "module_name": TEST_MODULE,
                    "is_active": False,
                    "source": "role_default",
                    "granted_at": base,
                    "updated_at": base + timedelta(hours=3),
                    "granted_by": None,
                },
                {
                    "id": 3,
                    "user_id": "legacy-active",
                    "module_name": TEST_MODULE,
                    "is_active": True,
                    "source": "admin_grant",
                    "granted_at": base + timedelta(hours=1),
                    "updated_at": base + timedelta(hours=4),
                    "granted_by": "GAadmin001",
                },
                # All-inactive duplicates: the revocation tombstone survives.
                {
                    "id": 4,
                    "user_id": "legacy-revoked",
                    "module_name": TEST_MODULE,
                    "is_active": False,
                    "source": "role_default",
                    "granted_at": base,
                    "updated_at": base,
                    "granted_by": None,
                },
                {
                    "id": 5,
                    "user_id": "legacy-revoked",
                    "module_name": TEST_MODULE,
                    "is_active": False,
                    "source": "role_default",
                    "granted_at": base,
                    "updated_at": base + timedelta(hours=1),
                    "granted_by": None,
                },
                # A newer role_default active row racing an older revocation is
                # the old first-login resurrection shape: fail closed.
                {
                    "id": 6,
                    "user_id": "legacy-resurrected",
                    "module_name": TEST_MODULE,
                    "is_active": False,
                    "source": "role_default",
                    "granted_at": base,
                    "updated_at": base + timedelta(hours=1),
                    "granted_by": None,
                },
                {
                    "id": 7,
                    "user_id": "legacy-resurrected",
                    "module_name": TEST_MODULE,
                    "is_active": True,
                    "source": "role_default",
                    "granted_at": base + timedelta(hours=2),
                    "updated_at": base + timedelta(hours=2),
                    "granted_by": None,
                },
                # All-active duplicates: the exact concurrent first-login race
                # shape; the newest active role-default row survives.
                {
                    "id": 9,
                    "user_id": "legacy-raced",
                    "module_name": TEST_MODULE,
                    "is_active": True,
                    "source": "role_default",
                    "granted_at": base,
                    "updated_at": base + timedelta(hours=1),
                    "granted_by": None,
                },
                {
                    "id": 10,
                    "user_id": "legacy-raced",
                    "module_name": TEST_MODULE,
                    "is_active": True,
                    "source": "role_default",
                    "granted_at": base + timedelta(hours=1),
                    "updated_at": base + timedelta(hours=2),
                    "granted_by": None,
                },
                {
                    "id": 8,
                    "user_id": "legacy-single",
                    "module_name": TEST_MODULE,
                    "is_active": True,
                    "source": "role_default",
                    "granted_at": base,
                    "updated_at": base,
                    "granted_by": None,
                },
            ],
        )

    migration = _load_unique_migration()
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            migration.upgrade()

    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT id, user_id, module_name, is_active, source, granted_by "
                "FROM user_capabilities ORDER BY user_id, module_name"
            )
        ).mappings().all()
        assert len(rows) == 5
        by_user = {row["user_id"]: row for row in rows}
        assert by_user["legacy-active"]["id"] == 3
        assert by_user["legacy-active"]["is_active"] == 1
        assert by_user["legacy-active"]["source"] == "admin_grant"
        assert by_user["legacy-active"]["granted_by"] == "GAadmin001"
        assert by_user["legacy-revoked"]["id"] == 5
        assert by_user["legacy-revoked"]["is_active"] == 0
        assert by_user["legacy-resurrected"]["id"] == 6
        assert by_user["legacy-resurrected"]["is_active"] == 0
        assert by_user["legacy-raced"]["id"] == 10
        assert by_user["legacy-raced"]["is_active"] == 1
        assert by_user["legacy-single"]["id"] == 8

        ddl = conn.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'user_capabilities'")
        ).scalar_one()
        assert "uq_user_capabilities_user_module" in ddl

    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO user_capabilities "
                    "(user_id, module_name, is_active, source, granted_at, updated_at) "
                    "VALUES ('legacy-single', :module_name, 1, 'role_default', :now, :now)"
                ),
                {"module_name": TEST_MODULE, "now": base.isoformat()},
            )

    engine.dispose()
