"""Document Center API — DC-specific endpoints for the 3-pane viewer.

Lifecycle: stable (all roles).

Endpoints
---------
GET  /api/dc/list                          — vault docs with overlay status for left pane
GET  /api/dc/document/{vault_id}/overlays  — real overlay progress from UnifiedOverlayManager
GET  /api/dc/document/{vault_id}/view      — inline file stream for viewer iframe
GET  /api/dc/document/{vault_id}/word-boxes — OCR word-level bounding boxes for on-image highlights
GET  /api/dc/document/{vault_id}/review-state — persisted field confirmations + manual status
POST /api/dc/document/{vault_id}/review-state — save field confirmations + manual status
POST /api/dc/document/{vault_id}/share     — create a real share link for this document
GET  /api/dc/document/{vault_id}/shares    — list shares for this document
GET  /api/dc/shared/{share_token}          — metadata for a shared document
GET  /api/dc/shared/{share_token}/content  — view/download a shared document
GET  /api/dc/unlocks                       — feature unlock thresholds across all docs
POST /api/dc/document/{vault_id}/type      — set/correct document type from viewer dropdown

Overlay Integration (2026-06-29):
  The DC right panel reads REAL overlays from UnifiedOverlayManager.get_overlays()
  in the user's cloud storage. No extracted content is read from PostgreSQL.
  Pipeline status flags (pending/processing/complete/failed/needs_reprocess) are
  read from the `DocumentPipelineIndex` so the frontend can show honest, calm
  messages instead of a silent "processing_incomplete" dead end.

Review State (2026-07-25):
  Field confirm/correct state and a manual verification status are persisted in
  `VaultIndexDB.review_state_json` so the verification checklist survives reloads
  and the "Verified"/"Mismatched" filters are meaningful.

Sharing (2026-07-25):
  The Share verb creates a DOCUMENT_SHARE overlay in the owner's cloud vault
  with a token and scope (app.services.document_share_store). Shared access is
  gated by that owner-scoped token and requires an authenticated recipient.
"""

import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.core.auto_refresh import ensure_valid_token
from app.core.context_envelope import (
    ObjectEnvelope,
    ObjectType,
    Pillar,
    Provenance,
    TemporalValidity,
    Who,
)
from app.core.cookie_auth import verify_user_id
from app.core.database import get_db_session
from app.core.event_bus import EventType, event_bus
from app.core.overlay_types import OverlayType
from app.core.user_id import COOKIE_USER_ID
from app.core.utc import utc_now
from app.modules.context_engine.retrieval import retrieve_explanations, select_tapered_variant

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Document Center"])

ALLOWED_DOCUMENT_TYPES: frozenset[str] = frozenset(
    {
        "lease",
        "notice_to_vacate",
        "repair_request",
        "rent_receipt",
        "move_in_inspection",
        "court_summons",
        "correspondence",
        "other",
    }
)

# Locked verification-state vocabulary — mirrors the vault.db
# `documents.verification_state` CHECK constraint (schema handoff). Every DC
# badge and /list response emits exactly these four values.
VERIFICATION_STATES: frozenset[str] = frozenset(
    {"unverified", "in_review", "verified", "mismatched"}
)

# Legacy Postgres `review_state_json.manual_status` values predate the locked
# vocabulary — normalize them on read and accept them on write.
_LEGACY_VERIFICATION_STATE = {"new": "unverified", "review": "in_review"}


def _normalize_verification_state(status: str | None) -> str | None:
    """Map legacy DC status vocabulary onto the locked vault.db states."""
    if status is None:
        return None
    return _LEGACY_VERIFICATION_STATE.get(status, status)

# Mapping from document type to the contextual-explanation envelope used by
# "What does this mean?". Pillar is chosen so it matches the right Layer 1
# explanation entries (record-keeping, legal facts, next steps, or safety).
_DOCUMENT_TYPE_EXPLANATION: dict[str, dict[str, Any]] = {
    "notice_to_vacate": {
        "pillar": Pillar.GOVERN,
        "subject_tags": ["eviction", "notice", "document", "evidence"],
        "why": "Explain an eviction-related notice and point the tenant toward help.",
    },
    "court_summons": {
        "pillar": Pillar.GOVERN,
        "subject_tags": ["eviction", "court", "summons", "document", "evidence"],
        "why": "Explain a court summons and prompt the tenant to seek legal help.",
    },
    "repair_request": {
        "pillar": Pillar.ACT,
        "subject_tags": ["repair", "document", "evidence"],
        "why": "Explain a repair request document and the next steps the tenant can take.",
    },
    "rent_receipt": {
        "pillar": Pillar.KNOW,
        "subject_tags": ["rent", "payment", "document", "evidence"],
        "why": "Explain a rent or payment receipt.",
    },
    "lease": {
        "pillar": Pillar.KNOW,
        "subject_tags": ["lease", "document", "evidence"],
        "why": "Explain a lease document and its key terms.",
    },
    "move_in_inspection": {
        "pillar": Pillar.KNOW,
        "subject_tags": ["deposit", "inspection", "document", "evidence"],
        "why": "Explain a move-in or move-out inspection document.",
    },
    "correspondence": {
        "pillar": Pillar.RECORD,
        "subject_tags": ["evidence", "document", "communication"],
        "why": "Explain a piece of correspondence in the tenant's record.",
    },
    "other": {
        "pillar": Pillar.RECORD,
        "subject_tags": ["evidence", "document"],
        "why": "Explain a document in the tenant's record.",
    },
}


def _explanation_envelope(vault_id: str, document_type: str) -> ObjectEnvelope:
    """Build the Object Envelope for the Document Center Meaning tab."""
    mapping = _DOCUMENT_TYPE_EXPLANATION.get(document_type, _DOCUMENT_TYPE_EXPLANATION["other"])
    return ObjectEnvelope(
        object_id=f"document_center:document_explain:{vault_id}",
        object_type=ObjectType.PAGE_ZONE,
        pillar=mapping["pillar"],
        who=Who.TENANT,
        why=mapping["why"],
        provenance=Provenance.SYSTEM_COMPUTED,
        temporal_validity=TemporalValidity.EVENT_TRIGGERED,
        subject_tags=list(mapping["subject_tags"]),
    )


