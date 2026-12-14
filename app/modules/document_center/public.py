"""Document Center public contract — the module's cross-module API surface.

Architecture canon (2026-12-10): modules call each other ONLY through declared
``public.py`` surfaces — never through internals. Everything the lane-one slice
(and later Legal Share, the tenant-home projection, or any other module) may
use lives here:

    ensure_first_read(user_id, vault_id)  — idempotent step: make the vault's
        descriptive read exist, extracting from the vault bytes when missing.
    read_summary(user_id, vault_id)       — the read as stored in the user's
        own vault overlays, plus the tenant's confirmation state. None when
        no read exists yet.

Boundary rules enforced here (attack-and-plan V1/V2/V3/V7, 2026-12-10):

- The read is DESCRIPTIVE ONLY: document type, plain summary, dates, amounts,
  party names as written, page/word counts, extracted text. Never issues,
  recommendations, legal references, urgency scores, or deadline countdowns.
  Enforcement is twofold: ``build_descriptive_payload`` constrains what the
  canonical writer produces, and ``filter_descriptive_payload`` constrains
  every READ at this boundary — so legacy overlays written before the
  descriptive-only era (or by non-conforming writers) cannot leak urgency,
  law, or action analysis through ``read_summary``/``ensure_first_read``
  into any consumer, including Legal Share reviewer bundles. Stored overlays
  are tenant-owned vault data and are never mutated by the filter.
  (``DESCRIPTIVE_ALLOWLIST`` + ``DESCRIPTIVE_ENTRY_ALLOWLISTS`` are the
  enforcement points, covered by tests).
- The read lives in the user's vault as a DOCUMENT_EXTRACTION overlay written
  through ``VaultUploadService.mark_processed`` — the existing canonical
  overlay writer. Nothing is written to ``data/intake/documents.json``
  (frozen), no DocumentPipelineIndex row is created, and no extracted content
  touches Postgres/Neon.
- Extraction NEVER reuses the onboarding Pass-1 result: probe evidence
  (2026-12-10) shows it is unreachable even in-process (fresh engine instances
  drop extraction on reload, and onboarding builds throwaway instances).
  First-read re-extracts from the vault bytes with the pure byte-to-text
  primitives in ``app.services.document_intake`` — no engine instantiation,
  no intake records.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.core.utc import utc_now

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Descriptive allow-list (V3) — the ONLY keys a first-read payload may carry.
# Anything outside this list is dropped before the overlay write. Tests assert
# the machine-generated payload never grows beyond it.
# ---------------------------------------------------------------------------

DESCRIPTIVE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "extraction_status",  # always "complete" when the overlay exists
        "document_type",  # machine classification, descriptive label only
        "document_type_confidence",
        "summary",  # DocumentAnalyzer output generated with issues=[] — no urgency copy
        "dates",  # [{date, label, source_text}] — no is_deadline, no days_until
        "amounts",  # [{amount, label, currency, period}]
        "parties",  # [{name, role}] — names as written in the document
        "page_count",
        "word_count",
        "text",  # full extracted text — the user's own vault is the custody boundary
        "extracted_at",
        "extraction_method",
    }
)

# Nested entry shapes inside the allow-listed list keys. The top-level filter
# alone is not enough: legacy overlays (document_intake ExtractionResult,
# documents/process intelligence payloads) carry urgency framing INSIDE the
# entries — is_deadline/days_until on dates, legal annotations on parties —
# so entries are reduced to the same shapes the canonical writer produces.
DESCRIPTIVE_ENTRY_ALLOWLISTS: dict[str, frozenset[str]] = {
    "dates": frozenset({"date", "label", "source_text"}),
    "amounts": frozenset({"amount", "label", "currency", "period"}),
    "parties": frozenset({"name", "role"}),
}


def filter_descriptive_payload(payload: dict | None) -> dict[str, Any]:
    """Reduce a stored DOCUMENT_EXTRACTION payload to the descriptive boundary.

    The overlay store is tenant-owned vault data and is never rewritten here —
    but what Semptify surfaces through the read boundary is one canonical shape
    regardless of which writer (or which era) produced the overlay. Legacy
    overlays can carry urgency scores, law references, action analysis, and
    deadline countdowns; every one of those keys is dropped at this boundary,
    top-level and inside the date/amount/party entries. Scalars pass through
    unchanged — they cannot carry nested fields.
    """
    if not isinstance(payload, dict):
        return {}
    filtered: dict[str, Any] = {}
    for key, value in payload.items():
        if key not in DESCRIPTIVE_ALLOWLIST:
            continue
        entry_keys = DESCRIPTIVE_ENTRY_ALLOWLISTS.get(key)
        if entry_keys is not None and isinstance(value, list):
            filtered[key] = [
                {k: v for k, v in entry.items() if k in entry_keys} if isinstance(entry, dict) else entry
                for entry in value
            ]
        else:
            filtered[key] = value
    return filtered


# In-flight extraction tasks and attempt counts, keyed by vault_id.
# Process-local by design: Render MVP is a single instance, and the worst case
# after a restart is one re-extraction — the overlay existence check keeps the
# step idempotent. The count caps automatic retries so a failed extraction can
# become a terminal state instead of a silent download/extract loop.
MAX_EXTRACTION_ATTEMPTS = 3
_IN_FLIGHT: dict[str, asyncio.Task] = {}
_EXTRACTION_ATTEMPTS: dict[str, int] = {}


def _classifier_type_label(raw_type: str) -> str:
    """Humanize the classifier's document-type vocabulary for display."""
    return raw_type.replace("_", " ").strip().title() or "Document"


