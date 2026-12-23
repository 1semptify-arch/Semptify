"""Merge migration heads and enforce unique user capability rows.

Revision ID: 20261212_unique_user_capability_rows
Revises: 20261211_function_access_tokens, 20261212_drop_vault_manifest, 20261212_scrub_deep_ocr_payload
Create Date: 2026-12-12

The three current heads all descend from 20261110_voice_post_flags. This
revision merges them and then makes the capability lifecycle invariant real:
one row per (user_id, module_name).

Dedupe rule: rows are ordered per pair by newest update, then newest id.
When active and inactive duplicates conflict, the newest inactive row survives
unless a newer active row carries explicit non-default grant provenance
(admin/user/legal-share activation). That fail-closed rule prevents the old
first-login resurrection bug from silently overriding an admin revocation
while preserving evidence-backed explicit regrants. Duplicate rows removed by
this migration are not recoverable through downgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261212_unique_user_capability_rows"
down_revision: str | Sequence[str] | None = (
    "20261211_function_access_tokens",
    "20261212_drop_vault_manifest",
    "20261212_scrub_deep_ocr_payload",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "user_capabilities"
_CONSTRAINT = "uq_user_capabilities_user_module"
_COLUMNS = ("user_id", "module_name")


def _dedupe_user_capabilities(bind) -> int:
    """Delete duplicate capability rows using fail-closed survivor semantics."""
    metadata = sa.MetaData()
    table = sa.Table(_TABLE, metadata, autoload_with=bind)
    rows = bind.execute(
        sa.select(
            table.c.id,
            table.c.user_id,
            table.c.module_name,
            table.c.is_active,
            table.c.source,
        ).order_by(
            table.c.user_id,
            table.c.module_name,
            table.c.updated_at.desc(),
            table.c.id.desc(),
        )
    ).all()

    grouped: dict[tuple[str, str], list[dict]] = {}
    for row_id, user_id, module_name, is_active, source in rows:
        grouped.setdefault((user_id, module_name), []).append(
            {"id": row_id, "is_active": is_active, "source": source}
        )

    duplicate_ids: list[int] = []
    for group_rows in grouped.values():
        first_active_index = next(
            (index for index, row in enumerate(group_rows) if row["is_active"]),
            None,
        )
        first_inactive_index = next(
            (index for index, row in enumerate(group_rows) if not row["is_active"]),
            None,
        )
        first_explicit_active_index = next(
            (
                index
                for index, row in enumerate(group_rows)
                if row["is_active"] and row["source"] != "role_default"
            ),
            None,
        )

        if first_active_index is not None and first_inactive_index is not None:
            explicit_regrant_is_newest = (
                first_explicit_active_index is not None and first_explicit_active_index < first_inactive_index
            )
            survivor_index = first_explicit_active_index if explicit_regrant_is_newest else first_inactive_index
        elif first_active_index is not None:
            survivor_index = first_active_index
        else:
            survivor_index = 0

        survivor_id = group_rows[survivor_index]["id"]
        duplicate_ids.extend(row["id"] for row in group_rows if row["id"] != survivor_id)

    if duplicate_ids:
        bind.execute(table.delete().where(table.c.id.in_(duplicate_ids)))
    return len(duplicate_ids)


def _has_unique_covering_columns(bind) -> bool:
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        return False
    wanted = set(_COLUMNS)
    for constraint in inspector.get_unique_constraints(_TABLE):
        if constraint.get("name") == _CONSTRAINT or set(constraint.get("column_names") or []) == wanted:
            return True
    for index in inspector.get_indexes(_TABLE):
        if index.get("unique") and set(index.get("column_names") or []) == wanted:
            return True
    return False


def _has_named_unique(bind) -> bool:
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        return False
    if any(constraint.get("name") == _CONSTRAINT for constraint in inspector.get_unique_constraints(_TABLE)):
        return True
    return any(
        index.get("name") == _CONSTRAINT and index.get("unique")
        for index in inspector.get_indexes(_TABLE)
    )


def _create_unique_constraint(bind) -> None:
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.create_unique_constraint(_CONSTRAINT, list(_COLUMNS))
    else:
        op.create_unique_constraint(_CONSTRAINT, _TABLE, list(_COLUMNS))


def _drop_unique_constraint(bind) -> None:
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_constraint(_CONSTRAINT, type_="unique")
    else:
        op.drop_constraint(_CONSTRAINT, _TABLE, type_="unique")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        raise RuntimeError("user_capabilities table is required before enforcing uniqueness")

    _dedupe_user_capabilities(bind)
    if not _has_unique_covering_columns(bind):
        _create_unique_constraint(bind)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table(_TABLE) and _has_named_unique(bind):
        _drop_unique_constraint(bind)
