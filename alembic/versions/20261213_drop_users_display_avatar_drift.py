"""Drop legacy users.display_name/avatar_url drift.

Revision ID: 20261213_drop_users_display_avatar_drift
Revises: 20261212_merge_migration_heads
Create Date: 2026-12-13

Historical revision ``20250504_drop_display`` already expresses the canonical
schema intent: OAuth provider profile fields are not stored on the ``users``
table. A database whose Alembic stamp is downstream of that historical revision
can nevertheless still carry the columns when the original drop did not execute
or the stamp advanced past it. Alembic never re-runs that already-passed
revision, so this forward migration is the cleanup path.

The migration is deliberately inspector-guarded:

- on a fresh chain the columns are already absent, so this is a no-op;
- on a drifted database the columns are dropped when present;
- if either column contains any non-null value, the migration refuses to drop
  it and fails loudly for operator review instead of silently deleting data.

There is no meaningful downgrade. At the parent revision a clean chain does not
have these columns, while a drifted database does. After upgrade those two
states are indistinguishable, so re-adding the columns would corrupt clean
databases and re-open a tenant-PII storage surface that the ORM and privacy
boundary have already removed.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "20261213_drop_users_display_avatar_drift"
down_revision: str | Sequence[str] | None = "20261212_merge_migration_heads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DRIFT_COLUMNS = ("display_name", "avatar_url")
_COUNT_SQL = {
    "display_name": sa.text("SELECT COUNT(display_name) FROM users"),
    "avatar_url": sa.text("SELECT COUNT(avatar_url) FROM users"),
}


def upgrade() -> None:
    """Drop the legacy profile columns only when drift actually exists."""
    bind = op.get_bind()
    inspector = inspect(bind)

    if not inspector.has_table("users"):
        return

    existing_columns = {column["name"] for column in inspector.get_columns("users")}
    columns_to_drop = [column for column in _DRIFT_COLUMNS if column in existing_columns]
    if not columns_to_drop:
        return

    non_empty_columns = {}
    for column in columns_to_drop:
        non_null_count = bind.execute(_COUNT_SQL[column]).scalar_one()
        if non_null_count:
            non_empty_columns[column] = non_null_count

    if non_empty_columns:
        details = ", ".join(f"{column}={count}" for column, count in sorted(non_empty_columns.items()))
        raise RuntimeError(
            "Refusing to drop legacy users profile columns containing non-null values; "
            f"operator review required before destructive cleanup: {details}"
        )

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("users") as batch_op:
            for column in columns_to_drop:
                batch_op.drop_column(column)
        return

    for column in columns_to_drop:
        op.drop_column("users", column)


def downgrade() -> None:
    """Irreversible privacy cleanup — never recreate legacy profile columns."""
    return