def _auth(request: Request) -> str | None:
    """Return verified user_id from cookie, or None if unauthenticated."""
    cookie_value = request.cookies.get(COOKIE_USER_ID)
    if not cookie_value:
        return None
    return verify_user_id(cookie_value)


# ===========================================================================
# Real Overlay Fetch — reads from UnifiedOverlayManager (cloud storage)
# ===========================================================================


async def _fetch_real_overlays(doc, user_id: str) -> list:
    """Fetch real overlays for a document from UnifiedOverlayManager.

    Overlays are keyed by document_id = doc.safe_filename (set at upload time
    in vault_upload_service.py:502). Returns a list of UnifiedOverlay objects,
    or empty list on any failure (cloud unavailable, no overlays, etc.).
    """
    if doc.storage_provider == "local":
        return []  # local storage has no overlay system

    try:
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
        return []
    except Exception as e:
        logger.debug("Real overlay fetch failed for doc=%s user=%s: %s", doc.vault_id, user_id, e)
        return []


async def _get_pipeline_row(user_id: str, vault_id: str):
    """Return the `DocumentPipelineIndex` row for a vault document, or None.

    Scans the user's `DocumentPipelineIndex` rows and matches the `vault_id`
    stored in `payload_json`. This is a status-flag lookup only — no extracted
    content is read from the database.
    """
    try:
        from sqlalchemy import select

        from app.core.database import get_db_session
        from app.models.models import DocumentPipelineIndex

        async with get_db_session() as db:
            result = await db.execute(
                select(DocumentPipelineIndex).where(DocumentPipelineIndex.user_id == user_id)  # type: ignore[arg-type]
            )
            rows = result.scalars().all()
            for row in rows:
                try:
                    payload = json.loads(row.payload_json or "{}")
                except (json.JSONDecodeError, TypeError) as e:
                    logger.debug("Skipping malformed payload_json for pipeline row: %s", e)
                    continue
                if payload.get("vault_id") == vault_id:
                    return row
    except Exception as e:
        logger.debug("Pipeline row lookup failed for vault_id=%s: %s", vault_id, e)

    return None


async def _get_pipeline_status(user_id: str, vault_id: str) -> dict:
    """Return the Deep OCR pipeline status and any recorded error for a vault doc."""
    row = await _get_pipeline_row(user_id, vault_id)
    if row is None:
        return {"status": "pending", "error": None}

    try:
        payload = json.loads(row.payload_json or "{}")
    except Exception:
        payload = {}
    return {"status": row.deep_ocr_status, "error": payload.get("pass2_error")}


def _status_message(status: str, error: str | None = None) -> str:
    """Return a calm, human-readable message for each Deep OCR status."""
    messages = {
        "pending": "Document is queued for Deep OCR processing.",
        "processing": "Deep OCR is still processing this document. Check back shortly.",
        "complete": "Deep OCR processing is complete.",
        "failed": (
            "Deep OCR processing failed. The document is safe in your vault, "
            "but extracted highlights and dates are not ready yet."
        ),
        "needs_reprocess": "This document needs to be reprocessed to finish Deep OCR.",
    }
    return messages.get(status, "Document processing status is unknown.")


def _build_overlay_progress(
    doc,
    real_overlays: list | None = None,
    pipeline_status: dict | None = None,
) -> dict:
    """Build overlay progress items for the DC right panel.

    Reads REAL overlays from the user's cloud. When no real overlays exist yet,
    returns an honest status message derived from the pipeline's
    `deep_ocr_status` (pending/processing/complete/failed/needs_reprocess)
    instead of a generic "processing_incomplete" dead end.
    """
    status = (pipeline_status or {}).get("status", "pending")
    error = (pipeline_status or {}).get("error")

    if real_overlays:
        result = _build_progress_from_real(doc, real_overlays)
        result["status"] = "complete"
        result["message"] = _status_message("complete", error)
        return result

    message = _status_message(status, error)
    detail = error if status == "failed" and error else None

    return {
        "status": status,
        "message": message,
        "detail": detail,
        "has_data": False,
        "overall_pct": 0,
        "overlays": [],
        "overlay_count": 0,
        "overlay_source": "pipeline",
    }


