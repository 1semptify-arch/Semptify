"""Drop server-side document manifest tables — zero-possession teardown.

Revision ID: 20261212_drop_vault_manifest
Revises: 20261110_voice_post_flags
Create Date: 2026-12-12

DESTRUCTIVE — PREPARED, NEVER RUN BY THE IMPLEMENTING AGENT.

Brad-approved scope (review card brad-approve-vault-index-zero-possession,
2026-12-12; audit handoffs/vault-index-privacy-audit-2026-12-11.md — note the
section 7.5 additive-migration procedure in that document is VOID per the
amended scope): the server holds no document manifest. vault.db in the
tenant's own storage is the only manifest. There is NO data migration by
design — these tables' contents are deleted outright:

  - document_shares   — empty in prod per the audit; shares have persisted as
                        DOCUMENT_SHARE overlays in the owner's vault since #280.
                        Dropped first: it holds the FK to vault_index.vault_id.
  - vault_hash_index  — global cross-tenant hash-correlation oracle (43
                        distinct hashes / 99 rows in prod). Per-tenant dedupe
                        lives in vault.db now; the cross-tenant artifact dies.
  - vault_user_index  — redundant per-user index of a per-user vault; its
                        entire purpose was server-side inventory.
  - vault_index       — the server-side document manifest itself.
  - documents         — legacy parallel manifest. It exists in production
                        through the pre-Alembic create_all schema and exists in
                        fresh chains because the repaired baseline snapshot now
                        creates it; guarded drop so environments without it
                        are unaffected.

Every table drop is inspector-guarded so re-running, or running against a
database that never had one of these tables, is a no-op for that table. The
retired unified_timeline view is dropped first with DROP VIEW IF EXISTS
because PostgreSQL otherwise blocks DROP TABLE documents while a dependent
view exists. Production was measured before this repair: it does not have
unified_timeline, so this is defensive cleanup there and a no-op. No CASCADE
is used: if an unknown dependent object exists, the migration must fail loudly
for a human rather than silently widening the blast radius.

Downgrade recreates empty table shells matching the pre-drop column shape.
Row data is unrecoverable by design — that is the point of the teardown.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


# revision identifiers, used by Alembic.
revision: str = '20261212_drop_vault_manifest'
down_revision: Union[str, Sequence[str], None] = '20261110_voice_post_flags'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# FK-safe drop order: document_shares references vault_index.vault_id
# (NO ACTION), so it must go first. vault_user_index / vault_hash_index
# reference vault_index with CASCADE but drop explicitly regardless.
_DROP_ORDER = (
    "document_shares",
    "vault_hash_index",
    "vault_user_index",
    "vault_index",
    "documents",
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    op.execute("DROP VIEW IF EXISTS unified_timeline")
    for table in _DROP_ORDER:
        if inspector.has_table(table):
            op.drop_table(table)


def downgrade() -> None:
    """Recreate empty shells. Data is unrecoverable by design."""
    bind = op.get_bind()
    inspector = inspect(bind)

    if not inspector.has_table("vault_index"):
        op.create_table(
            "vault_index",
            sa.Column("vault_id", sa.String(36), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("filename", sa.String(255), nullable=False),
            sa.Column("safe_filename", sa.String(255), nullable=False),
            sa.Column("sha256_hash", sa.String(64), nullable=False),
            sa.Column("file_size", sa.Integer(), nullable=False),
            sa.Column("mime_type", sa.String(100), nullable=False),
            sa.Column("storage_path", sa.String(500), nullable=False),
            sa.Column("provider_file_id", sa.String(128), nullable=True),
            sa.Column("storage_provider", sa.String(50), nullable=False),
            sa.Column("document_type", sa.String(50), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("tags", sa.String(500), nullable=True),
            sa.Column("certificate_id", sa.String(36), nullable=True),
            sa.Column("registry_id", sa.String(24), nullable=True),
            sa.Column("integrity_status", sa.String(20), nullable=False, server_default="unverified"),
            sa.Column("processed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("source_module", sa.String(50), nullable=False, server_default="direct"),
            sa.Column("review_state_json", sa.Text(), nullable=True),
            sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("event_date", sa.DateTime(timezone=True), nullable=True),
            sa.Column("received_date", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("vault_id"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        )
        op.create_index("ix_vault_index_user_id", "vault_index", ["user_id"])
        op.create_index("ix_vault_index_sha256_hash", "vault_index", ["sha256_hash"])
        op.create_index("ix_vault_index_registry_id", "vault_index", ["registry_id"])

    if not inspector.has_table("vault_user_index"):
        op.create_table(
            "vault_user_index",
            sa.Column("user_id", sa.String(256), nullable=False),
            sa.Column("vault_id", sa.String(36), nullable=False),
            sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("user_id", "vault_id"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["vault_id"], ["vault_index.vault_id"], ondelete="CASCADE"),
        )

    if not inspector.has_table("vault_hash_index"):
        op.create_table(
            "vault_hash_index",
            sa.Column("sha256_hash", sa.String(64), nullable=False),
            sa.Column("vault_id", sa.String(36), nullable=False),
            sa.Column("user_id", sa.String(256), nullable=False),
            sa.Column("ref_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("sha256_hash"),
            sa.ForeignKeyConstraint(["vault_id"], ["vault_index.vault_id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        )

    if not inspector.has_table("document_shares"):
        op.create_table(
            "document_shares",
            sa.Column("id", sa.String(36), nullable=False),
            sa.Column("owner_user_id", sa.String(128), nullable=False),
            sa.Column("vault_id", sa.String(36), nullable=False),
            sa.Column("recipient_identifier", sa.String(255), nullable=False),
            sa.Column("scope", sa.String(20), nullable=False),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("share_token", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("accessed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("access_count", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"]),
            sa.ForeignKeyConstraint(["vault_id"], ["vault_index.vault_id"]),
            sa.UniqueConstraint("share_token"),
        )
        op.create_index("ix_document_shares_owner_user_id", "document_shares", ["owner_user_id"])
        op.create_index("ix_document_shares_vault_id", "document_shares", ["vault_id"])
        op.create_index("ix_document_shares_share_token", "document_shares", ["share_token"])

    if not inspector.has_table("documents"):
        op.create_table(
            "documents",
            sa.Column("id", sa.String(36), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("filename", sa.String(255), nullable=False),
            sa.Column("original_filename", sa.String(255), nullable=False),
            sa.Column("file_path", sa.String(500), nullable=False),
            sa.Column("file_size", sa.Integer(), nullable=False),
            sa.Column("mime_type", sa.String(100), nullable=False),
            sa.Column("sha256_hash", sa.String(64), nullable=False),
            sa.Column("certificate_path", sa.String(500), nullable=True),
            sa.Column("document_type", sa.String(50), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("tags", sa.String(500), nullable=True),
            sa.Column("is_privileged", sa.Boolean(), nullable=True),
            sa.Column("is_work_product", sa.Boolean(), nullable=True),
            sa.Column("created_by_role", sa.String(20), nullable=True),
            sa.Column("attorney_id", sa.String(36), nullable=True),
            sa.Column("privilege_waived", sa.Boolean(), nullable=True),
            sa.Column("deep_ocr_status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("event_date", sa.DateTime(timezone=True), nullable=True),
            sa.Column("received_date", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        )
        op.create_index("ix_documents_user_id", "documents", ["user_id"])
        op.create_index("ix_documents_is_privileged", "documents", ["is_privileged"])
