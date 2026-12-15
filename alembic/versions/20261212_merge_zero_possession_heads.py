"""Merge the three zero-possession migration branches.

Revision ID: 20261212_merge_zero_possession
Revises: 20261211_function_access_tokens, 20261212_drop_vault_manifest, 20261212_scrub_deep_ocr_payload
Create Date: 2026-12-12

Three independent migrations branched directly from
``20261110_voice_post_flags``:

- ``20261211_function_access_tokens``
- ``20261212_drop_vault_manifest``
- ``20261212_scrub_deep_ocr_payload``

This revision is the normal Alembic merge point for those independent
branches. It intentionally performs no schema or data operation.
"""
from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "20261212_merge_zero_possession"
down_revision: str | Sequence[str] | None = (
    "20261211_function_access_tokens",
    "20261212_drop_vault_manifest",
    "20261212_scrub_deep_ocr_payload",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
