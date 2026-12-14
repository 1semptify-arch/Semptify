"""
Semptify 5.0 - Documents Router

Fresh API for document management, processing, and law cross-referencing.
Enhanced with world-class document intelligence endpoints.

Migrated from app/routers/documents.py into the documents SDK module.
All imports remain absolute since documents is a CORE module that depends
on shared infrastructure (database, security, event bus, vault services).

ALL UPLOADS GO TO VAULT FIRST - modules access from vault.
"""

import logging
import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auto_refresh import ensure_valid_token
from app.core.capabilities import require_capability
from app.core.database import get_db
from app.core.event_bus import EventType, event_bus
from app.core.log_redaction import safe_exception_log_details
from app.core.security import StorageUser, green_access, yellow_access
from app.core.utc import utc_now
from app.services.document_intelligence import get_document_intelligence
from app.services.document_pipeline import DocumentType, ProcessingStatus, get_document_pipeline
from app.services.law_engine import get_law_engine

# Import vault upload service - ALL uploads go through here first

try:
    from app.services.vault_upload_service import get_vault_service

    HAS_VAULT_SERVICE = True

except ImportError:
    HAS_VAULT_SERVICE = False


# Import document distributor for module integration

try:
    from app.services.document_distributor import get_document_distributor

    HAS_DISTRIBUTOR = True

except ImportError:
    HAS_DISTRIBUTOR = False


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/documents",
    tags=["Documents"],
    dependencies=[Depends(require_capability("app.modules.documents.router"))],
)


async def _get_extraction_overlay_ids(vault_doc, user_id: str, access_token: str | None) -> list[str]:
    """Read back DOCUMENT_EXTRACTION overlay ids from user-owned storage."""
    if not vault_doc or not access_token:
        return []

    from app.core.overlay_types import OverlayType
    from app.services.storage import get_provider
    from app.services.unified_overlay_manager import get_unified_overlay_manager

    storage = get_provider(vault_doc.storage_provider, access_token=access_token)
    manager = await get_unified_overlay_manager(storage, user_id)
    response = await manager.get_overlays(
        document_id=vault_doc.safe_filename,
        overlay_type=OverlayType.DOCUMENT_EXTRACTION,
        created_by=user_id,
    )
    if not response.success:
        return []
    return [overlay.overlay_id for overlay in response.overlays]


async def _read_owned_vault_content(doc_id: str, user: StorageUser, db: AsyncSession):
    """Read a vault document's bytes ephemerally after ownership verification."""
    if not HAS_VAULT_SERVICE:
        raise HTTPException(status_code=503, detail="Vault service not available")

    vault_service = get_vault_service()
    vault_doc = await vault_service.get_document(doc_id)
    if not vault_doc or vault_doc.user_id != user.user_id:
        raise HTTPException(status_code=404, detail="Document not found")

    session_token = getattr(user, "access_token", None)
    if not session_token or session_token in ("auto", "no-token"):
        _, token_obj, _ = await ensure_valid_token(user.user_id, db)
        session_token = token_obj.access_token if token_obj else None

    content = await vault_service.get_document_content(doc_id, access_token=session_token)
    if content is None:
        raise HTTPException(status_code=404, detail="Document file not found")
    return vault_doc, content


def _content_disposition(disposition_type: str, filename: str | None) -> str:
    """Build a Content-Disposition value without raw control/quote characters."""
    safe_filename = filename or "document"
    quoted = quote(safe_filename, safe="")
    if quoted != safe_filename:
        return f"{disposition_type}; filename*=utf-8''{quoted}"
    return f'{disposition_type}; filename="{safe_filename}"'


def _archive_member_filename(filename: str | None) -> str:
    """Reduce a user-controlled filename to one safe ZIP member path segment."""
    name = (filename or "document").replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if ch not in "\r\n\x00")
    if name in ("", ".", ".."):
        return "document"
    return name


_MEDIA_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")


def _safe_media_type(mime_type: str | None) -> str:
    """Allow only simple token/token media types in response headers."""
    if mime_type and _MEDIA_TYPE_RE.fullmatch(mime_type):
        return mime_type
    return "application/octet-stream"


_DESCRIPTIVE_DATE_ENTRY_KEYS = frozenset({"date", "label", "source_text"})
_DESCRIPTIVE_AMOUNT_ENTRY_KEYS = frozenset({"amount", "label", "currency", "period"})
_DESCRIPTIVE_PARTY_ENTRY_KEYS = frozenset({"name", "role"})
_URGENCY_SUMMARY_PREFIX_RE = re.compile(
    r"^⚠️\s+(?:URGENT:\s+Deadline\s+has\s+PASSED!"
    r"|CRITICAL:\s+Only\s+\d+\s+days\s+to\s+respond!"
    r"|URGENT:\s+\d+\s+days\s+to\s+respond\.)\s*"
)


def _descriptive_summary(summary: str | None) -> str | None:
    """Remove machine-added urgency framing from an otherwise descriptive summary."""
    if summary is None:
        return None
    return _URGENCY_SUMMARY_PREFIX_RE.sub("", summary, count=1)


def _canonical_extraction_entries(
    entries: list | None,
    allowed_keys: frozenset[str],
    *,
    description_as_label: bool = False,
) -> list:
    """Reduce extracted entries to the descriptive overlay shape."""
    canonical = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            canonical.append(entry)
            continue
        item = {key: entry[key] for key in allowed_keys if key in entry}
        if description_as_label and not item.get("label") and entry.get("description") is not None:
            item["label"] = entry["description"]
        canonical.append(item)
    return canonical


# =============================================================================

# Response Models

# =============================================================================


class DocumentResponse(BaseModel):
    """Response for a single document."""

    id: str

    filename: str

    original_filename: str | None = None  # alias used by UI

    status: str

    doc_type: str | None = None

    document_type: str | None = None  # alias used by UI

    mime_type: str | None = None

    confidence: float | None = None

    title: str | None = None

    summary: str | None = None

    uploaded_at: str | None = None

    analyzed_at: str | None = None

    certificate_path: str | None = None


class DocumentDetailResponse(DocumentResponse):
    """Detailed document response with extracted data."""

    key_dates: list | None = None

    key_parties: list | None = None

    key_amounts: list | None = None

    key_terms: list | None = None

    law_references: list | None = None