def build_descriptive_payload(text: str, filename: str) -> dict[str, Any]:
    """Compose the descriptive read from extracted text.

    Uses only the stateless analysis primitives — never IssueDetector, never
    the intake engine, never key-points (deadline countdowns are urgency
    framing; the raw dates are already here for anyone who needs them).
    """
    from app.services.document_intake import (
        DataExtractor,
        DocumentAnalyzer,
        DocumentClassifier,
    )

    doc_type, confidence = DocumentClassifier.classify(text, filename)
    dates = DataExtractor.extract_dates(text)
    amounts = DataExtractor.extract_amounts(text)
    parties = DataExtractor.extract_parties(text, doc_type)
    # issues=[] is load-bearing: generate_summary appends "CRITICAL issue(s)"
    # urgency copy when issues are passed. The lane-one read is descriptive.
    summary = DocumentAnalyzer.generate_summary(text, doc_type, [])

    payload: dict[str, Any] = {
        "extraction_status": "complete",
        "document_type": doc_type.value if hasattr(doc_type, "value") else str(doc_type),
        "document_type_confidence": round(float(confidence or 0.0), 3),
        "summary": summary,
        "dates": [
            {
                "date": d.date.isoformat() if hasattr(d.date, "isoformat") else str(d.date),
                "label": d.label,
                "source_text": (d.source_text or "")[:200],
            }
            for d in (dates or [])
        ],
        "amounts": [
            {
                "amount": a.amount,
                "label": a.label,
                "currency": getattr(a, "currency", "USD"),
                "period": getattr(a, "period", None),
            }
            for a in (amounts or [])
        ],
        "parties": [{"name": p.name, "role": p.role} for p in (parties or []) if getattr(p, "name", None)],
        "page_count": None,  # filled by caller when known
        "word_count": len(text.split()) if text else 0,
        "text": text,
        "extracted_at": utc_now().isoformat(),
        "extraction_method": "first_read_pass1",
    }
    # Enforcement: nothing outside the allow-list survives, ever.
    return {k: v for k, v in payload.items() if k in DESCRIPTIVE_ALLOWLIST}


async def fetch_vault_overlays(doc, user_id: str) -> list:
    """Fetch unified overlays for a vault document, or [] on any failure.

    Unlike the DC router's legacy helper this does not special-case the local
    provider: the unified overlay manager is provider-agnostic, and the
    lane-one read must be verifiable in local dev exactly as in production.
    """
    try:
        from app.core.auto_refresh import ensure_valid_token
        from app.core.database import get_db_session
        from app.services.storage import get_provider
        from app.services.unified_overlay_manager import get_unified_overlay_manager

        access_token = None
        async with get_db_session() as db:
            _, token_obj, _ = await ensure_valid_token(user_id, db)
            access_token = token_obj.access_token if token_obj else None
        if not access_token:
            return []

        storage = get_provider(doc.storage_provider, access_token=access_token)
        manager = await get_unified_overlay_manager(storage, user_id)
        response = await manager.get_overlays(document_id=doc.safe_filename)
        if response.success:
            return response.overlays
    except Exception as e:  # overlay reads are best-effort everywhere in DC
        logger.debug("first-read overlay fetch failed for doc=%s user=%s: %s", doc.vault_id, user_id, e)
    return []


def extraction_overlay_payload(overlays: list) -> dict | None:
    """Return the first DOCUMENT_EXTRACTION overlay payload in a list, or None."""
    from app.core.overlay_types import OverlayType

    for ov in overlays or []:
        try:
            t = ov.overlay_type.value if hasattr(ov.overlay_type, "value") else str(ov.overlay_type)
        except Exception:
            t = str(getattr(ov, "overlay_type", ""))
        if t == OverlayType.DOCUMENT_EXTRACTION.value:
            payload = getattr(ov, "payload", None)
            if isinstance(payload, dict):
                return payload
    return None


