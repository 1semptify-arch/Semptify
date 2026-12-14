"""Regression checks for the Alembic revision graph.

Deployment runs ``alembic upgrade head`` and verifies the database stamp against
Alembic's single current head. These tests keep parallel migration branches from
silently reintroducing an ambiguous production upgrade path, and pin the
intentional create-or-omit decisions for legacy timeline/search schema.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

_REQUIRED_ZERO_POSSESSION_LINEAGE = {
    "20261211_function_access_tokens",
    "20261212_drop_vault_manifest",
    "20261212_scrub_deep_ocr_payload",
    "20261212_merge_migration_heads",
}
_USER_PROFILE_DRIFT_REVISION = "20261213_drop_users_display_avatar_drift"
_USER_PROFILE_DRIFT_PARENT = "20261212_merge_migration_heads"
_USER_PROFILE_DRIFT_COLUMNS = ("display_name", "avatar_url")

_PACKAGE_USER_ID_WIDTH_REVISION = "20261213_widen_package_user_ids"
_PACKAGE_USER_ID_WIDTH_PARENT = "20261212_merge_migration_heads"
_PACKAGE_USER_ID_TABLES = (
    "mndes_exhibit_packages",
    "mndes_exhibit_items",
    "packages",
    "package_attestations",
    "package_attachments",
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_MIGRATIONS_DIR = _REPO_ROOT / "alembic" / "versions"
_RETIRED_LEGACY_REVISIONS = (
    "20250422_unified_timeline",
    "20250424_add_search_indexes",
)
_EXPECTED_TEARDOWN_DROP_ORDER = (
    "document_shares",
    "vault_hash_index",
    "vault_user_index",
    "vault_index",
    "documents",
)


def _script_directory() -> ScriptDirectory:
    config = Config(str(_REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
    return ScriptDirectory.from_config(config)


def _lineage(script: ScriptDirectory, head: str) -> set[str]:
    seen: set[str] = set()
    pending = [head]
    while pending:
        revision_id = pending.pop()
        if revision_id in seen:
            continue
        seen.add(revision_id)
        down_revision = script.get_revision(revision_id).down_revision
        if down_revision is None:
            continue
        if isinstance(down_revision, str):
            pending.append(down_revision)
        else:
            pending.extend(down_revision)
    return seen


def _migration_path(revision: str) -> Path:
    """Find a migration by its declared revision id, not by filename convention."""
    matches: list[Path] = []
    for path in sorted(_MIGRATIONS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        declared_revision = None
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "revision" for target in node.targets
            ):
                declared_revision = ast.literal_eval(node.value)
                break
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "revision"
                and node.value is not None
            ):
                declared_revision = ast.literal_eval(node.value)
                break
        if declared_revision == revision:
            matches.append(path)

    assert len(matches) == 1, f"Expected one migration file for {revision}; got {matches}"
    return matches[0]


def _function_without_docstring(tree: ast.Module, function_name: str) -> list[ast.stmt]:
    function = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function_name
    )
    body = list(function.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return body


def test_alembic_has_single_current_head() -> None:
    heads = _script_directory().get_heads()

    assert len(heads) == 1, f"Ambiguous Alembic upgrade path; heads: {sorted(heads)}"


def test_zero_possession_migrations_are_in_production_lineage() -> None:
    script = _script_directory()
    heads = script.get_heads()
    assert len(heads) == 1, f"Ambiguous Alembic upgrade path; heads: {sorted(heads)}"

    lineage = _lineage(script, heads[0])

    assert _REQUIRED_ZERO_POSSESSION_LINEAGE.issubset(lineage)


def test_user_profile_drift_cleanup_is_forward_only_and_guarded() -> None:
    """Already-passed historical drift needs a new guarded forward revision."""
    script = _script_directory()
    revision = script.get_revision(_USER_PROFILE_DRIFT_REVISION)

    assert revision.down_revision == _USER_PROFILE_DRIFT_PARENT

    path = _migration_path(_USER_PROFILE_DRIFT_REVISION)
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    assert 'inspector.has_table("users")' in source
    assert 'inspector.get_columns("users")' in source
    assert "_COUNT_SQL" in source
    assert "Refusing to drop legacy users profile columns" in source
    assert 'op.drop_column("users", column)' in source
    assert "batch_op.drop_column(column)" in source

    downgrade_body = _function_without_docstring(tree, "downgrade")
    assert len(downgrade_body) == 1
    assert isinstance(downgrade_body[0], ast.Return)
    assert downgrade_body[0].value is None or (
        isinstance(downgrade_body[0].value, ast.Constant) and downgrade_body[0].value.value is None
    )

def test_package_user_id_width_repair_is_forward_only_and_guarded() -> None:
    """Branch-order width drift is repaired by a new forward migration."""
    script = _script_directory()
    revision = script.get_revision(_PACKAGE_USER_ID_WIDTH_REVISION)

    assert revision.down_revision == _PACKAGE_USER_ID_WIDTH_PARENT

    path = _migration_path(_PACKAGE_USER_ID_WIDTH_REVISION)
    source = path.read_text(encoding="utf-8")

    assert "inspect(bind)" in source
    assert "sa.String(256)" in source
    assert "op.alter_column(" in source
    assert "batch_op.alter_column(" in source
    for table in _PACKAGE_USER_ID_TABLES:
        assert f'"{table}"' in source


def test_baseline_snapshot_contains_pre_alembic_schema_boundary() -> None:
    source = _migration_path("4662caf39763").read_text(encoding="utf-8")

    for table in (
        "users",
        "sessions",
        "storage_configs",
        "calendar_events",
        "certified_mail",
        "complaints",
        "contacts",
        "documents",
        "document_pipeline_index",
        "fraud_analysis_results",
        "linked_providers",
        "press_release_records",
        "rent_payments",
        "research_profiles",
        "timeline_events",
        "witness_statements",
        "contact_interactions",
    ):
        assert f"CREATE TABLE {table} (" in source

    # document_annotations is deliberately absent: a later shipped migration owns it.
    assert "CREATE TABLE document_annotations" not in source
    assert "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(255)" in source
    assert "headline VARCHAR(500) NOT NULL" in source
    assert "UNIQUE (doc_id)" not in source
    assert "CREATE UNIQUE INDEX ix_document_pipeline_index_doc_id" in source


@pytest.mark.parametrize("revision", _RETIRED_LEGACY_REVISIONS)
def test_retired_legacy_surface_upgrade_is_an_explicit_noop(revision: str) -> None:
    path = _migration_path(revision)
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    upgrade_body = _function_without_docstring(tree, "upgrade")

    assert "intentionally omitted" in source
    assert len(upgrade_body) == 1
    assert isinstance(upgrade_body[0], ast.Return)
    assert upgrade_body[0].value is None or (
        isinstance(upgrade_body[0].value, ast.Constant) and upgrade_body[0].value.value is None
    )


def test_zero_possession_teardown_drops_dependent_view_before_tables() -> None:
    path = _migration_path("20261212_drop_vault_manifest")
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    drop_order_assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_DROP_ORDER" for target in node.targets)
    )
    drop_order = ast.literal_eval(drop_order_assignment.value)

    assert drop_order == _EXPECTED_TEARDOWN_DROP_ORDER

    upgrade_body = _function_without_docstring(tree, "upgrade")
    view_drop_line = None
    table_loop_line = None
    for statement in upgrade_body:
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Attribute)
            and statement.value.func.attr == "execute"
            and statement.value.args
            and isinstance(statement.value.args[0], ast.Constant)
            and statement.value.args[0].value == "DROP VIEW IF EXISTS unified_timeline"
        ):
            view_drop_line = statement.lineno
        if (
            isinstance(statement, ast.For)
            and isinstance(statement.target, ast.Name)
            and statement.target.id == "table"
            and isinstance(statement.iter, ast.Name)
            and statement.iter.id == "_DROP_ORDER"
        ):
            table_loop_line = statement.lineno

    assert view_drop_line is not None, "teardown must explicitly drop the dependent retired view"
    assert table_loop_line is not None, "teardown must iterate _DROP_ORDER"
    assert view_drop_line < table_loop_line


def test_manual_timeline_helper_cannot_recreate_retired_view() -> None:
    source = (_REPO_ROOT / "scripts" / "apply_timeline_migration.py").read_text(encoding="utf-8")

    assert "CREATE VIEW unified_timeline" not in source
    assert "intentionally performs no schema" in source


def test_zero_possession_tables_are_not_create_all_owned() -> None:
    """create_all must not recreate the server-side manifest after Alembic drops it."""
    import app.models.models  # noqa: F401 — populate Base.metadata for this assertion
    from app.core.database import Base

    assert "vault_items" in Base.metadata.tables, "ORM metadata did not load; absence assertions would be vacuous"
    for table in _EXPECTED_TEARDOWN_DROP_ORDER:
        assert table not in Base.metadata.tables


def test_embedding_tables_are_create_all_owned_with_current_columns() -> None:
    """Embedding tables skipped by Alembic must carry embedding in their model shape."""
    import app.modules.context_engine.explanation_entries  # noqa: F401
    import app.modules.context_engine.models  # noqa: F401
    from app.core.database import Base

    for table_name in ("context_explanation_entries", "context_facts"):
        assert table_name in Base.metadata.tables
        assert "embedding" in Base.metadata.tables[table_name].columns


def test_fresh_postgresql_chain_reaches_head_when_scratch_database_provided() -> None:
    """Opt-in live validation against an empty throwaway PostgreSQL database.

    Set ``SEMPTIFY_ALEMBIC_TEST_DATABASE_URL`` to an empty database whose name
    starts with ``semptify_migration_test_``. The strict name prefix and empty-
    schema precheck prevent this test from running a destructive migration chain
    against a real database.
    """
    database_url = os.environ.get("SEMPTIFY_ALEMBIC_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("set SEMPTIFY_ALEMBIC_TEST_DATABASE_URL to an empty throwaway PostgreSQL database")

    url = make_url(database_url)
    if not url.database or not url.database.startswith("semptify_migration_test_"):
        pytest.fail("refusing migration test outside a semptify_migration_test_* database")

    sync_url = url.set(drivername="postgresql+psycopg2")
    engine = create_engine(sync_url)
    try:
        with engine.connect() as conn:
            existing_tables = conn.execute(
                text(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                    ORDER BY table_name
                    """
                )
            ).scalars().all()
        if existing_tables:
            pytest.fail(f"scratch migration database must start empty; found {existing_tables}")

        env = os.environ.copy()
        env["DATABASE_URL"] = database_url
        env["SECRET_KEY"] = "alembic-migration-test-only-not-a-secret"
        env["PYTHONIOENCODING"] = "utf-8"

        def upgrade_head() -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=_REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )

        def assert_upgrade_ok(completed: subprocess.CompletedProcess, label: str) -> None:
            assert completed.returncode == 0, (
                f"{label} failed\n"
                f"stdout:\n{completed.stdout[-5000:]}\n"
                f"stderr:\n{completed.stderr[-5000:]}"
            )

        assert_upgrade_ok(upgrade_head(), "fresh alembic upgrade head")

        script = _script_directory()
        heads = script.get_heads()
        assert len(heads) == 1

        inspector = inspect(engine)
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            version_width = conn.execute(
                text(
                    """
                    SELECT character_maximum_length
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'alembic_version'
                      AND column_name = 'version_num'
                    """
                )
            ).scalar_one()

        assert version == heads[0]
        assert version_width >= 255
        assert "unified_timeline" not in inspector.get_view_names()

        for table in ("documents", "vault_index", "vault_user_index", "vault_hash_index", "document_shares"):
            assert not inspector.has_table(table), f"{table} must be dropped at the zero-possession head"
        for table in ("vault_items", "incidents", "vault_audit_logs", "document_pipeline_index"):
            assert inspector.has_table(table), f"{table} must survive the zero-possession head"

        vault_columns = {column["name"]: column for column in inspector.get_columns("vault_items")}
        incident_columns = {column["name"]: column for column in inspector.get_columns("incidents")}
        audit_columns = {column["name"]: column for column in inspector.get_columns("vault_audit_logs")}
        assert "item_metadata" in vault_columns
        assert "metadata" not in vault_columns
        assert "search_vector" not in vault_columns
        assert vault_columns["user_id"]["type"].length == 256
        assert "incident_metadata" in incident_columns
        assert incident_columns["user_id"]["type"].length == 256
        assert audit_columns["user_id"]["type"].length == 256

        user_columns = {column["name"] for column in inspector.get_columns("users")}
        for column in _USER_PROFILE_DRIFT_COLUMNS:
            assert column not in user_columns, f"users.{column} must be absent at the canonical head"

        # A second upgrade on the clean chain is a no-op: the drift cleanup must
        # not try to drop columns that are already absent.
        assert_upgrade_ok(upgrade_head(), "second clean-chain alembic upgrade head")

        # Production-style rehearsal: a database can be downstream of the
        # historical drop while still carrying the columns. Simulate that drift
        # in the empty scratch database, rewind only the scratch Alembic stamp to
        # this cleanup migration's parent, and prove the forward path fails loud
        # on unexpected data before succeeding once the columns are empty.
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN display_name VARCHAR(100)"))
            conn.execute(text("ALTER TABLE users ADD COLUMN avatar_url VARCHAR(500)"))
            conn.execute(
                text(
                    """
                    INSERT INTO users (
                        id, primary_provider, storage_user_id, default_role,
                        intensity_level, created_at, updated_at, display_name
                    )
                    VALUES (
                        :id, 'google_drive', 'drift-probe-subject', 'tenant',
                        'low', NOW(), NOW(), 'drift-probe'
                    )
                    """
                ),
                {"id": "drift-probe-user"},
            )
            conn.execute(
                text("UPDATE alembic_version SET version_num = :parent"),
                {"parent": _USER_PROFILE_DRIFT_PARENT},
            )

        blocked = upgrade_head()
        blocked_output = blocked.stdout + blocked.stderr
        assert blocked.returncode != 0, "drift cleanup must refuse to drop non-empty profile columns"
        assert "operator review required" in blocked_output

        with engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET display_name = NULL WHERE id = :id"),
                {"id": "drift-probe-user"},
            )

        assert_upgrade_ok(upgrade_head(), "drifted-database alembic upgrade head")

        inspector = inspect(engine)
        user_columns = {column["name"] for column in inspector.get_columns("users")}
        for column in _USER_PROFILE_DRIFT_COLUMNS:
            assert column not in user_columns, f"users.{column} drift must be dropped by the forward cleanup"
        with engine.connect() as conn:
            version_after_drift_cleanup = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert version_after_drift_cleanup == heads[0]

        for table in _PACKAGE_USER_ID_TABLES:
            assert inspector.has_table(table), f"{table} must survive at the canonical head"
            package_columns = {column["name"]: column for column in inspector.get_columns(table)}
            assert package_columns["user_id"]["type"].length == 256, (
                f"{table}.user_id must use the widened VARCHAR(256) contract"
            )
    finally:
        engine.dispose()
