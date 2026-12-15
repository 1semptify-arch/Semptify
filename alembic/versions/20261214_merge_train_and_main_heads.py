"""Merge the merge-train head with the 2026-12-14 main sibling-head merge.

Revision ID: 20261214_merge_train_and_main_heads
Revises: 20261214_merge_train_heads, 3cc65ccd788b
Create Date: 2026-12-14

Two independent merge points landed on 2026-12-14:

- 20261214_merge_train_heads joins the four leaf migrations carried by the
  157-branch merge train (vault FTS drop, capability uniqueness, users drift
  cleanup, package user_id widening).
- 3cc65ccd788b joins the three sibling heads merged directly on main
  (function access tokens, vault manifest drop, deep-OCR payload scrub).

The two merge points cover disjoint revision sets and neither depends on the
other's schema operations, so this revision is deliberately schema-no-op. It
exists only to restore a single Alembic head for the combined history.
"""
from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "20261214_merge_train_and_main_heads"
down_revision: str | Sequence[str] | None = (
    "20261214_merge_train_heads",
    "3cc65ccd788b",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Merge point only — all schema/data changes live in the parent branches."""
    pass


def downgrade() -> None:
    """Merge point only — downgrading is delegated to the parent branches."""
    pass