class UnifiedUploadResponse(BaseModel):
    """Comprehensive response after unified document upload, registration, and processing."""

    # Document identifiers

    id: str

    registry_id: str | None = None  # Semptify Document ID (SEM-YYYY-NNNNNN-XXXX)

    vault_id: str | None = None

    overlay_record_ids: list[str] = []

    filename: str

    # Processing status

    status: str

    intake_status: str | None = None

    # Classification

    doc_type: str | None = None

    confidence: float | None = None

    # Extracted data summary

    title: str | None = None

    summary: str | None = None

    key_dates_count: int = 0

    key_parties_count: int = 0

    key_amounts_count: int = 0

    # Registry info

    is_duplicate: bool = False

    content_hash: str | None = None

    integrity_verified: bool = False

    forgery_score: float = 0.0

    requires_review: bool = False

    # Legal cross-references

    law_references_count: int = 0

    matched_statutes: list[str] = []

    # Intelligence insights

    urgency_level: str | None = None

    action_items_count: int = 0

    # Processing details

    processed_at: str | None = None

    message: str


class TimelineEvent(BaseModel):
    """A single timeline event."""

    date: str | None

    type: str

    doc_id: str

    doc_type: str

    title: str

    summary: str | None


class SummaryResponse(BaseModel):
    """User's document summary."""

    total_documents: int

    by_type: dict

    by_status: dict

    total_parties: int

    date_range: dict


class RightsResponse(BaseModel):
    """Tenant rights summary based on documents."""

    categories_involved: list[str]

    your_rights: list[str]

    important_deadlines: list[dict]

    documents_analyzed: int


# =============================================================================

# Intelligence Response Models - World-Class Document Analysis

# =============================================================================


class ActionItemResponse(BaseModel):
    """An action item the user should take."""

    id: str

    priority: int

    title: str

    description: str

    deadline: str | None = None

    deadline_type: str = "recommended"

    legal_basis: str | None = None

    completed: bool = False


class LegalInsightResponse(BaseModel):
    """A legal insight related to the document."""

    statute: str

    title: str

    relevance: str

    protection_level: str

    key_points: list[str] = []

    tenant_rights: list[str] = []

    landlord_obligations: list[str] = []

    deadlines_imposed: list[str] = []


class IntelligenceEventResponse(BaseModel):
    """A timeline event generated from the document."""

    id: str

    event_type: str

    title: str

    description: str

    date: str

    source: str

    is_critical: bool = False

    days_until: int | None = None


class IntelligenceResponse(BaseModel):
    """Complete document intelligence analysis."""

    document_id: str

    filename: str

    classification: dict  # category, document_type, confidence

    understanding: dict  # title, summary, plain_english

    urgency: dict  # level, reason

    extracted_data: dict  # dates, parties, amounts, terms, case_numbers, addresses

    insights: dict  # action_items, legal_insights, timeline_events

    reasoning: list[str]  # reasoning chain

    metadata: dict  # analyzed_at, version


class UrgentDocumentResponse(BaseModel):
    """An urgent document requiring attention."""

    id: str

    filename: str

    doc_type: str

    title: str | None = None

    urgency_level: str

    action_items: list[dict] = []

    uploaded_at: str | None = None


# =============================================================================

# Endpoints

# =============================================================================