def _build_progress_from_real(doc, real_overlays: list) -> dict:
    """Map real UnifiedOverlay objects to the DC's 6 progress items.

    Reads ONLY from real overlay payloads in the user's cloud. No DB extracted
    content is used as fallback. If an overlay type is missing, that progress
    item shows as incomplete.
    """
    by_type: dict = {}
    for ov in real_overlays:
        try:
            t = ov.overlay_type.value if hasattr(ov.overlay_type, "value") else str(ov.overlay_type)
        except Exception:
            t = str(ov.overlay_type)
        by_type.setdefault(t, []).append(ov)

    items: list[dict] = []

    # 1. Certified Upload
    manifest_ovs = by_type.get(OverlayType.VAULT_UPLOAD_MANIFEST.value, [])
    certified = doc.registry_id is not None or bool(manifest_ovs)
    cert_detail = doc.registry_id or (manifest_ovs[0].overlay_id if manifest_ovs else None)
    items.append(
        {
            "name": "Certified Upload",
            "overlay_type": "upload_notarization",
            "icon": "●" if certified else "○",
            "pct": 100 if certified else 0,
            "goal": "Document stored with tamper-proof certificate",
            "detail": cert_detail,
            "items": [cert_detail] if cert_detail else [],
        }
    )

    # 2. Document Type
    class_ovs = by_type.get(OverlayType.DOCUMENT_CLASSIFICATION.value, [])
    typed = bool(class_ovs) or bool(doc.document_type and doc.document_type != "document")
    type_label = None
    if class_ovs:
        payload = class_ovs[0].payload or {}
        type_label = (
            payload.get("document_type", "").replace("_", " ").title() if payload.get("document_type") else None
        )
    if not type_label and doc.document_type and doc.document_type != "document":
        type_label = doc.document_type.replace("_", " ").title()
    items.append(
        {
            "name": "Document Type",
            "overlay_type": "document_classification",
            "icon": "●" if typed else "○",
            "pct": 100 if typed else 0,
            "goal": "Document type identified and confirmed",
            "detail": type_label,
            "items": [type_label] if type_label else [],
        }
    )

    # 3. Text Extraction
    extraction_ovs = by_type.get(OverlayType.DOCUMENT_EXTRACTION.value, [])
    raw_text = ""
    if extraction_ovs:
        for ov in extraction_ovs:
            payload = ov.payload or {}
            raw_text = str(payload.get("text") or payload.get("ocr_text") or payload.get("summary") or "")
            if raw_text:
                break
    has_text = bool(raw_text)
    ocr_pct = 100 if has_text else 0
    text_excerpt = (raw_text[:200] + "…") if len(raw_text) > 200 else raw_text
    items.append(
        {
            "name": "Text Extraction",
            "overlay_type": "ocr_result",
            "icon": "●" if ocr_pct == 100 else ("◆" if ocr_pct else "○"),
            "pct": ocr_pct,
            "goal": "All text extracted from the document",
            "detail": f"{len(raw_text):,} chars" if has_text else None,
            "items": [text_excerpt] if has_text else [],
        }
    )

    # 4. Dates
    dates: list = []
    if extraction_ovs:
        for ov in extraction_ovs:
            payload = ov.payload or {}
            d = payload.get("dates") or []
            if d:
                dates = d
                break
    if not dates:
        timeline_ovs = by_type.get(OverlayType.TIMELINE_EXTRACTION.value, [])
        for ov in timeline_ovs:
            payload = ov.payload or {}
            d = payload.get("dates") or payload.get("events") or []
            if d:
                dates = d
                break
    n_dates = len(dates)
    dates_pct = min(100, n_dates * 33) if n_dates else 0
    items.append(
        {
            "name": "Dates",
            "overlay_type": "key_date_extraction",
            "icon": "●" if n_dates >= 2 else ("◆" if n_dates else "○"),
            "pct": dates_pct,
            "goal": "Key dates identified (lease start, end, notice deadlines, etc.)",
            "detail": f"{n_dates} found" if n_dates else None,
            "items": [str(d) for d in dates[:10]],
        }
    )

    # 5. Parties
    party_ovs = by_type.get(OverlayType.PARTY_EXTRACTION.value, [])
    parties: list = []
    if party_ovs:
        for ov in party_ovs:
            payload = ov.payload or {}
            p = payload.get("parties") or []
            if p:
                parties = p
                break
    if not parties:
        parties = []
    n_parties = len(parties)
    parties_pct = min(100, n_parties * 50) if n_parties else 0
    items.append(
        {
            "name": "Parties",
            "overlay_type": "party_extraction",
            "icon": "●" if n_parties >= 2 else ("◆" if n_parties else "○"),
            "pct": parties_pct,
            "goal": "All parties identified (landlord, tenant, attorney)",
            "detail": f"{n_parties} found" if n_parties else None,
            "items": [str(p) for p in parties[:10]],
        }
    )

    # 6. Amounts
    amounts: list = []
    if extraction_ovs:
        for ov in extraction_ovs:
            payload = ov.payload or {}
            a = payload.get("amounts") or []
            if a:
                amounts = a
                break
    if not amounts:
        amounts = []
    n_amounts = len(amounts)
    items.append(
        {
            "name": "Amounts",
            "overlay_type": "amount_extraction",
            "icon": "●" if n_amounts else "○",
            "pct": 100 if n_amounts else 0,
            "goal": "Rent, deposit, and fee amounts confirmed",
            "detail": f"{n_amounts} found" if n_amounts else None,
            "items": [str(a) for a in amounts[:10]],
        }
    )

    overall_pct = sum(it["pct"] for it in items) // len(items) if items else 0
    has_data = certified or bool(real_overlays)

    return {
        "has_data": has_data,
        "overall_pct": overall_pct,
        "overlays": items,
        "overlay_count": len(real_overlays),
        "overlay_source": "real",
    }


@router.get("/document-types")
async def dc_get_document_types(request: Request) -> JSONResponse:
    """Return all document type definitions with required field checklists.

    SSOT lives in app/core/document_types.py. Frontend uses this to render
    type-specific verification checklists in the right pane.
    """
    from app.core.document_types import get_all_document_types

    return JSONResponse({"types": get_all_document_types()})


