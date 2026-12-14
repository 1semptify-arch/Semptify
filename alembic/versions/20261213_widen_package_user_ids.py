"""Widen package user_id columns to VARCHAR(256).

Revision ID: 20261213_widen_package_user_ids
Revises: 20261212_merge_migration_heads
Create Date: 2026-12-13

The historical widening branch can run before the package/MNDES tables are
created in a fresh topological ordering. Alembic still reaches the merge, but
those later-created ``user_id`` columns remain VARCHAR(24). Production is
already downstream of the historical positions, so the repair must be a new
forward migration rather than a rewrite of consumed revisions.

The width change covers the surviving package tables measured in the fresh
chain:

- ``mndes_exhibit_packages``
- ``mndes_exhibit_items``
- ``packages``
- ``package_attestations``
- ``package_attachments``

The operations are inspector-guarded so environments that never owned these
legacy tables can still move forward. If one of the tables exists without its
expected ``user_id`` column, the migration fails loudly instead of treating
schema corruption as a skippable object.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261213_widen_package_user_ids"
down_revision: str | Sequence[str] | None = "20261212_merge_migration_heads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PACKAGE_USER_ID_TABLES = (
    "mndes_exhibit_packages",
    "mndes_exhibit_items",
    "packages",
    "package_attestations",
    "package_attachments",
)


def _existing_package_tables(inspector) -> list[str]:
    tables: list[str] = []
    for table in _PACKAGE_USER_ID_TABLES:
        if not inspector.has_table(table):
            continue
        column_names = {column["name"] for column in inspector.get_columns(table)}
        if "user_id" not in column_names:
            raise RuntimeError(f"{table} exists without expected user_id column")
        tables.append(table)
    return tables


def _alter_user_id(bind, table: str, *, existing_type: sa.types.TypeEngine, target_type: sa.types.TypeEngine) -> None:
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column(
                "user_id",
                existing_type=existing_type,
                type_=target_type,
                existing_nullable=False,
            )
        return

    op.alter_column(
        table,
        "user_id",
        existing_type=existing_type,
        type_=target_type,
        existing_nullable=False,
    )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    for table in _existing_package_tables(inspector):
        _alter_user_id(
            bind,
            table,
            existing_type=sa.String(24),
            target_type=sa.String(256),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    for table in reversed(_existing_package_tables(inspector)):
        _alter_user_id(
            bind,
            table,
            existing_type=sa.String(256),
            target_type=sa.String(24),
        )