@router.post("/process", response_model=UnifiedUploadResponse)
async def process_document(
    vault_id: str = Form(..., description="Vault document ID (already uploaded to vault)"),
    user: StorageUser = Depends(yellow_access),
    db: AsyncSession = Depends(get_db),
):
    """
    🚀 DOCUMENT PROCESSING - Process a vaulted document

    This endpoint processes a document that has already been uploaded to the vault.
    Bytes and extracted content are analyzed in memory only; durable output is
    written back to user-owned vault overlays, never to server-side document
    files, ``data/documents/index.json``, or ``DocumentPipelineIndex``.

    1. ✅ PIPELINE PROCESSING - ephemeral analyze/classify
    2. ✅ LAW CROSS-REFERENCE - Match with applicable tenant laws
    3. ✅ INTELLIGENCE ANALYSIS - Urgency, action items
    4. ✅ VAULT OVERLAY WRITE - persist extraction only in user-owned storage
    5. ✅ DISTRIBUTE - Send to in-memory module integration surfaces
    6. ✅ EMIT EVENTS - Brain, event bus
    7. ✅ INDEX FOR SEARCH - Add to process-local inverted index

    Note: vault upload auto-registers documents with a SEM registry ID. There is
    no server-side case/IP enrichment step — privacy containment keeps case
    associations in the tenant's own vault overlays. Case numbers are derived
    only when they appear in the document text; this endpoint has no
    caller-supplied case-number field.

    Upload first: POST /api/vault/upload → returns vault_id
    Then process: POST /api/documents/process with vault_id
    """

    user_id = user.user_id

    # =========================================================================
    # STEP 0: RETRIEVE FROM VAULT (Document already uploaded)
    # =========================================================================

    if not HAS_VAULT_SERVICE:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "vault_unavailable",
                "message": "Vault service is not available.",
            },
        )

    vault_doc = None
    content = None
    mime_type = None
    filename = None

    try:
        vault_service = get_vault_service()
        vault_doc = await vault_service.get_document(user_id, vault_id)

        if not vault_doc or vault_doc.user_id != user_id:
            raise HTTPException(status_code=404, detail="Vault document not found")

        # Download content through the owner-scoped vault service. Provider
        # selection and file-id/path fallback live there now.
        session_token = getattr(user, "access_token", None)
        if not session_token or session_token in ("auto", "no-token"):
            _, token_obj, _ = await ensure_valid_token(user_id, db)
            session_token = token_obj.access_token if token_obj else None

        content = await vault_service.get_document_content(user_id, vault_id, access_token=session_token)
        mime_type = vault_doc.mime_type or "application/octet-stream"
        filename = vault_doc.filename

        logger.info(f"📁 Retrieved from vault: {vault_id}")

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Vault retrieval failed: %s", safe_exception_log_details(e))
        raise HTTPException(
            status_code=502,
            detail={
                "error": "vault_retrieval_failed",
                "message": "Could not retrieve document from vault.",
            },
        )

    # Initialize response data from vault
    registry_id = vault_doc.registry_id if vault_doc else None
    content_hash = vault_doc.sha256_hash if vault_doc else None
    is_duplicate = False
    integrity_verified = vault_doc.integrity_status == "verified" if vault_doc else False
    forgery_score = 0.0
    requires_review = False
    intake_status = None
    urgency_level = None
    action_items_count = 0
    matched_statutes = []

    # =========================================================================

    # STEP 1: PIPELINE PROCESSING (ephemeral analyze/classify)

    # =========================================================================

    pipeline = get_document_pipeline()

    doc = await pipeline.ingest_and_process(
        user_id=user_id,
        filename=filename or vault_doc.filename,
        content=content,
        mime_type=mime_type,
        vault_id=vault_id,
        storage_provider=vault_doc.storage_provider,
        storage_path=vault_doc.storage_path,
    )

    # =========================================================================

    # STEP 3: LAW CROSS-REFERENCE

    # =========================================================================

    if doc.status == ProcessingStatus.CLASSIFIED:
        try:
            law_engine = get_law_engine()

            doc.law_references = law_engine.get_applicable_laws(
                doc_type=doc.doc_type.value if doc.doc_type else "unknown",
                doc_text=doc.full_text or "",
                doc_terms=doc.key_terms or [],
            )

            matched_statutes = [ref.get("statute", ref.get("title", ""))[:50] for ref in (doc.law_references or [])[:5]]

        except Exception as e:
            logger.warning("Law cross-reference failed: %s", e)

    # =========================================================================

    # STEP 5: INTELLIGENCE ANALYSIS (Urgency, Action Items)

    # =========================================================================

    if doc.full_text:
        try:
            intelligence = get_document_intelligence()

            intel_result = await intelligence.analyze(
                text=doc.full_text,
                filename=doc.filename,
                document_id=doc.id,
            )

            if intel_result:
                # IntelligenceResult is a dataclass, access via attributes or to_dict()

                if hasattr(intel_result, "to_dict"):
                    intel_dict = intel_result.to_dict()

                    urgency_level = intel_dict.get("urgency", {}).get("level")

                    action_items = intel_dict.get("insights", {}).get("action_items", [])

                else:
                    urgency_level = getattr(intel_result, "urgency_level", None)

                    action_items = getattr(intel_result, "action_items", [])

                action_items_count = len(action_items) if action_items else 0

                doc.intelligence_result = intel_dict if hasattr(intel_result, "to_dict") else intel_result

                doc.urgency_level = urgency_level

        except Exception as e:
            logger.warning("Intelligence analysis failed: %s", e)

    # =========================================================================

    # STEP 6: WRITE EXTRACTION BACK TO USER-OWNED VAULT OVERLAYS

    # =========================================================================

    extraction_overlay_ids: list[str] = []
    extraction_overlay_written = False

    if doc.status == ProcessingStatus.CLASSIFIED:
        try:
            pre_write_overlay_ids = set(await _get_extraction_overlay_ids(vault_doc, user_id, session_token))
            extraction_payload = {
                "extraction_status": "complete",
                "document_type": doc.doc_type.value if doc.doc_type else "unknown",
                "document_type_confidence": doc.confidence,
                "summary": _descriptive_summary(doc.summary),
                "dates": _canonical_extraction_entries(
                    doc.key_dates,
                    _DESCRIPTIVE_DATE_ENTRY_KEYS,
                    description_as_label=True,
                ),
                "amounts": _canonical_extraction_entries(
                    doc.key_amounts,
                    _DESCRIPTIVE_AMOUNT_ENTRY_KEYS,
                    description_as_label=True,
                ),
                "parties": _canonical_extraction_entries(doc.key_parties, _DESCRIPTIVE_PARTY_ENTRY_KEYS),
                "page_count": getattr(vault_doc, "page_count", None),
                "word_count": len((doc.full_text or "").split()),
                "text": doc.full_text or "",
                "extracted_at": utc_now().isoformat(),
                "extraction_method": "documents_process_ephemeral",
            }
            await vault_service.mark_processed(
                owner_user_id=user_id,
                vault_id=vault_id,
                extracted_data=extraction_payload,
                access_token=session_token,
                storage_provider=vault_doc.storage_provider,
            )
            post_write_overlay_ids = set(await _get_extraction_overlay_ids(vault_doc, user_id, session_token))
            extraction_overlay_ids = sorted(post_write_overlay_ids - pre_write_overlay_ids)
            extraction_overlay_written = bool(extraction_overlay_ids)
            if not extraction_overlay_written:
                logger.warning(
                    "Vault extraction overlay write produced no readable extraction overlay for %s", vault_id
                )
        except Exception as e:
            logger.warning("Vault extraction overlay write failed (non-critical): %s", safe_exception_log_details(e))

    # =========================================================================

    # STEP 7: DISTRIBUTE TO ALL MODULES (Briefcase, Form Data, Court Packet)

    # =========================================================================

    if HAS_DISTRIBUTOR:
        try:
            distributor = get_document_distributor()

            distributor.distribute_document(
                document_id=doc.id,
                user_id=user_id,
                registry_id=registry_id,
                filename=doc.filename,
                mime_type=mime_type,
                file_size=len(content),
                storage_path=doc.storage_path if hasattr(doc, "storage_path") else None,
                content_hash=content_hash,
                doc_type=doc.doc_type.value if doc.doc_type else None,
                confidence=doc.confidence or 0.0,
                title=doc.title,
                summary=doc.summary,
                full_text=doc.full_text,
                key_dates=doc.key_dates,
                key_parties=doc.key_parties,
                key_amounts=doc.key_amounts,
                key_terms=doc.key_terms,
                case_numbers=(doc.intelligence_result or {}).get("extracted_data", {}).get("case_numbers", []),
                law_references=doc.law_references,
                matched_statutes=matched_statutes,
                urgency_level=urgency_level,
                action_items=doc.intelligence_result.get("insights", {}).get("action_items", [])
                if doc.intelligence_result
                else [],
                timeline_events=doc.intelligence_result.get("insights", {}).get("timeline_events", [])
                if doc.intelligence_result
                else [],
                is_duplicate=is_duplicate,
                integrity_verified=integrity_verified,
                forgery_score=forgery_score,
                requires_review=requires_review,
            )

            logger.info(f"Document {doc.id} distributed to Briefcase, Form Data, Court Packet")

        except Exception as e:
            logger.warning(f"Document distribution failed: {e}")

    # =========================================================================

    # STEP 7: EMIT EVENTS (Brain, Event Bus)

    # =========================================================================

    event_bus.publish_sync(
        EventType.DOCUMENT_ADDED,
        {
            "user_id": user_id,
            "document_id": doc.id,
            "registry_id": registry_id,
            "doc_type": doc.doc_type.value if doc.doc_type else "unknown",
            "status": doc.status.value,
            "has_text": bool(doc.full_text),
            "law_refs_count": len(doc.law_references) if doc.law_references else 0,
            "is_duplicate": is_duplicate,
            "urgency_level": urgency_level,
            "narrator": {"module": "app.modules.documents", "slot": 0},
        },
    )

    if doc.status == ProcessingStatus.CLASSIFIED and doc.full_text:
        event_bus.publish_sync(
            EventType.DOCUMENT_CLASSIFIED,
            {
                "user_id": user_id,
                "document_id": doc.id,
                "registry_id": registry_id,
                "doc_type": doc.doc_type.value if doc.doc_type else "unknown",
                "ready_for_extraction": True,
                "narrator": {"module": "app.modules.documents", "slot": 1},
            },
        )

    # Brain event

    try:
        from app.services.positronic_brain import BrainEvent, EventType as BrainEventType, ModuleType, get_brain

        brain = get_brain()

        await brain.emit(
            BrainEvent(
                event_type=BrainEventType.DOCUMENT_UPLOADED,
                source_module=ModuleType.DOCUMENTS,
                data={
                    "document_id": doc.id,
                    "registry_id": registry_id,
                    "status": doc.status.value,
                    "doc_type": doc.doc_type.value if doc.doc_type else None,
                    "user_id": user_id,
                    "is_duplicate": is_duplicate,
                    "urgency_level": urgency_level,
                },
                user_id=user_id,
            )
        )

    except Exception as e:
        logger.debug("Brain event emission failed (non-critical): %s", e)

    # =========================================================================

    # STEP 8: INDEX FOR SEARCH (Add to inverted index for fast full-text search)

    # =========================================================================

    try:
        from app.core.search_engine import get_search_engine

        search_engine = get_search_engine()
        indexed = search_engine.index_document(
            document_id=doc.id,
            user_id=user_id,
            title=doc.title or doc.filename,
            content=doc.full_text or doc.summary or "",
            metadata={
                "filename": doc.filename,
                "doc_type": doc.doc_type.value if doc.doc_type else "unknown",
                "mime_type": mime_type,
                "content_hash": content_hash,
                "vault_id": vault_id,
                "registry_id": registry_id,
                "urgency_level": urgency_level,
                "law_references": doc.law_references if hasattr(doc, "law_references") else [],
                "is_duplicate": is_duplicate,
            },
            file_type=doc.doc_type.value if doc.doc_type else mime_type.split("/")[-1] if mime_type else "unknown",
            tags=doc.key_terms if hasattr(doc, "key_terms") and doc.key_terms else [],
        )

        if indexed:
            logger.info(f"🔍 Document indexed for search: {doc.id}")
        else:
            logger.warning("Search indexing returned false for %s", doc.id)

    except Exception as e:
        logger.warning("Search indexing failed (non-critical): %s", e)

    # =========================================================================

    # STEP 9: FILEDORED POST-PROCESSING (Virtual Organization)

    # =========================================================================

    try:
        # Process through filedored system for virtual folder organization
        from app.core.user_id import get_provider_from_user_id
        from app.services.filedored_service import process_uploaded_document
        from app.services.storage import get_provider as _get_provider
        from app.services.unified_overlay_manager import get_unified_overlay_manager

        _, token_obj, _ = await ensure_valid_token(user_id, db)
        _token = token_obj.access_token if token_obj else None
        _provider_code = get_provider_from_user_id(user_id) or "google_drive"
        _storage = _get_provider(_provider_code, access_token=_token) if _token else None
        _overlay_manager = await get_unified_overlay_manager(_storage, user_id) if _storage else None

        if _overlay_manager is None:
            logger.warning("Filedored skipped for %s (no overlay manager)", vault_id)
        else:
            filedored_result = await process_uploaded_document(
                vault_id=vault_id,
                user_id=user_id,
                filename=doc.filename,
                content=content,
                sha256_hash=content_hash,
                enable_ai=False,  # AI classification disabled by default
                overlay_manager=_overlay_manager,
            )

            logger.info(f"Filedored processing: {filedored_result.get('status', 'unknown')} for {vault_id}")

        # Detect duplicates across vault
        from app.services.duplicate_detection_service import detect_duplicates

        duplicate_result = await detect_duplicates(
            user_id=user_id, vault_id=vault_id, sha256_hash=content_hash, filename=doc.filename
        )

        if duplicate_result.get("is_duplicate"):
            logger.info(f"Duplicate detected: {vault_id} matches {duplicate_result.get('original_vault_id')}")

    except Exception as e:
        logger.warning("Filedored processing failed (non-critical): %s", e)

    # =========================================================================

    # BUILD COMPREHENSIVE RESPONSE

    # =========================================================================

    overlay_record_ids = extraction_overlay_ids

    # Auto-sync calendar with deadlines and ledger dates derived from this document.
    try:
        from app.services.calendar_sync import sync_calendar_for_user

        await sync_calendar_for_user(user_id)
    except Exception as sync_exc:
        logger.warning("Calendar sync failed after document processing: %s", sync_exc)

    return UnifiedUploadResponse(
        # Identifiers
        id=doc.id,
        registry_id=registry_id,
        vault_id=vault_id,
        overlay_record_ids=overlay_record_ids,
        filename=doc.filename,
        # Status
        status=doc.status.value,
        intake_status=intake_status,
        # Classification
        doc_type=doc.doc_type.value if doc.doc_type else None,
        confidence=doc.confidence,
        # Extracted data
        title=doc.title,
        summary=doc.summary,
        key_dates_count=len(doc.key_dates) if doc.key_dates else 0,
        key_parties_count=len(doc.key_parties) if doc.key_parties else 0,
        key_amounts_count=len(doc.key_amounts) if doc.key_amounts else 0,
        # Registry info
        is_duplicate=is_duplicate,
        content_hash=content_hash,
        integrity_verified=integrity_verified,
        forgery_score=forgery_score,
        requires_review=requires_review,
        # Legal
        law_references_count=len(doc.law_references) if doc.law_references else 0,
        matched_statutes=matched_statutes,
        # Intelligence
        urgency_level=urgency_level,
        action_items_count=action_items_count,
        # Metadata
        processed_at=utc_now().isoformat(),
        message=(
            "✅ Document processed from vault: analyzed, classified, cross-referenced, and written back to vault overlays"
            if extraction_overlay_written
            else "⚠️ Document processed from vault, but the extraction overlay could not be confirmed in user storage"
        ),
    )


