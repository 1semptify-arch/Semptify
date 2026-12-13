"""
PostgreSQL full-text search indexes — intentionally omitted legacy surface

Revision ID: 20250424_add_search_indexes
Revises: 20250424_add_invite_codes
Create Date: 2026-04-24

This revision was inserted into an already-consumed historical position. At
that position it references vault_items before vault_items is created, and its
documents trigger also references an extracted_text column which the baseline
documents table never had. Production is downstream of the position but has
neither search_vector column, confirming that the revision never became part of
the production schema.

The surface is omitted rather than repaired in place because it is not live
schema: current ORM models do not declare search_vector on either table, no
registered application path uses app.core.postgres_fts, and the legacy
documents table is dropped by the zero-possession teardown at the current head.
If PostgreSQL FTS is wanted in the future it needs a new forward migration
designed against the current schema and privacy boundary, not silent revival of
this retro-inserted one.

Editing the forward operation does not re-run in production because production
is already downstream of this revision. It only makes fresh-chain execution
explicit and reproducible. Downgrade is defensive for old development databases
that may have manually created parts of the objects.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

# revision identifiers, used by Alembic.
revision: str = '20250424_add_search_indexes'
down_revision: Union[str, None] = '20250424_add_invite_codes'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Omit the retired full-text-search surface."""
    return None


def _column_names(inspector: sa.engine.reflection.Inspector, table_name: str) -> set[str]:
    return {column["name"] for column in inspector.get_columns(table_name)}


def downgrade() -> None:
    """Remove partial legacy FTS objects when they exist."""
    bind = op.get_bind()
    inspector = inspect(bind)

    if inspector.has_table("documents"):
        op.execute("DROP TRIGGER IF EXISTS trigger_update_document_search_vector ON documents")
        op.execute("DROP INDEX IF EXISTS idx_documents_search_vector")
        if "search_vector" in _column_names(inspector, "documents"):
            op.drop_column("documents", "search_vector")

    if inspector.has_table("vault_items"):
        op.execute("DROP TRIGGER IF EXISTS trigger_update_vault_item_search_vector ON vault_items")
        op.execute("DROP INDEX IF EXISTS idx_vault_items_search_vector")
        if "search_vector" in _column_names(inspector, "vault_items"):
            op.drop_column("vault_items", "search_vector")

    op.execute("DROP FUNCTION IF EXISTS update_document_search_vector()")
    op.execute("DROP FUNCTION IF EXISTS update_vault_item_search_vector()")
