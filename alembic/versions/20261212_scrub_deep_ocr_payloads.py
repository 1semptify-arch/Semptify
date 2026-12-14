"""Scrub Deep OCR tenant analysis payloads from document_pipeline_index.

Revision ID: 20261212_scrub_deep_ocr_payload
Revises: 20261110_voice_post_flags
Create Date: 2026-12-12

DESTRUCTIVE DATA CLEANUP — PREPARED, NEVER RUN BY THE IMPLEMENTING AGENT.

Deep OCR Pass 2 output belongs in the tenant's own vault overlay, or only in
transient job memory when no overlay can be written. It must not persist in
Semptify's server-side database. This migration rewrites legacy Deep OCR rows
in ``document_pipeline_index.payload_json`` down to the one operational link
Document Center still needs: ``{"vault_id": "..."}``. Rows without a vault
link become ``{}``. Status remains in the first-class ``deep_ocr_status``
column and timing remains in ``updated_at``.

The cleanup is deliberately scoped to Deep OCR rows, identified by either a
non-pending ``deep_ocr_status`` or legacy Deep OCR payload keys
(``vault_id``, ``queued_at``, ``urgency``, ``pass2_results``, ``pass2_error``,
``overlay_id``, ``completed_at``, or ``reprocess_requested_at``). It does not
attempt to reinterpret the separate legacy DocumentPipeline serialization;
that writer is covered by the zero-possession document-pipeline teardown.
Malformed JSON on a row with a non-pending Deep OCR status is treated as
potentially sensitive and scrubbed rather than inspected further.

Sequencing note: the unmerged vault-manifest teardown migration currently has
the same parent revision. If both branches land independently, add the normal
Alembic merge revision rather than rewriting either migration.

Downgrade is a no-op: deleted tenant analysis content is unrecoverable by design.
"""
import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261212_scrub_deep_ocr_payload"
down_revision: str | Sequence[str] | None = "20261110_voice_post_flags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_DEEP_OCR_MARKER_KEYS = frozenset(
    {
        "vault_id",
        "queued_at",
        "urgency",
        "pass2_results",
        "pass2_error",
        "overlay_id",
        "completed_at",
        "reprocess_requested_at",
    }
)
_DEEP_OCR_ACTIVE_STATUSES = frozenset({"processing", "complete", "failed", "needs_reprocess"})


def _scrubbed_payload(payload: dict) -> dict:
    vault_id = payload.get("vault_id")
    if isinstance(vault_id, str) and vault_id:
        return {"vault_id": vault_id}
    return {}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table("document_pipeline_index"):
        return

    rows = bind.execute(
        sa.text("SELECT id, payload_json, deep_ocr_status FROM document_pipeline_index")
    ).yield_per(500)

    updates: list[tuple[object, str]] = []
    for row_id, payload_text, deep_ocr_status in rows:
        payload = None
        if payload_text:
            try:
                parsed = json.loads(payload_text)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                payload = parsed

        has_deep_ocr_keys = bool(payload is not None and _DEEP_OCR_MARKER_KEYS.intersection(payload))
        has_deep_ocr_status = deep_ocr_status in _DEEP_OCR_ACTIVE_STATUSES
        if not has_deep_ocr_keys and not has_deep_ocr_status:
            continue

        scrubbed = _scrubbed_payload(payload or {})
        if payload != scrubbed:
            updates.append((row_id, json.dumps(scrubbed, separators=(",", ":"))))

    for row_id, scrubbed_json in updates:
        bind.execute(
            sa.text("UPDATE document_pipeline_index SET payload_json = :payload_json WHERE id = :row_id"),
            {"payload_json": scrubbed_json, "row_id": row_id},
        )


def downgrade() -> None:
    """No downgrade: removed tenant analysis content must not be restorable."""
    pass