@router.get("/list")
async def dc_list_documents(request: Request) -> JSONResponse:
    """List the tenant's vault documents for the DC rail.

    ``documents`` — the filed list — contains only docs whose required
    fields have been answered (F1.4): when the tenant's vault.db is
    reachable, its ``documents`` index is canonical and a row's
    ``verification_state`` leaves ``unverified`` only inside intake
    ``finalize()``, which refuses while any proposed field is unanswered.
    ``pending_documents`` holds everything else — indexed-but-unanswered
    docs and stored files ingest has not registered — so an unfinished
    document is never a dead end; selecting it resumes intake.

    ``processed_document_count`` comes straight from ``vault_meta`` (F1.5) —
    the unlock note reads the stored counter instead of a per-render
    COUNT(*) scan. When vault.db is unavailable the counter falls back to
    the Postgres ``processed`` mirror written at finalize.

    Each item: id, filename, uploaded_at, document_type, overlay_count
    (null — real count requires per-doc cloud fetch via
    /api/dc/document/{vault_id}/overlays), verification_state (locked
    4-state vocabulary).
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    vault_docs: list = []
    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        vault_docs = await vault_service.get_user_documents(user_id)
    except Exception as vault_err:
        logger.warning("DC list: vault fetch failed for user=%s: %s", user_id, vault_err)

    index_result = await _vault_doc_index(user_id)

    filed: list[dict] = []
    pending: list[dict] = []
    seen_ids: set[str] = set()
    for doc in vault_docs:
        seen_ids.add(doc.vault_id)
        item = _list_item_for_doc(doc, index_result)
        (pending if item["verification_state"] == "unverified" else filed).append(item)

    # Index rows with no Postgres file record — still canonical documents.
    if index_result is not None:
        for vault_id, row in index_result[0].items():
            if vault_id in seen_ids:
                continue
            item = _list_item_for_row(vault_id, row)
            (pending if row["verification_state"] == "unverified" else filed).append(item)

    if index_result is not None:
        processed_count = index_result[1]
    else:
        processed_count = sum(1 for d in vault_docs if getattr(d, "processed", False))

    return JSONResponse(
        {
            "documents": filed,
            "pending_documents": pending,
            "processed_document_count": processed_count,
            "total": len(filed) + len(pending),
            "generated_at": utc_now().isoformat(),
        }
    )


def _review_state_for_doc(doc) -> dict:
    """Return the parsed Document Center review state for a vault document."""
    try:
        return json.loads(doc.review_state_json or "{}")
    except Exception:
        return {}


def _verification_status_for_doc(doc) -> str:
    """Return the effective DC verification state for a vault document.

    Emits the locked vault.db vocabulary (``unverified``/``in_review``/
    ``verified``/``mismatched``). A manually-set status in
    `review_state_json` takes precedence; otherwise fall back to the
    document's registry/processing flags (legacy derivation — used only
    when the tenant's vault.db index is unavailable).
    """
    review_state = _review_state_for_doc(doc)
    manual_status = _normalize_verification_state(review_state.get("manual_status"))
    if manual_status in VERIFICATION_STATES:
        return manual_status
    if doc.registry_id:
        return "verified"
    if doc.processed:
        return "in_review"
    return "unverified"


async def _vault_doc_index(user_id: str) -> tuple[dict[str, dict], int] | None:
    """Read the tenant's vault.db document index + processed counter.

    Returns ``(documents_by_id, processed_document_count)`` when the tenant's
    vault.db is reachable, or ``None`` when it isn't (local storage,
    unprovisioned vault, missing token, read failure). ``documents`` is the
    Document Center's canonical index per the schema handoff — only the
    intake pipeline writes it, so a row exists only for documents that have
    entered the confirm loop.
    """
    try:
        from app.core.user_context import build_context_for_user_id
        from app.sdk.vault import VaultDbError, read_remote
        from app.services.storage import get_provider

        user = await build_context_for_user_id(user_id)
        if user is None or user.provider.value == "local":
            return None
        storage = get_provider(user.provider.value, access_token=user.access_token)

        def work(conn):
            conn.row_factory = lambda cur, row: {
                col[0]: row[i] for i, col in enumerate(cur.description)
            }
            docs = {
                r["id"]: r
                for r in conn.execute(
                    "SELECT id, name, doc_type, verification_state,"
                    " uploaded_at, has_text_layer FROM documents"
                ).fetchall()
            }
            meta = conn.execute(
                "SELECT value FROM vault_meta WHERE key = 'processed_document_count'"
            ).fetchone()
            count = int(meta["value"]) if meta and meta["value"] else 0
            return docs, count

        try:
            return await read_remote(storage, work, default=None)
        except VaultDbError as e:
            logger.warning("DC list: vault.db read failed for user=%s: %s", user_id, e)
            return None
    except Exception as e:
        logger.debug("DC list: vault.db unavailable for user=%s: %s", user_id, e)
        return None


def _list_item_for_doc(doc, index_result) -> dict:
    """Build one rail item for a Postgres-indexed vault file.

    State precedence: the tenant's explicit manual_status > the vault.db
    `documents` row (canonical index) > legacy Postgres derivation when the
    index is unavailable > ``unverified`` when the index is live but ingest
    has not registered the file (uploaded, never through the confirm loop).
    """
    index = index_result[0] if index_result is not None else None
    row = index.get(doc.vault_id) if index else None

    manual = _normalize_verification_state(_review_state_for_doc(doc).get("manual_status"))
    if manual in VERIFICATION_STATES:
        state = manual
    elif row is not None:
        state = row["verification_state"]
    elif index is not None:
        state = "unverified"
    else:
        state = _verification_status_for_doc(doc)

    uploaded_raw = doc.uploaded_at
    if isinstance(uploaded_raw, str):
        uploaded_str = uploaded_raw
    elif hasattr(uploaded_raw, "isoformat"):
        uploaded_str = uploaded_raw.isoformat()
    else:
        uploaded_str = str(uploaded_raw)

    return {
        "id": doc.vault_id,
        "filename": doc.filename,
        "uploaded_at": uploaded_str,
        "document_type": (row["doc_type"] if row else None) or doc.document_type or "",
        "overlay_count": None,
        "verification_state": state,
    }


def _list_item_for_row(vault_id: str, row: dict) -> dict:
    """Build one rail item for a vault.db row with no Postgres file record.

    Rare integrity gap (index row survives a deleted vault-index entry) —
    the document is still listed rather than hidden; the viewer already
    reports an unreadable file honestly if it is selected.
    """
    return {
        "id": vault_id,
        "filename": row["name"],
        "uploaded_at": row["uploaded_at"],
        "document_type": row["doc_type"] or "",
        "overlay_count": None,
        "verification_state": row["verification_state"],
        "has_text_layer": bool(row["has_text_layer"]),
        "index_only": True,
    }


def _compute_unlocks(docs: list) -> list[dict]:
    """Compute unlock states for DC feature modules from all user documents.

    Uses ONLY DB index flags (processed, registry_id, document_type) — never reads
    extracted user content from the database. This is compliant with the stateless
    mandate: no user data is read from our PostgreSQL to compute unlocks.

    Rules:
    - Timeline:        1 doc with processed=True and document_type set
    - Journal:         2+ docs with processed=True
    - Contact Manager: any doc with processed=True and document_type set
    - Case Builder:    3+ docs with processed=True and registry_id set
    """
    processed_docs = sum(1 for d in docs if d.processed)
    typed_docs = sum(1 for d in docs if d.processed and d.document_type and d.document_type != "document")
    certified_docs = sum(1 for d in docs if d.processed and d.registry_id)

    return [
        {
            "name": "Timeline",
            "icon": "●",
            "threshold": "1 processed doc with type identified",
            "unlocked": typed_docs >= 1,
            "progress": f"{typed_docs}/1 docs meet threshold",
        },
        {
            "name": "Journal",
            "icon": "●",
            "threshold": "2+ processed docs",
            "unlocked": processed_docs >= 2,
            "progress": f"{processed_docs}/2 docs meet threshold",
        },
        {
            "name": "Contact Manager",
            "icon": "●",
            "threshold": "1 processed doc with type identified",
            "unlocked": typed_docs >= 1,
            "progress": f"{typed_docs}/1 docs meet threshold",
        },
        {
            "name": "Case Builder",
            "icon": "●",
            "threshold": "3+ processed docs with certificate",
            "unlocked": certified_docs >= 3,
            "progress": f"{certified_docs}/3 docs meet threshold",
        },
    ]


@router.get("/unlocks")
async def dc_get_unlocks(request: Request) -> JSONResponse:
    """Compute unlock states for DC feature modules across all user documents.

    Uses ONLY DB index flags (processed, registry_id, document_type) — no cloud I/O,
    no extracted content reads. See _compute_unlocks for threshold rules.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        docs = await vault_service.get_user_documents(user_id)
        unlocks = _compute_unlocks(docs)
        return JSONResponse(
            {
                "unlocks": unlocks,
                "doc_count": len(docs),
                "generated_at": utc_now().isoformat(),
            }
        )
    except Exception as e:
        logger.error("DC unlocks error user=%s: %s", user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "unlocks_failed", "detail": str(e)})