@router.get("/", response_model=list[DocumentResponse])
async def list_documents(
    doc_type: str | None = Query(None, description="Filter by document type"),
    status: str | None = Query(None, description="Filter by status"),
    user: StorageUser = Depends(yellow_access),
):
    """List all documents for the authenticated user."""

    if not HAS_VAULT_SERVICE:
        raise HTTPException(status_code=503, detail="Vault service not available")

    user_id = user.user_id
    vault_service = get_vault_service()

    # Get documents from vault (DB-backed, SSOT)
    docs = await vault_service.get_user_documents(user_id, document_type=doc_type)

    # Filter by status if provided
    if status:
        docs = [d for d in docs if (d.processed and status == "processed") or (not d.processed and status == "pending")]

    return [
        DocumentResponse(
            id=d.vault_id,
            filename=d.filename,
            original_filename=d.filename,
            status="processed" if d.processed else "pending",
            doc_type=d.document_type,
            document_type=d.document_type,
            mime_type=d.mime_type,
            confidence=None,
            title=d.description,
            summary=d.description,
            uploaded_at=d.uploaded_at,
            analyzed_at=d.uploaded_at if d.processed else None,
            certificate_path=d.certificate_id,
        )
        for d in docs
    ]


@router.get("/{doc_id}", response_model=DocumentDetailResponse)
async def get_document(doc_id: str, user: StorageUser = Depends(green_access)):
    """Get detailed information about a document."""

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    # Get law references if not already set

    if doc.status == ProcessingStatus.CLASSIFIED and not doc.law_references:
        law_engine = get_law_engine()

        doc.law_references = law_engine.get_applicable_laws(
            doc_type=doc.doc_type.value if doc.doc_type else "unknown",
            doc_text=doc.full_text or "",
            doc_terms=doc.key_terms or [],
        )

    return DocumentDetailResponse(
        id=doc.id,
        filename=doc.filename,
        status=doc.status.value,
        doc_type=doc.doc_type.value if doc.doc_type else None,
        confidence=doc.confidence,
        title=doc.title,
        summary=doc.summary,
        uploaded_at=doc.uploaded_at.isoformat() if doc.uploaded_at else None,
        analyzed_at=doc.analyzed_at.isoformat() if doc.analyzed_at else None,
        key_dates=doc.key_dates,
        key_parties=doc.key_parties,
        key_amounts=doc.key_amounts,
        key_terms=doc.key_terms,
        law_references=doc.law_references,
    )


