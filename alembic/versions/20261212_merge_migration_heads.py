"""Merge the December 2026 migration heads into one production path.

Revision ID: 20261212_merge_migration_heads
Revises: 20261211_function_access_tokens, 20261212_drop_vault_manifest, 20261212_scrub_deep_ocr_payload
Create Date: 2026-12-12

The consolidated merge train landed three independent migrations with the same
parent revision:

- 20261211_function_access_tokens creates the independent token-hash table.
- 20261212_drop_vault_manifest drops the server-side document manifest tables.
- 20261212_scrub_deep_ocr_payload scrubs Deep OCR rows in document_pipeline_index.

Those operations do not depend on one another, so this revision is deliberately
schema-no-op. It exists only to give Alembic one unambiguous head again while
preserving every branch in the production upgrade path.
"""
from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "20261212_merge_migration_heads"
down_revision: str | Sequence[str] | None = (
    "20261211_function_access_tokens",
    "20261212_drop_vault_manifest",
    "20261212_scrub_deep_ocr_payload",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Merge point only — all schema/data changes live in the parent branches."""
    pass


def downgrade() -> None:
    """Merge point only — downgrading is delegated to the parent branches."""
    pass
