"""Merge the post-December-12 migration heads into one production path.

Revision ID: 20261214_merge_train_heads
Revises: 20261212_drop_vault_items_fts, 20261212_unique_user_capability_rows, 20261213_drop_users_display_avatar_drift, 20261213_widen_package_user_ids
Create Date: 2026-12-14

The 2026-12-14 merge train landed four independent leaf migrations, each a
descendant of an earlier merge point:

- 20261212_drop_vault_items_fts drops the vault items FTS objects.
- 20261212_unique_user_capability_rows enforces unique capability rows.
- 20261213_drop_users_display_avatar_drift drops legacy users profile columns.
- 20261213_widen_package_user_ids widens package/MNDES user_id columns.

Those operations do not depend on one another, so this revision is deliberately
schema-no-op. It exists only to give Alembic one unambiguous head again while
preserving every branch in the production upgrade path.
"""
from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "20261214_merge_train_heads"
down_revision: str | Sequence[str] | None = (
    "20261212_drop_vault_items_fts",
    "20261212_unique_user_capability_rows",
    "20261213_drop_users_display_avatar_drift",
    "20261213_widen_package_user_ids",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Merge point only — all schema/data changes live in the parent branches."""
    pass


def downgrade() -> None:
    """Merge point only — downgrading is delegated to the parent branches."""
    pass