@router.post("/{doc_id}/reprocess")
async def reprocess_document(doc_id: str, user: StorageUser = Depends(green_access)):
    """Reprocess an existing document."""

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    doc = await pipeline.process(doc_id)

    # Auto-sync calendar with any newly-extracted deadlines.
    try:
        from app.services.calendar_sync import sync_calendar_for_user

        await sync_calendar_for_user(user.user_id)
    except Exception as sync_exc:
        logger.warning("Calendar sync failed after document reprocess: %s", sync_exc)

    return {"status": doc.status.value, "message": "Document reprocessed"}


# =============================================================================

# Document Intelligence Endpoints - World-Class Analysis

# =============================================================================


@router.get("/{doc_id}/intelligence", response_model=IntelligenceResponse)
async def get_document_intelligence_analysis(doc_id: str, user: StorageUser = Depends(yellow_access)):
    """

    Get full document intelligence analysis.



    This world-class analysis includes:

    - **Multi-layered classification** with reasoning chain

    - **Entity extraction** (dates, parties, amounts, case numbers, addresses)

    - **Legal reasoning** with Minnesota tenant law cross-references

    - **Timeline events** automatically extracted from dates

    - **Action items** with deadlines and legal basis

    - **Urgency assessment** with explanations

    - **Plain English explanation** of what the document means



    This is the most comprehensive analysis available.

    """

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    if doc.status != ProcessingStatus.CLASSIFIED:
        raise HTTPException(status_code=400, detail="Document must be processed first. Use /reprocess endpoint.")

    # Get intelligence analysis

    result = await pipeline.get_intelligence(doc_id)

    if not result:
        raise HTTPException(
            status_code=500, detail="Intelligence analysis failed. Document may not have extractable text."
        )

    return IntelligenceResponse(**result)


@router.get("/urgent/", response_model=list[UrgentDocumentResponse])
async def get_urgent_documents(user: StorageUser = Depends(yellow_access)):
    """

    Get all urgent documents requiring immediate attention.



    Returns documents with urgency level 'critical' or 'high', sorted by urgency.

    Each document includes action items with deadlines.

    """

    pipeline = get_document_pipeline()

    urgent = await pipeline.get_urgent_documents(user.user_id)

    return [UrgentDocumentResponse(**d) for d in urgent]


@router.post("/{doc_id}/analyze-intelligence")
async def analyze_document_intelligence(doc_id: str, user: StorageUser = Depends(yellow_access)):
    """

    Trigger fresh intelligence analysis for a document.



    Use this to get updated analysis after document changes or

    to refresh cached intelligence results.

    """

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    if doc.status != ProcessingStatus.CLASSIFIED:
        raise HTTPException(status_code=400, detail="Document must be processed first")

    # Force fresh analysis

    doc.intelligence_result = None

    result = await pipeline.get_intelligence(doc_id)

    if not result:
        raise HTTPException(status_code=500, detail="Analysis failed")

    return {
        "document_id": doc_id,
        "status": "analyzed",
        "urgency": result.get("urgency", {}),
        "action_count": len(result.get("insights", {}).get("action_items", [])),
        "message": "Intelligence analysis complete",
    }