@router.get("/document/{vault_id}/overlays")
async def dc_get_overlays(vault_id: str, request: Request) -> JSONResponse:
    """Get overlay progress data for the DC right panel.

    Reads REAL overlays from UnifiedOverlayManager in the user's cloud storage.
    No DB fallback. If no overlays exist or cloud is unavailable, returns
    status='processing_incomplete' — the frontend shows a 'try again' message.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()

        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        pipeline_status = await _get_pipeline_status(user_id, vault_id)
        real_overlays = await _fetch_real_overlays(doc, user_id)
        result = _build_overlay_progress(doc, real_overlays, pipeline_status)
        result["vault_id"] = vault_id
        result["generated_at"] = utc_now().isoformat()
        return JSONResponse(result)

    except Exception as e:
        logger.error("DC overlays error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "overlays_failed", "detail": str(e)})


@router.post("/document/{vault_id}/reprocess")
async def dc_reprocess_deep_ocr(vault_id: str, request: Request) -> JSONResponse:
    """Re-queue a document for Deep OCR Pass 2 without touching Vault or Light Intake.

    Resets `deep_ocr_status` to `pending` and submits a new `deep_ocr` job. The
    vault record and Pass 1 extraction are left unchanged. Allowed from
    `complete`, `failed`, or `needs_reprocess`; blocked when already `pending`
    or `processing`.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()

        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        row = await _get_pipeline_row(user_id, vault_id)
        if row is None:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "pipeline_record_not_found",
                    "message": "This document has not been queued for Deep OCR.",
                },
            )

        from app.models.models import DeepOCRStatus

        if row.deep_ocr_status in (
            DeepOCRStatus.PENDING.value,
            DeepOCRStatus.PROCESSING.value,
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "status": row.deep_ocr_status,
                    "message": f"Deep OCR is already {row.deep_ocr_status}.",
                },
            )

        from app.core.database import get_db_session

        async with get_db_session() as db:
            row = await db.merge(row)
            row.deep_ocr_status = DeepOCRStatus.PENDING.value
            try:
                payload = json.loads(row.payload_json or "{}")
            except Exception:
                payload = {}
            payload["reprocess_requested_at"] = utc_now().isoformat()
            payload.pop("overlay_id", None)
            payload.pop("pass2_results", None)
            payload.pop("pass2_error", None)
            row.payload_json = json.dumps(payload)
            row.updated_at = utc_now()
            await db.commit()

        from app.core.job_processor import JobPriority, submit_deep_ocr_job

        job_id = submit_deep_ocr_job(
            doc_id=row.doc_id,
            user_id=user_id,
            vault_id=vault_id,
            priority=JobPriority.HIGH,
        )

        return JSONResponse(
            {
                "status": "queued",
                "deep_ocr_status": DeepOCRStatus.PENDING.value,
                "job_id": job_id,
                "vault_id": vault_id,
                "requested_at": utc_now().isoformat(),
            }
        )

    except Exception as e:
        logger.error("DC reprocess error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "reprocess_failed", "detail": str(e)})


@router.get("/document/{vault_id}/view")
async def dc_view_document(vault_id: str, request: Request):
    """Stream a vault document inline for the DC viewer iframe.

    Returns file bytes with Content-Disposition: inline so the browser
    renders it directly (built-in PDF viewer, image renderer, etc.).
    Uses cookie auth — the iframe is same-origin so cookies are sent automatically.
    """

    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()

        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        access_token: str | None = None
        if doc.storage_provider != "local":
            async with get_db_session() as db:
                _, token_obj, _ = await ensure_valid_token(user_id, db)
                access_token = token_obj.access_token if token_obj else None
            if not access_token:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "storage_unavailable",
                        "detail": "No valid storage token — please reconnect your vault storage.",
                    },
                )

        content = await vault_service.get_document_content(vault_id, access_token)
        if not content:
            return JSONResponse(status_code=404, content={"error": "document_content_unavailable"})

        mime = doc.mime_type or "application/octet-stream"
        safe_name = doc.filename.replace('"', "").replace("\\", "")

        return Response(
            content=content,
            media_type=mime,
            headers={
                "Content-Disposition": f'inline; filename="{safe_name}"',
                "Cache-Control": "private, max-age=3600",
                "X-DC-Vault-Id": vault_id,
            },
        )
    except Exception as e:
        logger.error("DC view error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "view_failed", "detail": str(e)})


@router.get("/document/{vault_id}/word-boxes")
async def dc_get_word_boxes(vault_id: str, request: Request) -> JSONResponse:
    """Return OCR word-level bounding boxes for on-image field highlights.

    Runs OCR on the document content (if not already cached) and returns
    per-word bounding boxes with text, position, confidence, and page number.
    The document viewer renders these as transparent highlight rectangles
    overlaid on the document image.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.ocr_service import extract_text_from_file
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        access_token: str | None = None
        if doc.storage_provider != "local":
            async with get_db_session() as db:
                _, token_obj, _ = await ensure_valid_token(user_id, db)
                access_token = token_obj.access_token if token_obj else None
            if not access_token:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "storage_unavailable",
                        "detail": "No valid storage token — please reconnect your vault storage.",
                    },
                )

        content = await vault_service.get_document_content(vault_id, access_token)
        if not content:
            return JSONResponse(status_code=404, content={"error": "document_content_unavailable"})

        # Only run word-box OCR on image-type documents
        image_types = {"image/jpeg", "image/png", "image/tiff", "image/bmp", "image/gif", "image/heic"}
        is_pdf = (doc.mime_type or "").endswith("pdf")
        is_image = (doc.mime_type or "") in image_types

        if not is_pdf and not is_image:
            return JSONResponse(
                status_code=200,
                content={
                    "word_boxes": [],
                    "method": "skipped",
                    "reason": "word_boxes only available for images and scanned PDFs",
                },
            )

        result = await extract_text_from_file(
            file_bytes=content,
            filename=doc.filename or "document",
        )

        return JSONResponse(
            status_code=200,
            content={
                "word_boxes": [wb.to_dict() for wb in result.word_boxes],
                "method": result.method,
                "pages": result.pages,
                "confidence": round(result.confidence, 3),
                "success": result.success,
            },
        )
    except Exception as e:
        logger.error("DC word-boxes error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "word_boxes_failed", "detail": str(e)})


@router.get("/document/{vault_id}/explain")
async def dc_explain_document(vault_id: str, request: Request) -> JSONResponse:
    """Return the plain-English 'What does this mean?' explanation for a doc.

    Flagship Phase B: surfaces DocumentIntelligenceService output on the DC
    page. Reads the cached intelligence_result from the pipeline index when
    present; otherwise runs the analysis if the doc has extracted text.

    404 — no pipeline row (never processed / not the user's doc)
    422 — processed but no extracted text yet (needs Process first)
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    row = await _get_pipeline_row(user_id, vault_id)
    if row is None:
        return JSONResponse(
            status_code=404,
            content={
                "error": "not_processed",
                "message": "This document hasn't been processed yet. Run Process first, then its explanation will appear here.",
            },
        )

    try:
        payload = json.loads(row.payload_json or "{}")
    except (json.JSONDecodeError, TypeError):
        payload = {}

    result = payload.get("intelligence_result")
    if not result:
        from app.services.document_pipeline import get_document_pipeline

        pipeline = get_document_pipeline()
        result = await pipeline.get_intelligence(row.doc_id)

    if not result:
        return JSONResponse(
            status_code=422,
            content={
                "error": "no_text",
                "message": "No text has been extracted from this document yet — run Process, then try again.",
            },
        )

    understanding = result.get("understanding", {})
    document_type = result.get("classification", {}).get("document_type") or "other"

    # IO expansion (ADR-0008): record exposure per document type so
    # the Meaning tab can taper guidance as the tenant gains familiarity.
    tally_key = f"document_center:document_explain:{document_type}"
    intensity_level: int = 0
    exposure_count = 0
    experience_token = None
    saved_to_cloud = False
    try:
        from app.modules.ui_composer.tapering import (
            load_and_record_exposure,
            set_experience_token_cookie,
        )

        experience_token, saved_to_cloud = await load_and_record_exposure(
            request, tally_key
        )
        exposure_count = experience_token.exposure_tallies.get(tally_key, 0)
        lvl = experience_token.intensity_level
        intensity_level = int(lvl) if isinstance(lvl, (int,)) else int(getattr(lvl, "value", 0))
    except Exception:
        logger.warning("DC explain: experience-token recording failed", exc_info=True)

    # IO Wave 2: retrieve a contextual explanation for this document type.
    explanation = None
    try:
        explanation_obj = _explanation_envelope(vault_id, document_type)
        explanation_results = await retrieve_explanations(
            explanation_obj, jurisdiction="MN", limit=1
        )
        if explanation_results:
            explanation = select_tapered_variant(
                explanation_results[0], exposure_count
            )
    except Exception:
        logger.warning("DC explain: explanation retrieval failed", exc_info=True)

    response = JSONResponse(
        {
            "title": understanding.get("title"),
            "summary": understanding.get("summary"),
            "plain_english": understanding.get("plain_english"),
            "document_type": document_type,
            "urgency": result.get("urgency", {}),
            "action_items": result.get("insights", {}).get("action_items", []),
            "key_dates": result.get("extracted_data", {}).get("dates", []),
            "intensity_level": intensity_level,
            "exposure_count": exposure_count,
            "explanation": explanation,
        }
    )
    if experience_token is not None and not saved_to_cloud:
        set_experience_token_cookie(response, experience_token)
    return response


@router.post("/document/{vault_id}/type")
async def dc_set_document_type(vault_id: str, request: Request) -> JSONResponse:
    """Set or correct the document type from the DC viewer dropdown.

    Body: {"document_type": "lease"}  — empty string clears the type.
    Validates against ALLOWED_DOCUMENT_TYPES.
    Writes to DB immediately; also attempts to create a DOCUMENT_CLASSIFICATION
    overlay in cloud storage if the user's OAuth token is available.
    Returns the updated overlay snapshot so the frontend can refresh
    the right panel in one round-trip.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        body = await request.json()
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "invalid_json", "detail": str(e)})

    document_type = str(body.get("document_type", "")).strip()
    if document_type and document_type not in ALLOWED_DOCUMENT_TYPES:
        return JSONResponse(
            status_code=400,
            content={
                "error": "invalid_document_type",
                "received": document_type,
                "allowed": sorted(ALLOWED_DOCUMENT_TYPES),
            },
        )

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()

        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        # Best-effort OAuth token for overlay creation — DB update succeeds regardless
        access_token: str | None = None
        if doc.storage_provider != "local":
            async with get_db_session() as db:
                _, token_obj, _ = await ensure_valid_token(user_id, db)
                access_token = token_obj.access_token if token_obj else None

        if document_type:
            updated_doc = await vault_service.update_document_type(
                vault_id,
                document_type,
                access_token=access_token,
                storage_provider=doc.storage_provider,
            )
        else:
            # Clear the type — write None directly; no classification overlay needed
            updated_doc = await vault_service.index.update(vault_id, document_type=None)

        if not updated_doc:
            return JSONResponse(status_code=500, content={"error": "update_failed"})

        # After type update, re-fetch real overlays to reflect the new DOCUMENT_CLASSIFICATION
        real_overlays = await _fetch_real_overlays(updated_doc, user_id)
        overlay_snapshot = _build_overlay_progress(updated_doc, real_overlays)

        logger.info(
            "DC set_type: vault_id=%s type=%r user=%s provider=%s token=%s",
            vault_id,
            document_type or "(cleared)",
            user_id,
            doc.storage_provider,
            "yes" if access_token else "no",
        )

        if document_type:
            event_bus.publish_sync(
                EventType.DOCUMENT_TYPE_CONFIRMED,
                {
                    "user_id": user_id,
                    "vault_id": vault_id,
                    "document_type": document_type,
                    "narrator": {"module": "app.modules.document_center", "slot": 3},
                },
            )

        return JSONResponse(
            {
                "ok": True,
                "vault_id": vault_id,
                "document_type": document_type or None,
                "overlays": overlay_snapshot,
            }
        )

    except Exception as e:
        logger.error("DC set_type error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "set_type_failed", "detail": str(e)})


@router.get("/document/{vault_id}/review-state")
async def dc_get_review_state(vault_id: str, request: Request) -> JSONResponse:
    """Return the persisted Document Center review state for a vault document.

    Includes field confirmation/correction state and any manual verification status.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        review_state = _review_state_for_doc(doc)
        return JSONResponse(
            {
                "vault_id": vault_id,
                "field_confirm_state": review_state.get("field_confirm_state", {}),
                "manual_status": review_state.get("manual_status"),
                "effective_status": _verification_status_for_doc(doc),
                "generated_at": utc_now().isoformat(),
            }
        )
    except Exception as e:
        logger.error("DC review-state get error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "review_state_failed", "detail": str(e)})


@router.post("/document/{vault_id}/review-state")
async def dc_post_review_state(vault_id: str, request: Request) -> JSONResponse:
    """Save the Document Center review state for a vault document.

    Body: {"field_confirm_state": {...},
           "manual_status": "unverified|in_review|verified|mismatched"}
    Legacy values "new"/"review" are accepted and normalized to the locked
    vault.db vocabulary.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        body = await request.json()
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "invalid_json", "detail": str(e)})

    field_confirm_state = body.get("field_confirm_state")
    manual_status = _normalize_verification_state(body.get("manual_status"))
    if manual_status is not None and manual_status not in VERIFICATION_STATES:
        return JSONResponse(
            status_code=400,
            content={
                "error": "invalid_manual_status",
                "allowed": sorted(VERIFICATION_STATES),
            },
        )

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        review_state = _review_state_for_doc(doc)
        if field_confirm_state is not None:
            if not isinstance(field_confirm_state, dict):
                return JSONResponse(status_code=400, content={"error": "field_confirm_state_must_be_object"})
            review_state["field_confirm_state"] = field_confirm_state
        if manual_status is not None:
            review_state["manual_status"] = manual_status

        await vault_service.index.update(vault_id, review_state_json=json.dumps(review_state))
        updated_doc = await vault_service.get_document(vault_id)

        event_bus.publish_sync(
            EventType.REVIEW_STATE_SAVED,
            {
                "user_id": user_id,
                "vault_id": vault_id,
                "manual_status": review_state.get("manual_status"),
                "narrator": {
                    "module": "app.modules.document_center",
                    "slot": 5 if review_state.get("manual_status") == "mismatched" else 4,
                },
            },
        )

        return JSONResponse(
            {
                "ok": True,
                "vault_id": vault_id,
                "effective_status": _verification_status_for_doc(updated_doc) if updated_doc else "unverified",
                "manual_status": review_state.get("manual_status"),
                "generated_at": utc_now().isoformat(),
            }
        )
    except Exception as e:
        logger.error("DC review-state post error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "review_state_save_failed", "detail": str(e)})


@router.post("/document/{vault_id}/share")
async def dc_share_document(vault_id: str, request: Request) -> JSONResponse:
    """Create a real share link for a vault document.

    Body: {"recipient": "user_id, advocate ID, or email", "scope": "view|comment|download", "message": "optional"}
    Returns a share_token and share_url the owner can send to the recipient.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        body = await request.json()
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": "invalid_json", "detail": str(e)})

    recipient = str(body.get("recipient", "")).strip()
    scope = str(body.get("scope", "view")).strip().lower()
    message = str(body.get("message", "")).strip() or None

    if not recipient:
        return JSONResponse(status_code=400, content={"error": "recipient_required"})
    if scope not in {"view", "comment", "download"}:
        return JSONResponse(
            status_code=400, content={"error": "invalid_scope", "allowed": ["view", "comment", "download"]}
        )

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        from app.core.user_context import build_context_for_user_id
        from app.services.document_share_store import create_share

        user = await build_context_for_user_id(user_id)
        if not user:
            return JSONResponse(status_code=503, content={"error": "storage_unavailable"})
        share = await create_share(user, vault_id=vault_id, recipient=recipient, scope=scope, message=message)
        if not share:
            return JSONResponse(status_code=500, content={"error": "share_failed"})

        share_url = f"/api/dc/shared/{share.share_token}"
        logger.info("DC share: vault_id=%s owner=%s recipient=%s scope=%s", vault_id, user_id, recipient, scope)

        event_bus.publish_sync(
            EventType.SHARE_LINK_SENT,
            {
                "user_id": user_id,
                "vault_id": vault_id,
                "scope": scope,
                "narrator": {"module": "app.modules.document_center", "slot": 6},
            },
        )

        return JSONResponse(
            {
                "ok": True,
                "vault_id": vault_id,
                "share_token": share.share_token,
                "share_url": share_url,
                "scope": scope,
                "recipient": recipient,
                "created_at": share.created_at.isoformat(),
            }
        )
    except Exception as e:
        logger.error("DC share error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "share_failed", "detail": str(e)})


@router.get("/document/{vault_id}/shares")
async def dc_list_shares(vault_id: str, request: Request) -> JSONResponse:
    """List active shares for a vault document (owner only)."""
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        doc = await vault_service.get_document(vault_id)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "document_not_found"})
        if doc.user_id != user_id:
            return JSONResponse(status_code=403, content={"error": "access_denied"})

        from app.core.user_context import build_context_for_user_id
        from app.services.document_share_store import list_shares

        user = await build_context_for_user_id(user_id)
        if not user:
            return JSONResponse(status_code=503, content={"error": "storage_unavailable"})
        shares = await list_shares(user, vault_id=vault_id)

        return JSONResponse(
            {
                "vault_id": vault_id,
                "shares": [
                    {
                        "id": s.id,
                        "share_token": s.share_token,
                        "recipient": s.recipient_identifier,
                        "scope": s.scope,
                        "message": s.message,
                        "share_url": f"/api/dc/shared/{s.share_token}",
                        "expires_at": s.expires_at.isoformat() if s.expires_at else None,
                        "created_at": s.created_at.isoformat(),
                        "access_count": s.access_count,
                    }
                    for s in shares
                ],
            }
        )
    except Exception as e:
        logger.error("DC list shares error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "list_shares_failed", "detail": str(e)})


@router.get("/shared/{share_token}")
async def dc_shared_document(share_token: str, request: Request) -> JSONResponse:
    """Return metadata for a shared document. Requires an authenticated recipient.

    The recipient must be logged in. In the future the recipient identifier can be
    matched against the user's verified email or advocate ID; for now the token gates
    access and scope is enforced at content endpoints.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.document_share_store import record_share_access, resolve_share

        share = await resolve_share(share_token)

        if not share:
            return JSONResponse(status_code=404, content={"error": "share_not_found"})
        if share.expires_at and share.expires_at < utc_now():
            return JSONResponse(status_code=410, content={"error": "share_expired"})

        # Update access metrics
        await record_share_access(share_token)

        return JSONResponse(
            {
                "vault_id": share.vault_id,
                "scope": share.scope,
                "message": share.message,
                "content_url": f"/api/dc/shared/{share_token}/content",
                "download_url": f"/api/dc/shared/{share_token}/content?download=1",
                "owner_user_id": share.owner_user_id,
                "created_at": share.created_at.isoformat(),
            }
        )
    except Exception as e:
        logger.error("DC shared document error token=%s: %s", share_token, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "shared_document_failed", "detail": str(e)})


@router.get("/shared/{share_token}/content")
async def dc_shared_document_content(share_token: str, request: Request):
    """Stream the content of a shared document (view or download scope)."""
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    try:
        from app.services.document_share_store import resolve_share

        share = await resolve_share(share_token)

        if not share:
            return JSONResponse(status_code=404, content={"error": "share_not_found"})
        if share.expires_at and share.expires_at < utc_now():
            return JSONResponse(status_code=410, content={"error": "share_expired"})
        if share.scope not in {"view", "download"}:
            return JSONResponse(status_code=403, content={"error": "scope_not_allowed", "detail": share.scope})

        from app.services.shared_document_stream import stream_vault_document

        download = bool(request.query_params.get("download")) or share.scope == "download"
        return await stream_vault_document(share.vault_id, download=download)
    except Exception as e:
        logger.error("DC shared content error token=%s: %s", share_token, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "shared_content_failed", "detail": str(e)})


# ===========================================================================
# Lane-one first read (2026-12-10) — descriptive quick read from vault overlays
#
# The slice: storage onboarding -> first document -> quick read/review ->
# anonymous share link. The read is descriptive-only (enforced by the
# allow-list in public.py), lives in the user's vault as a DOCUMENT_EXTRACTION
# overlay, and never touches data/intake/documents.json, DocumentPipelineIndex,
# or Neon content. See app/modules/document_center/public.py for the contract.
# ===========================================================================

pages_router = APIRouter(tags=["Document Center Pages"])


@router.post("/document/{vault_id}/first-read")
async def dc_first_read(vault_id: str, request: Request) -> JSONResponse:
    """Idempotent step: make the descriptive read exist for this document.

    Returns {"status": "ready", "read": {...}} when the overlay already
    exists, {"status": "pending"} while extraction runs (page polls /read),
    or an error state. Never blocks on the extraction itself.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    from app.modules.document_center.public import ensure_first_read

    try:
        result = await ensure_first_read(user_id, vault_id)
    except Exception as e:
        logger.error("first-read ensure error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "first_read_failed"})

    if result.get("status") == "error":
        code = 404 if result.get("error") == "document_not_found" else 403
        return JSONResponse(status_code=code, content=result)
    return JSONResponse(result)


@router.get("/document/{vault_id}/read")
async def dc_read(vault_id: str, request: Request) -> JSONResponse:
    """The stored descriptive read plus review state, or an honest status.

    Statuses: "ready" (overlay exists), "pending" (extraction in flight),
    "failed" (the server-side attempt cap is reached — terminal for polling),
    "not_started" (no overlay, nothing running — the page should offer or
    trigger first-read). The document itself is always safe in the vault;
    a missing read is never a dead end.
    """
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    from app.modules.document_center.public import (
        _EXTRACTION_ATTEMPTS,
        _IN_FLIGHT,
        MAX_EXTRACTION_ATTEMPTS,
        read_summary,
    )

    try:
        summary = await read_summary(user_id, vault_id)
    except Exception as e:
        logger.error("first-read read error vault_id=%s user=%s: %s", vault_id, user_id, e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "read_failed"})

    if summary is not None:
        return JSONResponse({"status": "ready", **summary})

    # Distinguish pending from not_started for honest narration.
    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    doc = await vault_service.get_document(vault_id)
    if not doc:
        return JSONResponse(status_code=404, content={"error": "document_not_found"})
    if doc.user_id != user_id:
        return JSONResponse(status_code=403, content={"error": "access_denied"})

    task = _IN_FLIGHT.get(vault_id)
    if task is not None and not task.done():
        return JSONResponse({"status": "pending", "vault_id": vault_id})

    attempts = _EXTRACTION_ATTEMPTS.get(vault_id, 0)
    if attempts >= MAX_EXTRACTION_ATTEMPTS:
        return JSONResponse(
            {
                "status": "failed",
                "vault_id": vault_id,
                "attempts": attempts,
                "max_attempts": MAX_EXTRACTION_ATTEMPTS,
            }
        )
    return JSONResponse({"status": "not_started", "vault_id": vault_id})


@pages_router.get("/dc/read/{vault_id}", response_class=HTMLResponse)
async def dc_read_page(vault_id: str, request: Request):
    """Focused quick-read page — the lane-one 'Check what Semptify read' surface.

    Single column, chronological top-to-bottom: the original document first,
    then Semptify's plain read, then the confirm/fix control. Calm, plain
    language, no urgency copy. Works at 375px.
    """
    user_id = _auth(request)
    if not user_id:
        from app.core.navigation import navigation
        from app.core.ssot_guard import ssot_redirect

        stage = navigation.get_stage("preamble")
        return ssot_redirect(stage.path if stage else "/preamble", context="dc_read_page unauthenticated")

    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    doc = await vault_service.get_document(vault_id)
    if not doc or doc.user_id != user_id:
        from app.core.navigation import navigation
        from app.core.ssot_guard import ssot_redirect

        stage = navigation.get_stage("document_center")
        return ssot_redirect(stage.path if stage else "/dc", context="dc_read_page document missing or not owned")

    from app.main import templates

    return templates.TemplateResponse(
        request,
        "pages/document_read.html",
        {
            "vault_id": vault_id,
            "filename": doc.filename or doc.safe_filename or "document",
        },
    )
