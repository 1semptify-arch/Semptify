"""
Unified Timeline View & Indexes — intentionally omitted legacy surface

Revision ID: 20250422_unified_timeline
Revises: 81c36d8f2466
Create Date: 2025-04-22

This revision originally attempted to create a ``unified_timeline`` SQL view
over documents, timeline_events, calendar_events, and vault_items. It could
not execute at this point in a fresh chain: vault_items is created later, and
the view SQL also referenced timeline columns that did not yet exist.

The omission is intentional rather than a deferred fix:

- production is downstream of this revision but does not have the view;
- no application code queries the database view (the timeline API composes
  its response in Python/SQLAlchemy instead); and
- the zero-possession teardown at the current head drops the legacy documents
  table, so a documents-based view cannot be part of the final schema anyway.

Because production was already beyond this position when the revision was
inserted into the historical chain, editing the forward operation does not
re-run anywhere in production. It only makes fresh databases honest: the view
is dead schema and is not created. Downgrade remains defensive for any old
development database that did manually create the objects.
"""

from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision = '20250422_unified_timeline'
down_revision = '81c36d8f2466'
branch_labels = None
depends_on = None


def upgrade():
    """Omit the retired unified_timeline view and its companion indexes."""
    return None


def downgrade():
    """Defensively remove the retired objects if a legacy database has them."""
    op.execute(text("DROP VIEW IF EXISTS unified_timeline"))
    op.execute(text("DROP INDEX IF EXISTS idx_documents_user_uploaded"))
    op.execute(text("DROP INDEX IF EXISTS idx_timeline_events_user_date"))
    op.execute(text("DROP INDEX IF EXISTS idx_calendar_events_user_start"))
    op.execute(text("DROP INDEX IF EXISTS idx_vault_items_user_event_time"))
    op.execute(text("DROP INDEX IF EXISTS idx_vault_items_user_record_time"))
    op.execute(text("DROP INDEX IF EXISTS idx_vault_items_metadata_gin"))
    op.execute(text("DROP INDEX IF EXISTS idx_vault_items_tags_gin"))