class DocumentTextResponse(BaseModel):
    """Response for document text content."""

    doc_id: str

    filename: str

    text: str

    doc_type: str | None = None


class CategoryUpdateRequest(BaseModel):
    """Request to update document category."""

    doc_type: str


@router.get("/{doc_id}/text", response_model=DocumentTextResponse)
async def get_document_text(doc_id: str, user: StorageUser = Depends(yellow_access)):
    """Get the full text content of a document."""

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    if not doc.full_text:
        raise HTTPException(status_code=400, detail="Document has no extracted text. Reprocess the document first.")

    return DocumentTextResponse(
        doc_id=doc_id, filename=doc.filename, text=doc.full_text, doc_type=doc.doc_type.value if doc.doc_type else None
    )


@router.put("/{doc_id}/category")
async def update_document_category(
    doc_id: str, request: CategoryUpdateRequest, user: StorageUser = Depends(yellow_access)
):
    """Update the category/type of a document."""

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    # Validate document type

    valid_types = ["court_filing", "lease", "notice", "correspondence", "financial", "other"]

    if request.doc_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"Invalid document type. Must be one of: {', '.join(valid_types)}")

    # Update the document type

    try:
        new_type = DocumentType(request.doc_type)

        doc.doc_type = new_type

        return {"doc_id": doc_id, "doc_type": request.doc_type, "message": "Category updated successfully"}

    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid document type")


@router.get("/{doc_id}/view")
async def view_document(doc_id: str, user: StorageUser = Depends(yellow_access), db: AsyncSession = Depends(get_db)):
    """Serve a vault document inline without writing a server-side copy."""

    from fastapi.responses import Response

    vault_doc, content = await _read_owned_vault_content(doc_id, user, db)
    mime = _safe_media_type(vault_doc.mime_type)
    return Response(
        content=content,
        media_type=mime,
        headers={"Content-Disposition": _content_disposition("inline", vault_doc.filename)},
    )


@router.get("/{doc_id}/thumbnail")
async def thumbnail_document(
    doc_id: str, user: StorageUser = Depends(yellow_access), db: AsyncSession = Depends(get_db)
):
    """Return an image document inline; non-images have no thumbnail."""

    from fastapi.responses import Response

    vault_doc, content = await _read_owned_vault_content(doc_id, user, db)
    mime = _safe_media_type(vault_doc.mime_type)
    if not mime.startswith("image/"):
        raise HTTPException(status_code=404, detail="No thumbnail for non-image documents")

    return Response(
        content=content,
        media_type=mime,
        headers={"Content-Disposition": _content_disposition("inline", vault_doc.filename)},
    )


@router.get("/export/download")
async def export_documents(
    doc_type: str | None = Query(None, description="Filter by document type"),
    export_format: str = Query("zip", description="Export format: zip, json, or csv"),
    user: StorageUser = Depends(yellow_access),
    db: AsyncSession = Depends(get_db),
):
    """

    Export all user documents as a ZIP archive, JSON, or CSV.



    - **zip**: Downloads all documents as a ZIP file with metadata

    - **json**: Downloads document metadata as JSON

    - **csv**: Downloads document metadata as CSV

    """

    import csv
    import io
    import json
    import zipfile

    from fastapi.responses import StreamingResponse

    pipeline = get_document_pipeline()

    docs = pipeline.get_user_documents(user.user_id)

    # Filter by doc_type if specified

    if doc_type:
        docs = [d for d in docs if d.doc_type and d.doc_type.value == doc_type]

    if not docs:
        raise HTTPException(status_code=404, detail="No documents found to export")

    # Prepare document metadata

    doc_metadata = []

    for doc in docs:
        metadata = {
            "id": doc.id,
            "filename": doc.filename,
            "doc_type": doc.doc_type.value if doc.doc_type else "unknown",
            "status": doc.status.value if doc.status else "unknown",
            "title": doc.title or "",
            "summary": doc.summary or "",
            "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else "",
            "analyzed_at": doc.analyzed_at.isoformat() if doc.analyzed_at else "",
            "confidence": doc.confidence or 0,
        }

        # Add extracted data if available

        if hasattr(doc, "key_dates") and doc.key_dates:
            metadata["key_dates"] = doc.key_dates

        if hasattr(doc, "key_parties") and doc.key_parties:
            metadata["key_parties"] = doc.key_parties

        if hasattr(doc, "key_amounts") and doc.key_amounts:
            metadata["key_amounts"] = doc.key_amounts

        doc_metadata.append(metadata)

    timestamp = utc_now().strftime("%Y%m%d_%H%M%S")

    if export_format == "json":
        # Export as JSON

        json_content = json.dumps(
            {
                "export_date": utc_now().isoformat(),
                "user_id": user.user_id,
                "document_count": len(doc_metadata),
                "documents": doc_metadata,
            },
            indent=2,
        )

        return StreamingResponse(
            io.BytesIO(json_content.encode("utf-8")),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename=semptify_documents_{timestamp}.json"},
        )

    elif export_format == "csv":
        # Export as CSV

        output = io.StringIO()

        fieldnames = [
            "id",
            "filename",
            "doc_type",
            "status",
            "title",
            "summary",
            "uploaded_at",
            "analyzed_at",
            "confidence",
        ]

        writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")

        writer.writeheader()

        writer.writerows(doc_metadata)

        return StreamingResponse(
            io.BytesIO(output.getvalue().encode("utf-8")),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=semptify_documents_{timestamp}.csv"},
        )

    else:  # ZIP format (default)
        # Create ZIP in memory

        zip_buffer = io.BytesIO()

        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            # Add metadata file

            metadata_json = json.dumps(
                {
                    "export_date": utc_now().isoformat(),
                    "user_id": user.user_id,
                    "document_count": len(doc_metadata),
                    "documents": doc_metadata,
                },
                indent=2,
            )

            zip_file.writestr("_metadata.json", metadata_json)

            # Add each vault document without creating server-side files

            for doc in docs:
                if not getattr(doc, "vault_id", None):
                    continue

                doc_type_folder = doc.doc_type.value if doc.doc_type else "other"
                file_path_in_zip = f"{doc_type_folder}/{_archive_member_filename(doc.filename)}"

                try:
                    _vault_doc, content = await _read_owned_vault_content(doc.vault_id, user, db)
                    zip_file.writestr(file_path_in_zip, content)
                except Exception as e:
                    logger.error(f"Error adding {doc.filename} to ZIP: {e}")

        zip_buffer.seek(0)

        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename=semptify_documents_{timestamp}.zip"},
        )


