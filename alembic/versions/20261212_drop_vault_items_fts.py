"""Drop server-side vault item storage and full-text-search machinery.

Revision ID: 20261212_drop_vault_items_fts
Revises: 20261212_merge_zero_possession
Create Date: 2026-12-12

DESTRUCTIVE — PREPARED, NEVER RUN BY THE IMPLEMENTING AGENT.

Zero-possession scope: the server must not keep a SQL copy of tenant evidence
items, their audit payloads, or a PostgreSQL full-text-search path over their
title/summary/metadata. Production was verified empty before this migration
was prepared (0 rows in both tables), so there is no tenant-row data migration
by design.

Dropped objects:

- ``unified_timeline`` — legacy SQL view over the retired document/vault-item
  tables. Dropped first when present so it cannot hold a dependency open.
- ``vault_audit_logs`` — server-side before/after audit payload table keyed to
  vault items. Certificate/audit-retention policy remains separately tracked;
  this migration does not decide that policy.
- ``vault_items`` — server-side evidence-item table with title, summary,
  metadata, location, source, and incident linkage.
- ``update_vault_item_search_vector()`` and
  ``update_document_search_vector()`` — PostgreSQL trigger functions left from
  the retired FTS schema. Table drops remove triggers automatically; the
  helper functions are dropped explicitly when present.

Every table drop is inspector-guarded so databases that never had one of these
objects are unaffected. No CASCADE is used: if an unknown dependent object
exists, the migration must fail loudly for a human rather than silently
widening the blast radius.

Downgrade recreates empty table shells only. Row data is unrecoverable by
design — that is the point of the teardown.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261212_drop_vault_items_fts"
down_revision: str | Sequence[str] | None = "20261212_merge_zero_possession"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    # The historical view migration is not reliable in every environment, so
    # use an idempotent SQL drop rather than assuming the view exists.
    op.execute("DROP VIEW IF EXISTS unified_timeline")

    if bind.dialect.name == "postgresql":
        op.execute("DROP FUNCTION IF EXISTS update_vault_item_search_vector()")
        op.execute("DROP FUNCTION IF EXISTS update_document_search_vector()")

    # FK-safe order: audit rows reference vault_items.item_id.
    if inspector.has_table("vault_audit_logs"):
        op.drop_table("vault_audit_logs")
    if inspector.has_table("vault_items"):
        op.drop_table("vault_items")


def downgrade() -> None:
    """Recreate empty shells. Data is unrecoverable by design."""
    bind = op.get_bind()
    inspector = inspect(bind)

    if not inspector.has_table("vault_items"):
        op.create_table(
            "vault_items",
            sa.Column("item_id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("user_id", sa.String(256), nullable=False),
            sa.Column("event_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column("record_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column("semptify_entry_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column("item_type", sa.String(50), nullable=False),
            sa.Column("folder", sa.String(255), nullable=True),
            sa.Column("tags", sa.JSON(), nullable=True),
            sa.Column("related_incident_id", sa.Integer(), nullable=True),
            sa.Column("source", sa.String(100), nullable=True),
            sa.Column("severity", sa.String(20), nullable=True),
            sa.Column("status", sa.String(20), nullable=True),
            sa.Column("location_data", sa.JSON(), nullable=True),
            sa.Column("item_metadata", sa.JSON(), nullable=False),
            sa.Column("file_path", sa.String(500), nullable=True),
            sa.Column("title", sa.String(255), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["related_incident_id"], ["incidents.incident_id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("item_id"),
        )
        op.create_index("ix_vault_items_user_id", "vault_items", ["user_id"])
        op.create_index("ix_vault_items_related_incident_id", "vault_items", ["related_incident_id"])
        op.create_index("ix_vault_items_event_time", "vault_items", ["event_time"])
        op.create_index("ix_vault_items_record_time", "vault_items", ["record_time"])
        op.create_index("ix_vault_items_semptify_entry_time", "vault_items", ["semptify_entry_time"])

    if not inspector.has_table("vault_audit_logs"):
        op.create_table(
            "vault_audit_logs",
            sa.Column("log_id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("item_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.String(256), nullable=True),
            sa.Column("action", sa.String(50), nullable=False),
            sa.Column("action_context", sa.String(100), nullable=True),
            sa.Column("before_state", sa.JSON(), nullable=True),
            sa.Column("after_state", sa.JSON(), nullable=True),
            sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["item_id"], ["vault_items.item_id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("log_id"),
        )
        op.create_index("ix_vault_audit_logs_item_id", "vault_audit_logs", ["item_id"])
        op.create_index("ix_vault_audit_logs_user_id", "vault_audit_logs", ["user_id"])
        op.create_index("ix_vault_audit_logs_timestamp", "vault_audit_logs", ["timestamp"])