async def _resolve_token(user_id: str) -> str | None:
    from app.core.auto_refresh import ensure_valid_token
    from app.core.database import get_db_session

    try:
        async with get_db_session() as db:
            _, token_obj, _ = await ensure_valid_token(user_id, db)
            return token_obj.access_token if token_obj else None
    except Exception as e:
        logger.debug("first-read token resolution failed for user=%s: %s", user_id, e)
        return None


async def _run_extraction(user_id: str, vault_id: str) -> None:
    """Background step: extract from vault bytes and write the descriptive overlay."""
    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    try:
        doc = await vault_service.get_document(user_id, vault_id)
        if not doc or doc.user_id != user_id:
            return

        access_token = await _resolve_token(user_id)
        content = await vault_service.get_document_content(user_id, vault_id, access_token=access_token)
        if not content:
            logger.warning("first-read: no content for vault_id=%s — extraction abandoned", vault_id)
            return

        from app.services.document_intake import extract_text_from_bytes

        filename = doc.filename or doc.safe_filename or "document"
        mime_type = doc.mime_type or "application/octet-stream"
        text = await extract_text_from_bytes(content, mime_type, filename)

        if not text or not text.strip() or (text.startswith("[") and text.endswith("]")):
            # Bracketed placeholders mean extraction itself failed inside the
            # fallback chain — honest failure, nothing written, retry stays open.
            logger.warning("first-read: extraction produced no usable text for vault_id=%s", vault_id)
            return

        payload = build_descriptive_payload(text, filename)
        payload["page_count"] = getattr(doc, "page_count", None)

        await vault_service.mark_processed(
            owner_user_id=user_id,
            vault_id=vault_id,
            extracted_data=payload,
            access_token=access_token,
            storage_provider=doc.storage_provider,
        )
        logger.info("first-read: descriptive read written for vault_id=%s user=%s", vault_id, user_id)
    except Exception as e:
        logger.warning("first-read extraction failed for vault_id=%s: %s", vault_id, e)
    finally:
        _IN_FLIGHT.pop(vault_id, None)


async def ensure_first_read(user_id: str, vault_id: str) -> dict[str, Any]:
    """Idempotent step: make the descriptive read exist for this document.

    Returns one of:
      {"status": "ready", "read": {...}}        — overlay already exists
      {"status": "pending"}                     — extraction started or running
      {"status": "failed"}                      — attempt cap reached, terminal for polling
      {"status": "error", "error": str}         — ownership/lookup failure
    """
    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    doc = await vault_service.get_document(user_id, vault_id)
    if not doc:
        return {"status": "error", "error": "document_not_found"}
    if doc.user_id != user_id:
        return {"status": "error", "error": "access_denied"}

    overlays = await fetch_vault_overlays(doc, user_id)
    existing = extraction_overlay_payload(overlays)
    if existing is not None:
        return {"status": "ready", "read": filter_descriptive_payload(existing)}

    task = _IN_FLIGHT.get(vault_id)
    if task is not None and not task.done():
        return {"status": "pending"}

    attempts = _EXTRACTION_ATTEMPTS.get(vault_id, 0)
    if attempts >= MAX_EXTRACTION_ATTEMPTS:
        return {
            "status": "failed",
            "attempts": attempts,
            "max_attempts": MAX_EXTRACTION_ATTEMPTS,
        }

    attempts += 1
    _EXTRACTION_ATTEMPTS[vault_id] = attempts
    _IN_FLIGHT[vault_id] = asyncio.create_task(_run_extraction(user_id, vault_id))
    return {"status": "pending", "attempts": attempts, "max_attempts": MAX_EXTRACTION_ATTEMPTS}


def _review_confirmed(doc) -> bool:
    """True when the tenant has confirmed the read ('Looks right')."""
    import json

    try:
        state = json.loads(getattr(doc, "review_state_json", None) or "{}")
    except (json.JSONDecodeError, TypeError):
        state = {}
    return state.get("manual_status") == "verified"


async def read_summary(user_id: str, vault_id: str) -> dict[str, Any] | None:
    """The stored read plus confirmation state — None when no read exists.

    ``confirmed`` is the MD1 gate: Legal Share may include the read in a
    share bundle ONLY when this is True (the tenant tapped "Looks right").
    """
    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    doc = await vault_service.get_document(user_id, vault_id)
    if not doc or doc.user_id != user_id:
        return None

    overlays = await fetch_vault_overlays(doc, user_id)
    payload = extraction_overlay_payload(overlays)
    if payload is None:
        return None

    # Read-time enforcement: the stored overlay is the tenant's own vault data
    # and is never mutated, but legacy payloads can carry urgency/law/action
    # intelligence. Nothing outside the descriptive shape crosses this boundary,
    # whatever writer or era produced the overlay.
    read = filter_descriptive_payload(payload)

    return {
        "vault_id": vault_id,
        "read": read,
        "document_type_label": _classifier_type_label(str(read.get("document_type") or "document")),
        "confirmed": _review_confirmed(doc),
    }
