"""add embedding columns for context_explanation_entries and context_facts

Adds dialect-aware ``AsymmetricVector`` columns so the same code runs on
SQLite (dev) and PostgreSQL + pgvector (production). Embeddings are
pre-computed at authoring time with all-MiniLM-L6-v2.

Revision ID: 20260820_add_embedding_columns
Revises: 20260819_explanation_entries
Create Date: 2026-08-20
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op
from app.core.database_types import AsymmetricVector
from app.modules.context_engine.embedding_model import EMBEDDING_DIMENSIONS

revision: str = "20260820_add_embedding_columns"
down_revision: str | Sequence[str] | None = "20260819_explanation_entries"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add embedding columns."""
    bind = op.get_bind()
    inspector = inspect(bind)

    if bind.dialect.name == "postgresql":
        # pgvector must be enabled before a VECTOR column can be created.
        op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector;"))

    # context_explanation_entries is a create_all-owned table with no creating
    # migration. On a fresh Alembic-only database it does not exist yet; skip it
    # here and let the post-migration create_all create the current model shape.
    explanation_exists = inspector.has_table("context_explanation_entries")
    facts_exists = inspector.has_table("context_facts")
    explanation_cols = (
        {col["name"] for col in inspector.get_columns("context_explanation_entries")}
        if explanation_exists
        else set()
    )
    facts_cols = {col["name"] for col in inspector.get_columns("context_facts")} if facts_exists else set()

    # SQLite does not support plain ALTER TABLE ADD COLUMN with some constructs,
    # but SQLAlchemy's JSON type maps to a TEXT affinity and works with
    # batch_alter_table to avoid reflection issues.
    if bind.dialect.name == "sqlite":
        if explanation_exists and "embedding" not in explanation_cols:
            with op.batch_alter_table("context_explanation_entries") as batch_op:
                batch_op.add_column(
                    sa.Column(
                        "embedding",
                        AsymmetricVector(EMBEDDING_DIMENSIONS),
                        nullable=True,
                    )
                )
        if facts_exists and "embedding" not in facts_cols:
            with op.batch_alter_table("context_facts") as batch_op:
                batch_op.add_column(
                    sa.Column(
                        "embedding",
                        AsymmetricVector(EMBEDDING_DIMENSIONS),
                        nullable=True,
                    )
                )
    else:
        if explanation_exists and "embedding" not in explanation_cols:
            op.add_column(
                "context_explanation_entries",
                sa.Column(
                    "embedding",
                    AsymmetricVector(EMBEDDING_DIMENSIONS),
                    nullable=True,
                ),
            )
        if facts_exists and "embedding" not in facts_cols:
            op.add_column(
                "context_facts",
                sa.Column(
                    "embedding",
                    AsymmetricVector(EMBEDDING_DIMENSIONS),
                    nullable=True,
                ),
            )


def downgrade() -> None:
    """Drop embedding columns when the owning tables/columns exist."""
    bind = op.get_bind()
    inspector = inspect(bind)
    explanation_exists = inspector.has_table("context_explanation_entries")
    facts_exists = inspector.has_table("context_facts")
    explanation_cols = (
        {col["name"] for col in inspector.get_columns("context_explanation_entries")}
        if explanation_exists
        else set()
    )
    facts_cols = {col["name"] for col in inspector.get_columns("context_facts")} if facts_exists else set()

    if bind.dialect.name == "sqlite":
        if explanation_exists and "embedding" in explanation_cols:
            with op.batch_alter_table("context_explanation_entries") as batch_op:
                batch_op.drop_column("embedding")
        if facts_exists and "embedding" in facts_cols:
            with op.batch_alter_table("context_facts") as batch_op:
                batch_op.drop_column("embedding")
    else:
        if explanation_exists and "embedding" in explanation_cols:
            op.drop_column("context_explanation_entries", "embedding")
        if facts_exists and "embedding" in facts_cols:
            op.drop_column("context_facts", "embedding")
