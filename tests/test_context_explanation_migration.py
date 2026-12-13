"""Regression proof for the context_explanation_entries Alembic boundary.

The table originally appeared only through ``Base.metadata.create_all`` while
``20260820_add_embedding_columns`` altered it. Deployment runs Alembic before
``create_all``, so these tests pin the migration-owned creation revision and
exercise the real stamped SQLite upgrade path.
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CREATE_REVISION = "20260819_explanation_entries"
_EMBEDDING_REVISION = "20260820_add_embedding_columns"
_PRIOR_REVISION = "7f002a47b44a"
_REQUIRED_COLUMNS = [
    "id",
    "entry_id",
    "subject",
    "jurisdiction",
    "upl_risk_tier",
    "pillar",
    "review_status",
    "variant_trust",
    "variant_mechanics",
    "variant_reinforcement",
    "variant_minimal",
    "created_at",
    "updated_at",
    "embedding",
]
_REQUIRED_INDEXES = {
    "ix_context_explanation_entries_entry_id",
    "ix_context_explanation_entries_subject",
    "ix_context_explanation_entries_jurisdiction",
    "ix_context_explanation_entries_pillar",
    "ix_context_explanation_entries_review_status",
    "ix_explanation_entries_lookup",
}


def _script_directory() -> ScriptDirectory:
    config = Config(str(_REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
    return ScriptDirectory.from_config(config)


def _database_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


def _run_alembic(database_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": _database_url(database_path),
            "SECRET_KEY": "context-explanation-migration-test-only-not-a-secret",
            "SEMPTIFY_ENV": "development",
            "SECURITY_MODE": "open",
            "TESTING": "true",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert completed.returncode == 0, (
        f"alembic {' '.join(args)} failed\n"
        f"stdout:\n{completed.stdout[-4000:]}\n"
        f"stderr:\n{completed.stderr[-4000:]}"
    )
    return completed


def _create_prior_context_facts(database_path: Path) -> None:
    conn = sqlite3.connect(database_path)
    try:
        conn.execute("CREATE TABLE context_facts (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()


def _create_preexisting_explanation_table(database_path: Path) -> None:
    conn = sqlite3.connect(database_path)
    try:
        conn.execute(
            """
            CREATE TABLE context_explanation_entries (
                id INTEGER NOT NULL PRIMARY KEY,
                entry_id VARCHAR(32) NOT NULL,
                subject VARCHAR(50) NOT NULL,
                jurisdiction VARCHAR(10) NOT NULL,
                upl_risk_tier VARCHAR(10) NOT NULL,
                pillar VARCHAR(10) NOT NULL,
                review_status VARCHAR(10) NOT NULL,
                variant_trust TEXT NOT NULL,
                variant_mechanics TEXT NOT NULL,
                variant_reinforcement TEXT NOT NULL,
                variant_minimal TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO context_explanation_entries (
                entry_id, subject, jurisdiction, upl_risk_tier, pillar, review_status,
                variant_trust, variant_mechanics, variant_reinforcement, variant_minimal,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "exp_preexisting",
                "repairs",
                "MN",
                "LOW",
                "KNOW",
                "BETA",
                "trust",
                "mechanics",
                "reinforcement",
                "minimal",
                "2026-08-19 00:00:00",
                "2026-08-19 00:00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _stamp_and_upgrade(database_path: Path) -> None:
    """Simulate a database already stamped at the pre-explanation boundary.

    Writing the one-row stamp table directly keeps these regression tests from
    paying a second full Alembic/app import per case; the migration path under
    test is still executed by the real Alembic CLI in a subprocess.
    """
    conn = sqlite3.connect(database_path)
    try:
        conn.execute(
            "CREATE TABLE alembic_version ("
            "version_num VARCHAR(32) NOT NULL, "
            "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
        )
        conn.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (_PRIOR_REVISION,))
        conn.commit()
    finally:
        conn.close()
    _run_alembic(database_path, "upgrade", _EMBEDDING_REVISION)


def _read_explanation_schema(database_path: Path) -> tuple[list[str], set[str], str, int, dict[str, bool]]:
    conn = sqlite3.connect(database_path)
    try:
        column_rows = conn.execute("PRAGMA table_info(context_explanation_entries)").fetchall()
        columns = [row[1] for row in column_rows]
        not_null = {row[1]: bool(row[3]) for row in column_rows}
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='context_explanation_entries'"
            )
        }
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        row_count = conn.execute("SELECT COUNT(*) FROM context_explanation_entries").fetchone()[0]
    finally:
        conn.close()
    return columns, indexes, version, row_count, not_null


def test_explanation_table_revision_orders_before_embedding_columns() -> None:
    script = _script_directory()
    create_revision = script.get_revision(_CREATE_REVISION)
    embedding_revision = script.get_revision(_EMBEDDING_REVISION)

    assert create_revision.down_revision == _PRIOR_REVISION
    assert embedding_revision.down_revision == _CREATE_REVISION


def test_migration_shape_matches_orm_metadata() -> None:
    os.environ.setdefault("SECRET_KEY", "context-explanation-shape-test-only-not-a-secret")
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///context_explanation_shape_test.db")

    from app.modules.context_engine.explanation_entries import ContextExplanationEntry

    table = ContextExplanationEntry.__table__
    orm_columns = list(table.columns.keys())
    assert set(orm_columns) == set(_REQUIRED_COLUMNS)
    assert [column for column in orm_columns if column != "embedding"] == _REQUIRED_COLUMNS[:-1]
    for column in _REQUIRED_COLUMNS:
        assert table.columns[column].nullable == (column == "embedding")

    indexes = {index.name: index for index in table.indexes}
    assert set(indexes) == _REQUIRED_INDEXES
    assert indexes["ix_context_explanation_entries_entry_id"].unique is True
    assert [column.name for column in indexes["ix_explanation_entries_lookup"].columns] == [
        "subject",
        "jurisdiction",
        "pillar",
        "review_status",
    ]


def test_stamped_sqlite_upgrade_creates_explanation_table_before_embedding(tmp_path: Path) -> None:
    database_path = tmp_path / "fresh_segment.db"
    _create_prior_context_facts(database_path)

    _stamp_and_upgrade(database_path)

    columns, indexes, version, row_count, not_null = _read_explanation_schema(database_path)
    assert version == _EMBEDDING_REVISION
    assert columns == _REQUIRED_COLUMNS
    assert _REQUIRED_INDEXES.issubset(indexes)
    assert row_count == 0
    assert all(not_null[column] for column in _REQUIRED_COLUMNS if column != "embedding")
    assert not not_null["embedding"]


def test_upgrade_preserves_preexisting_create_all_table_and_rows(tmp_path: Path) -> None:
    database_path = tmp_path / "preexisting_segment.db"
    _create_prior_context_facts(database_path)
    _create_preexisting_explanation_table(database_path)

    _stamp_and_upgrade(database_path)

    columns, indexes, version, row_count, not_null = _read_explanation_schema(database_path)
    assert version == _EMBEDDING_REVISION
    assert columns == _REQUIRED_COLUMNS
    assert _REQUIRED_INDEXES.issubset(indexes)
    assert row_count == 1
    assert all(not_null[column] for column in _REQUIRED_COLUMNS if column != "embedding")
    assert not not_null["embedding"]