@router.get("/{doc_id}/download")
async def download_document(
    doc_id: str, user: StorageUser = Depends(yellow_access), db: AsyncSession = Depends(get_db)
):
    """Download the original document bytes from the user's vault."""

    from fastapi.responses import Response

    vault_doc, content = await _read_owned_vault_content(doc_id, user, db)
    return Response(
        content=content,
        media_type=_safe_media_type(vault_doc.mime_type),
        headers={"Content-Disposition": _content_disposition("attachment", vault_doc.filename)},
    )


@router.get("/timeline/", response_model=list[TimelineEvent])
async def get_timeline(user: StorageUser = Depends(yellow_access)):
    """Get chronological timeline of all documents and events."""

    user_id = user.user_id

    pipeline = get_document_pipeline()

    events = pipeline.get_timeline(user_id)

    return [TimelineEvent(**e) for e in events]


@router.get("/summary/", response_model=SummaryResponse)
async def get_summary(user: StorageUser = Depends(yellow_access)):
    """Get summary statistics for the authenticated user's documents."""

    user_id = user.user_id

    pipeline = get_document_pipeline()

    summary = pipeline.get_summary(user_id)

    return SummaryResponse(**summary)


@router.get("/rights/", response_model=RightsResponse)
async def get_rights_summary(user: StorageUser = Depends(yellow_access)):
    """

    Get a summary of tenant rights based on uploaded documents.

    Analyzes documents and cross-references with tenant law.

    """

    user_id = user.user_id

    pipeline = get_document_pipeline()

    law_engine = get_law_engine()

    docs = pipeline.get_user_documents(user_id)

    classified_docs = [d for d in docs if d.status == ProcessingStatus.CLASSIFIED]

    if not classified_docs:
        return RightsResponse(
            categories_involved=[],
            your_rights=["Upload documents to see applicable rights"],
            important_deadlines=[],
            documents_analyzed=0,
        )

    rights = law_engine.get_rights_summary(user_id, classified_docs)

    return RightsResponse(**rights)


# =============================================================================

# Law Reference Endpoints

# =============================================================================


@router.get("/laws/", response_model=list[dict])
async def list_laws(category: str | None = Query(None, description="Filter by category")):
    """List all law references in the system."""

    law_engine = get_law_engine()

    if category:
        from app.services.law_engine import LawCategory

        try:
            cat = LawCategory(category)

            laws = law_engine.get_laws_by_category(cat)

        except ValueError:
            laws = law_engine.get_all_laws()

    else:
        laws = law_engine.get_all_laws()

    return [law.to_dict() for law in laws]


@router.get("/laws/{law_id}")
async def get_law(law_id: str):
    """Get details about a specific law reference."""

    law_engine = get_law_engine()

    law = law_engine.get_law(law_id)

    if not law:
        raise HTTPException(status_code=404, detail="Law reference not found")

    return law.to_dict()


# =============================================================================

# Event Extraction & Auto-Timeline

# =============================================================================


class ExtractedEventResponse(BaseModel):
    """A single extracted event from a document."""

    date: str

    event_type: str

    title: str

    description: str

    confidence: float

    is_deadline: bool

    source_text: str


class ExtractEventsResponse(BaseModel):
    """Response with all extracted events from a document."""

    doc_id: str

    doc_type: str | None

    events: list[ExtractedEventResponse]

    total_events: int


class AutoTimelineRequest(BaseModel):
    """Request to auto-populate timeline from document."""

    min_confidence: float = 0.7

    include_existing: bool = False


class AutoTimelineResponse(BaseModel):
    """Response after auto-populating timeline."""

    doc_id: str

    events_created: int

    events_skipped: int

    events: list[dict]


@router.get("/{doc_id}/events", response_model=ExtractEventsResponse)
async def extract_document_events(
    doc_id: str,
    min_confidence: float = Query(0.5, ge=0.0, le=1.0, description="Minimum confidence threshold"),
    user: StorageUser = Depends(yellow_access),
):
    """

    Extract dated events from a document.



    Analyzes the document text and extracts all dates with their context,

    classifying them as:

    - notice: Notice served, vacate deadlines

    - court: Filings, hearings, trials

    - payment: Rent due, payments made

    - maintenance: Inspections, repairs

    - communication: Letters sent/received

    - other: Lease dates, move-in/out



    Returns events sorted by date with confidence scores.

    """

    from .service import get_event_extractor

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    if not doc.full_text:
        raise HTTPException(status_code=400, detail="Document has no extracted text. Reprocess the document first.")

    extractor = get_event_extractor()

    events = extractor.extract_events(text=doc.full_text, doc_type=doc.doc_type.value if doc.doc_type else "unknown")

    # Filter by confidence

    events = [e for e in events if e.confidence >= min_confidence]

    return ExtractEventsResponse(
        doc_id=doc_id,
        doc_type=doc.doc_type.value if doc.doc_type else None,
        events=[
            ExtractedEventResponse(
                date=e.date.isoformat(),
                event_type=e.event_type,
                title=e.title,
                description=e.description,
                confidence=e.confidence,
                is_deadline=e.is_deadline,
                source_text=e.source_text,
            )
            for e in events
        ],
        total_events=len(events),
    )


