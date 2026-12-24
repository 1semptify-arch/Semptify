"""Minimize legacy identity email/display_name columns.

Revision ID: 20261216_minimize_legacy_identity_email
Revises: 20261216_minimize_admin_audit_client_ids
Create Date: 2026-12-16

Semptify's live storage-OAuth contract authenticates a returning person by
provider plus provider-asserted subject id. It does not read or write a
server-side email address or display name. The ORM already omits these fields,
but pre-privacy-boundary databases can still carry these legacy columns:

- ``users.email``;
- ``linked_providers.email``; and
- ``linked_providers.display_name``.

This forward-only migration removes that schema surface so legacy rows cannot
continue carrying identity PII invisibly and future callers cannot write it by
mistake. The removal is intentional data minimization, not drift repair: the
migration records count-only evidence before dropping the columns and never
prints or copies the values being removed.

The operation is inspector-guarded. A fresh chain, a partial development
database, or a database where the columns are already absent can still reach
head. Downgrade is deliberately a no-op: deleted personal data must not be
restorable through Alembic. Reversibility is by pre-migration backup/snapshot
only, as required by the production migration decision.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "20261216_minimize_legacy_identity_email"
down_revision: str | Sequence[str] | None = "20261216_minimize_admin_audit_client_ids"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TARGETS = {
    "users": ("email",),
    "linked_providers": ("email", "display_name"),
}


def _count_rows(bind, table: str) -> int:
    return bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one()


def _count_non_null(bind, table: str, column: str) -> int:
    return bind.execute(sa.text(f"SELECT COUNT({column}) FROM {table}")).scalar_one()


def _drop_columns(bind, table: str, columns: list[str]) -> None:
    if not columns:
        return
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(table) as batch_op:
            for column in columns:
                batch_op.drop_column(column)
        return
    for column in columns:
        op.drop_column(table, column)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    evidence: dict[str, object] = {}
    failures: list[str] = []

    for table, target_columns in _TARGETS.items():
        table_present = inspector.has_table(table)
        evidence[f"{table}_table"] = "present" if table_present else "absent"
        if not table_present:
            for column in target_columns:
                evidence[f"{table}_{column}_rows_before"] = 0
                evidence[f"{table}_{column}_dropped"] = "false"
            continue

        existing_columns = {column["name"] for column in inspector.get_columns(table)}
        present_columns = [column for column in target_columns if column in existing_columns]
        evidence[f"{table}_total_rows"] = _count_rows(bind, table)

        for column in target_columns:
            rows_before = _count_non_null(bind, table, column) if column in present_columns else 0
            evidence[f"{table}_{column}_rows_before"] = rows_before
            evidence[f"{table}_{column}_dropped"] = "true" if column in present_columns else "false"

        _drop_columns(bind, table, present_columns)

        refreshed_inspector = inspect(bind)
        remaining_columns = {column["name"] for column in refreshed_inspector.get_columns(table)}
        still_present = [column for column in target_columns if column in remaining_columns]
        if still_present:
            failures.append(f"{table} columns still present: {','.join(still_present)}")

    if failures:
        raise RuntimeError("legacy identity email minimization incomplete: " + "; ".join(failures))

    ordered_keys: list[str] = []
    for table, target_columns in _TARGETS.items():
        ordered_keys.append(f"{table}_table")
        if evidence.get(f"{table}_table") == "present":
            ordered_keys.append(f"{table}_total_rows")
        for column in target_columns:
            ordered_keys.extend(
                (
                    f"{table}_{column}_rows_before",
                    f"{table}_{column}_dropped",
                )
            )

    rendered = " ".join(f"{key}={evidence[key]}" for key in ordered_keys)
    print(f"legacy_identity_email_minimization: {rendered} identity_values_printed=0")


def downgrade() -> None:
    """Irreversible privacy cleanup — never recreate legacy identity columns."""
    return
