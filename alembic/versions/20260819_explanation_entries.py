"""Create context_explanation_entries before embedding columns.

Revision ID: 20260819_explanation_entries
Revises: 7f002a47b44a
Create Date: 2026-08-19

The curated explanation table was added to the ORM and then altered by
``20260820_add_embedding_columns``, but no migration ever created it. Alembic
runs before ``create_all`` during deployment, so a fresh or disaster-recovery
chain failed with ``NoSuchTableError`` even though existing dev databases often
had the table already through ``create_all``.

This revision makes the table migration-owned. The upgrade is inspector-guarded
for databases where ``create_all`` already created the correct shape; a partial
or incompatible pre-existing table fails loudly instead of being treated as a
skippable object. The table is created without ``embedding`` here because the
next revision owns that dialect-aware column.

Downgrade cannot know whether an empty pre-existing table was originally created
by this migration or by the historical ``create_all`` boundary. It therefore
refuses to drop a non-empty table rather than silently destroying curated
content. Empty tables are dropped so a clean chain can reverse the revision.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20260819_explanation_entries"
down_revision: str | Sequence[str] | None = "7f002a47b44a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "context_explanation_entries"
_INDEXES = (
    ("ix_context_explanation_entries_entry_id", ["entry_id"], True),
    ("ix_context_explanation_entries_subject", ["subject"], False),
    ("ix_context_explanation_entries_jurisdiction", ["jurisdiction"], False),
    ("ix_context_explanation_entries_pillar", ["pillar"], False),
    ("ix_context_explanation_entries_review_status", ["review_status"], False),
    (
        "ix_explanation_entries_lookup",
        ["subject", "jurisdiction", "pillar", "review_status"],
        False,
    ),
)
_COLUMN_TYPES = {
    "id": (sa.Integer, None),
    "entry_id": (sa.String, 32),
    "subject": (sa.String, 50),
    "jurisdiction": (sa.String, 10),
    "upl_risk_tier": (sa.String, 10),
    "pillar": (sa.String, 10),
    "review_status": (sa.String, 10),
    "variant_trust": (sa.Text, None),
    "variant_mechanics": (sa.Text, None),
    "variant_reinforcement": (sa.Text, None),
    "variant_minimal": (sa.Text, None),
    "created_at": (sa.DateTime, None),
    "updated_at": (sa.DateTime, None),
}


def _create_table() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("entry_id", sa.String(length=32), nullable=False),
        sa.Column("subject", sa.String(length=50), nullable=False),
        sa.Column("jurisdiction", sa.String(length=10), nullable=False),
        sa.Column("upl_risk_tier", sa.String(length=10), nullable=False),
        sa.Column("pillar", sa.String(length=10), nullable=False),
        sa.Column("review_status", sa.String(length=10), nullable=False),
        sa.Column("variant_trust", sa.Text(), nullable=False),
        sa.Column("variant_mechanics", sa.Text(), nullable=False),
        sa.Column("variant_reinforcement", sa.Text(), nullable=False),
        sa.Column("variant_minimal", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    for name, columns, unique in _INDEXES:
        op.create_index(name, _TABLE, columns, unique=unique)


def _validate_existing_table(inspector) -> None:
    reflected_columns = {column["name"]: column for column in inspector.get_columns(_TABLE)}
    missing = sorted(set(_COLUMN_TYPES) - set(reflected_columns))
    if missing:
        raise RuntimeError(
            "context_explanation_entries exists but is missing required base columns: " + ", ".join(missing)
        )

    for column_name, (expected_type, expected_length) in _COLUMN_TYPES.items():
        reflected = reflected_columns[column_name]
        reflected_type = reflected["type"]
        reflected_length = getattr(reflected_type, "length", None)
        if not isinstance(reflected_type, expected_type) or (
            expected_length is not None and reflected_length != expected_length
        ):
            raise RuntimeError(
                f"context_explanation_entries.{column_name} has incompatible type {reflected_type!r}"
            )
        if reflected["nullable"]:
            raise RuntimeError(f"context_explanation_entries.{column_name} is nullable but must be NOT NULL")

    existing_indexes = {index["name"]: index for index in inspector.get_indexes(_TABLE)}
    for name, columns, unique in _INDEXES:
        existing = existing_indexes.get(name)
        if existing is None:
            op.create_index(name, _TABLE, columns, unique=unique)
            continue
        existing_columns = list(existing.get("column_names") or [])
        existing_unique = bool(existing.get("unique"))
        if existing_columns != columns or existing_unique != unique:
            raise RuntimeError(
                f"context_explanation_entries index {name} has incompatible shape: "
                f"columns={existing_columns}, unique={existing_unique}"
            )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    if inspector.has_table(_TABLE):
        _validate_existing_table(inspector)
    else:
        _create_table()


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table(_TABLE):
        return

    row_count = bind.execute(sa.text(f"SELECT COUNT(*) FROM {_TABLE}")).scalar_one()
    if row_count:
        raise RuntimeError(
            "refusing to downgrade 20260819_explanation_entries because "
            "context_explanation_entries contains curated rows"
        )

    existing_indexes = {index["name"] for index in inspector.get_indexes(_TABLE)}
    for name, _columns, _unique in reversed(_INDEXES):
        if name in existing_indexes:
            op.drop_index(name, table_name=_TABLE)
    op.drop_table(_TABLE)