@router.post("/{doc_id}/auto-timeline", response_model=AutoTimelineResponse)
async def auto_populate_timeline(
    doc_id: str, request: AutoTimelineRequest = AutoTimelineRequest(), user: StorageUser = Depends(yellow_access)
):
    """

    Automatically create timeline events from a document.



    Extracts all dated events from the document and adds them to the

    user's timeline. Links each event back to the source document.



    Use this after uploading a document to automatically build your

    case timeline with minimal interaction.

    """

    from app.services.timeline_store import create_event, list_events

    from .service import get_event_extractor

    pipeline = get_document_pipeline()

    doc = pipeline.get_document(doc_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied")

    if not doc.full_text:
        raise HTTPException(status_code=400, detail="Document has no extracted text. Reprocess the document first.")

    # Extract events

    extractor = get_event_extractor()

    events = extractor.extract_events(text=doc.full_text, doc_type=doc.doc_type.value if doc.doc_type else "unknown")

    # Filter by confidence

    events = [e for e in events if e.confidence >= request.min_confidence]

    events_created = 0

    events_skipped = 0

    created_events = []

    existing_events = await list_events(user)
    for event in events:
        # Check if similar event already exists (same date, type, doc)

        if not request.include_existing:
            if any(
                e.document_id == doc_id and e.event_date == event.date and e.event_type == event.event_type
                for e in existing_events
            ):
                events_skipped += 1

                continue

        # Create timeline event

        db_event = await create_event(
            user,
            event_type=event.event_type,
            title=f"{event.title} ({doc.filename})",
            description=event.description,
            event_date=event.date,
            document_id=doc_id,
            is_evidence=event.is_deadline,  # Mark deadlines as evidence
        )
        existing_events.append(db_event)

        events_created += 1

        created_events.append(
            {
                "id": db_event.id,
                "date": event.date.isoformat(),
                "event_type": event.event_type,
                "title": db_event.title,
                "description": event.description,
                "is_deadline": event.is_deadline,
                "confidence": event.confidence,
            }
        )

    return AutoTimelineResponse(
        doc_id=doc_id, events_created=events_created, events_skipped=events_skipped, events=created_events
    )


@router.post("/auto-timeline-all", response_model=dict)
async def auto_timeline_all_documents(
    min_confidence: float = Query(0.7, ge=0.0, le=1.0), user: StorageUser = Depends(yellow_access)
):
    """

    Extract events from ALL user documents and populate timeline.



    Processes every analyzed document and creates timeline events.

    Useful for building a complete case timeline in one action.

    """

    from app.services.timeline_store import create_event, list_events

    from .service import get_event_extractor

    pipeline = get_document_pipeline()

    docs = pipeline.get_user_documents(user.user_id)

    # Only process analyzed documents

    docs = [d for d in docs if d.status == ProcessingStatus.CLASSIFIED and d.full_text]

    if not docs:
        return {"message": "No analyzed documents found", "documents_processed": 0, "total_events_created": 0}

    extractor = get_event_extractor()

    total_created = 0

    total_skipped = 0

    docs_processed = 0

    existing_events = await list_events(user)
    for doc in docs:
        events = extractor.extract_events(
            text=doc.full_text, doc_type=doc.doc_type.value if doc.doc_type else "unknown"
        )

        events = [e for e in events if e.confidence >= min_confidence]

        for event in events:
            # Check for existing

            if any(
                e.document_id == doc.id and e.event_date == event.date and e.event_type == event.event_type
                for e in existing_events
            ):
                total_skipped += 1

                continue

            db_event = await create_event(
                user,
                event_type=event.event_type,
                title=f"{event.title} ({doc.filename})",
                description=event.description,
                event_date=event.date,
                document_id=doc.id,
                is_evidence=event.is_deadline,
            )
            existing_events.append(db_event)

            total_created += 1

        docs_processed += 1

    return {
        "message": "Timeline populated from all documents",
        "documents_processed": docs_processed,
        "total_events_created": total_created,
        "events_skipped": total_skipped,
    }


# =============================================================================

# Document Recognition Training Endpoints

# =============================================================================


class CorrectionRequest(BaseModel):
    """Request to correct a document classification."""

    document_id: str

    correct_type: str

    user_notes: str | None = ""


class ConfirmationRequest(BaseModel):
    """Request to confirm a correct classification."""

    document_id: str


@router.post("/train/correct")
async def correct_classification(correction: CorrectionRequest, user: StorageUser = Depends(yellow_access)):
    """

    Submit a correction when the system misclassified a document.



    This helps train the recognition engine to be more accurate.

    """

    from .service import get_training_service

    pipeline = get_document_pipeline()

    doc = await pipeline.get_document(correction.document_id, user.user_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    training = get_training_service()

    example = training.record_correction(
        document_text=doc.content or "",
        document_filename=doc.filename,
        predicted_type=doc.doc_type.value if doc.doc_type else "unknown",
        predicted_confidence=doc.confidence or 0.0,
        correct_type=correction.correct_type,
        user_notes=correction.user_notes or "",
        user_id=user.user_id,
    )

    return {
        "message": "Thank you! Your correction helps improve document recognition.",
        "training_id": example.id,
        "previous_type": doc.doc_type.value if doc.doc_type else "unknown",
        "corrected_type": correction.correct_type,
    }


@router.post("/train/confirm")
async def confirm_classification(confirmation: ConfirmationRequest, user: StorageUser = Depends(yellow_access)):
    """

    Confirm that the system correctly classified a document.



    This reinforces correct patterns in the recognition engine.

    """

    from .service import get_training_service

    pipeline = get_document_pipeline()

    doc = await pipeline.get_document(confirmation.document_id, user.user_id)

    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    training = get_training_service()

    training.record_confirmation(
        document_text=doc.content or "",
        document_filename=doc.filename,
        predicted_type=doc.doc_type.value if doc.doc_type else "unknown",
        predicted_confidence=doc.confidence or 0.0,
        user_id=user.user_id,
    )

    return {
        "message": "Classification confirmed! This helps reinforce accurate recognition.",
        "document_type": doc.doc_type.value if doc.doc_type else "unknown",
    }


@router.get("/train/stats")
async def get_training_stats():
    """

    Get statistics about document recognition training.



    Shows accuracy rate, common mistakes, and learned patterns.

    """

    from .service import get_training_service

    training = get_training_service()

    return training.get_training_stats()


@router.get("/train/patterns")
async def get_learned_patterns():
    """

    Get the learned patterns from user corrections.



    These patterns are used to adjust keyword weights and improve recognition.

    """

    from .service import get_training_service

    training = get_training_service()

    return {
        "adjustments": training.get_weight_adjustments(),
        "boosted_count": len(training.learned_patterns.get("boosted_keywords", {})),
        "suppressed_count": len(training.learned_patterns.get("suppressed_patterns", {})),
    }
