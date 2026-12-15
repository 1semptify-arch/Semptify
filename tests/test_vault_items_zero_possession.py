"""Regression proof for the vault-item FTS zero-possession teardown."""

import importlib
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


@pytest.fixture
async def setup_test_database():
    """Shadow the canonical autouse DB fixture; these probes own their schema."""
    yield


def test_orm_metadata_has_no_server_side_vault_item_tables():
    """The SQLAlchemy schema cannot recreate the retired possession tables."""
    from app.core.database import Base
    from app.models import models

    assert "vault_items" not in Base.metadata.tables
    assert "vault_audit_logs" not in Base.metadata.tables
    assert not hasattr(models, "VaultItem")
    assert not hasattr(models, "VaultAuditLog")


def test_retired_vault_item_services_are_not_importable_or_registered():
    """The dead service modules and their FunctionGroupContracts stay gone."""
    retired_modules = {
        "app.core.postgres_fts",
        "app.services.vault_ingestion",
        "app.services.vault_search",
    }
    for module_name in retired_modules:
        assert importlib.util.find_spec(module_name) is None

    from app.core import contract_loader
    from app.core.module_contracts import contract_registry

    importlib.import_module("app.modules.vault.register")
    vault_groups = [contract for contract in contract_registry.list_contracts() if contract.module == "vault"]

    assert retired_modules.isdisjoint(contract_loader._MODULES_WITH_CONTRACTS)
    assert vault_groups
    assert not any(contract.group_name in {"vault_ingestion", "vault_search"} for contract in vault_groups)


def test_timeline_accepts_legacy_vault_item_filter_as_empty_noop():
    """Existing timeline clients can send the old type without reactivating SQL storage."""
    timeline_router = importlib.import_module("app.modules.timeline.router")

    request = timeline_router.TimelineViewRequest(item_types=["vault_item"])

    assert request.item_types == [timeline_router.ItemType.VAULT_ITEM]
    assert not hasattr(timeline_router, "_load_db_vault_items")
    assert "incident_id" not in timeline_router.TimelineViewRequest.model_fields


@pytest.mark.anyio
async def test_incident_api_has_no_vault_item_count_or_items_endpoint(monkeypatch):
    """Incident overlays survive without the retired per-item SQL linkage."""
    from types import SimpleNamespace

    from app.core.utc import utc_now
    from app.services import incident_store

    vault_router = importlib.import_module("app.modules.vault.router")
    now = utc_now()
    incident = SimpleNamespace(
        incident_id=1,
        user_id="GUowner123",
        title="Case grouping",
        description=None,
        start_date=None,
        end_date=None,
        status="active",
        incident_type=None,
        severity=None,
        incident_metadata={},
        created_at=now,
        updated_at=now,
    )

    async def fake_list(user, status=None, incident_type=None):
        return [incident]

    async def fake_get(user, incident_id):
        return incident if incident_id == 1 else None

    monkeypatch.setattr(incident_store, "list_incidents", fake_list)
    monkeypatch.setattr(incident_store, "get_incident", fake_get)
    user = SimpleNamespace(user_id="GUowner123")

    listed = await vault_router.list_incidents(user=user)
    single = await vault_router.get_incident(incident_id=1, user=user)

    assert "item_count" not in vault_router.IncidentResponse.model_fields
    assert listed[0].title == "Case grouping"
    assert single.incident_id == 1
    assert not any(
        getattr(route, "path", "") == "/incidents/{incident_id}/items" for route in vault_router.router.routes
    )


def _load_migration(filename: str, module_name: str):
    migration_path = Path(__file__).parents[1] / "alembic" / "versions" / filename
    spec = importlib.util.spec_from_file_location(module_name, migration_path)
    migration = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(migration)
    return migration


def test_zero_possession_merge_topology_feeds_vault_item_drop():
    """The three independent 2026-12-12 branches converge before this teardown."""
    merge = _load_migration("20261212_merge_zero_possession_heads.py", "merge_zero_possession_heads")
    drop = _load_migration("20261212_drop_vault_items_fts.py", "drop_vault_items_fts")

    assert set(merge.down_revision) == {
        "20261211_function_access_tokens",
        "20261212_drop_vault_manifest",
        "20261212_scrub_deep_ocr_payload",
    }
    assert drop.down_revision == merge.revision


def test_drop_vault_items_fts_migration_drops_view_tables_and_empty_shell_downgrade():
    """Exercise the destructive migration against a scratch SQLite schema."""
    migration = _load_migration("20261212_drop_vault_items_fts.py", "drop_vault_items_fts_runtime")

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(sa.text("CREATE TABLE users (id VARCHAR(256) PRIMARY KEY)"))
        conn.execute(
            sa.text(
                "CREATE TABLE incidents ("
                "incident_id INTEGER PRIMARY KEY, user_id VARCHAR(256) NOT NULL)"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE vault_items ("
                "item_id INTEGER PRIMARY KEY, user_id VARCHAR(256) NOT NULL, "
                "related_incident_id INTEGER, title VARCHAR(255), summary TEXT)"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE vault_audit_logs ("
                "log_id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL, action VARCHAR(50))"
            )
        )
        conn.execute(sa.text("CREATE VIEW unified_timeline AS SELECT item_id, title FROM vault_items"))
        conn.commit()

        context = MigrationContext.configure(conn)
        with Operations.context(context):
            migration.upgrade()
        conn.commit()

        remaining = {
            row.name
            for row in conn.execute(
                sa.text("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
            )
        }
        assert "vault_items" not in remaining
        assert "vault_audit_logs" not in remaining
        assert "unified_timeline" not in remaining
        assert {"users", "incidents"}.issubset(remaining)

        with Operations.context(context):
            migration.downgrade()
        conn.commit()

        recreated = {
            row.name
            for row in conn.execute(sa.text("SELECT name FROM sqlite_master WHERE type = 'table'"))
        }
        assert {"vault_items", "vault_audit_logs"}.issubset(recreated)
        assert conn.execute(sa.text("SELECT COUNT(*) FROM vault_items")).scalar() == 0
        assert conn.execute(sa.text("SELECT COUNT(*) FROM vault_audit_logs")).scalar() == 0
