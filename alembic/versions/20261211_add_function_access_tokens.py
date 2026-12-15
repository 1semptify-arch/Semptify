"""Add database-backed function access tokens.

Function access tokens are short-lived bearer capabilities used by the vault
and overlay flows. Persisting only their hashes keeps issuance, verification,
refresh, and revocation consistent across multiple app instances without
storing usable bearer tokens in the database.

Revision ID: 20261211_function_access_tokens
Revises: 20261110_voice_post_flags
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261211_function_access_tokens"
down_revision: str | Sequence[str] | None = "20261110_voice_post_flags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "function_access_tokens",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "context",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=True,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("token_hash"),
    )
    op.create_index(
        "ix_function_access_tokens_user_id",
        "function_access_tokens",
        ["user_id"],
    )
    op.create_index(
        "ix_function_access_tokens_expires_at",
        "function_access_tokens",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_function_access_tokens_expires_at", table_name="function_access_tokens")
    op.drop_index("ix_function_access_tokens_user_id", table_name="function_access_tokens")
    op.drop_table("function_access_tokens")
