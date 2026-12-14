"""
Document Distributor Service
Automatically distributes processed-document receipt notifications to all
Semptify modules:
- Briefcase (folder organization)
- Form Data (case information extraction)
- Court Packet (evidence organization)

Zero-possession boundary: this service does not retain tenant document content
in process memory. Read APIs rehydrate transient views from the tenant-owned
vault manifest and DOCUMENT_EXTRACTION overlays on demand. Distribution events
carry receipt metadata only; vault overlays are the durable data channel.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from app.core.event_bus import Event, EventType, event_bus
from app.core.log_redaction import safe_exception_log_details
from app.core.module_contracts import FunctionGroupContract, register_function_group
from app.core.utc import parse_iso, utc_now

logger = logging.getLogger(__name__)


class DocumentCategory(StrEnum):
    """Document categories for briefcase organization"""

    EVIDENCE = "evidence"
    COURT = "court"
    CORRESPONDENCE = "correspondence"
    FINANCIAL = "financial"
    LEASE = "lease"
    OTHER = "other"


@dataclass
class DistributedDocument:
    """A transient document view rehydrated for one consumer request"""

    # Core identifiers
    document_id: str
    registry_id: str | None = None
    user_id: str = ""

    # File info
    filename: str = ""
    mime_type: str = ""
    file_size: int = 0
    storage_path: str | None = None
    content_hash: str | None = None

    # Classification
    doc_type: str | None = None
    category: DocumentCategory = DocumentCategory.OTHER
    confidence: float = 0.0

    # Extracted data
    title: str | None = None
    summary: str | None = None

    # Key data points
    key_dates: list[dict[str, Any]] = None
    key_parties: list[dict[str, Any]] = None
    key_amounts: list[dict[str, Any]] = None
    key_terms: list[str] = None
    case_numbers: list[str] = None

    # Legal references
    law_references: list[dict[str, Any]] = None
    matched_statutes: list[str] = None

    # Intelligence
    urgency_level: str | None = None
    action_items: list[dict[str, Any]] = None
    timeline_events: list[dict[str, Any]] = None

    # Registry status
    is_duplicate: bool = False
    integrity_verified: bool = False
    forgery_score: float = 0.0
    requires_review: bool = False

    # Timestamps
    uploaded_at: datetime | None = None
    processed_at: datetime | None = None

    def __post_init__(self):
        if self.key_dates is None:
            self.key_dates = []
        if self.key_parties is None:
            self.key_parties = []
        if self.key_amounts is None:
            self.key_amounts = []
        if self.key_terms is None:
            self.key_terms = []
        if self.case_numbers is None:
            self.case_numbers = []
        if self.law_references is None:
            self.law_references = []
        if self.matched_statutes is None:
            self.matched_statutes = []
        if self.action_items is None:
            self.action_items = []
        if self.timeline_events is None:
            self.timeline_events = []

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "registry_id": self.registry_id,
            "user_id": self.user_id,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "file_size": self.file_size,
            "storage_path": self.storage_path,
            "content_hash": self.content_hash,
            "doc_type": self.doc_type,
            "category": self.category.value if isinstance(self.category, DocumentCategory) else self.category,
            "confidence": self.confidence,
            "title": self.title,
            "summary": self.summary,
            "key_dates": self.key_dates,
            "key_parties": self.key_parties,
            "key_amounts": self.key_amounts,
            "key_terms": self.key_terms,
            "case_numbers": self.case_numbers,
            "law_references": self.law_references,
            "matched_statutes": self.matched_statutes,
            "urgency_level": self.urgency_level,
            "action_items": self.action_items,
            "timeline_events": self.timeline_events,
            "is_duplicate": self.is_duplicate,
            "integrity_verified": self.integrity_verified,
            "forgery_score": self.forgery_score,
            "requires_review": self.requires_review,
            "uploaded_at": self.uploaded_at.isoformat() if self.uploaded_at else None,
            "processed_at": self.processed_at.isoformat() if self.processed_at else None,
        }

    def to_briefcase_format(self) -> dict[str, Any]:
        """Convert to briefcase document format"""
        return {
            "id": self.document_id,
            "registry_id": self.registry_id,
            "name": self.filename,
            "type": self._get_file_type(),
            "size": self.file_size,
            "mime_type": self.mime_type,
            "folder_id": self._get_briefcase_folder(),
            "category": self.category.value,
            "doc_type": self.doc_type,
            "title": self.title,
            "summary": self.summary,
            "tags": self._generate_tags(),
            "starred": self.urgency_level in ["critical", "high"],
            "uploaded_at": self.uploaded_at.isoformat() if self.uploaded_at else None,
            "processed_at": self.processed_at.isoformat() if self.processed_at else None,
            "metadata": {
                "key_dates_count": len(self.key_dates),
                "key_parties_count": len(self.key_parties),
                "key_amounts_count": len(self.key_amounts),
                "law_refs_count": len(self.law_references),
                "urgency_level": self.urgency_level,
                "requires_review": self.requires_review,
            },
        }

    def to_form_data_format(self) -> dict[str, Any]:
        """Convert to form data format for case info extraction"""
        return {
            "id": self.document_id,
            "filename": self.filename,
            "type": self.doc_type,
            "uploaded": self.uploaded_at.isoformat() if self.uploaded_at else "",
            "description": self.summary or "",
            "extracted_dates": self.key_dates,
            "extracted_parties": self.key_parties,
            "extracted_amounts": self.key_amounts,
            "case_numbers": self.case_numbers,
            "key_terms": self.key_terms,
            "urgency_level": self.urgency_level,
            "action_items": self.action_items,
        }

    def to_court_packet_format(self) -> dict[str, Any]:
        """Convert to court packet evidence format"""
        return {
            "id": self.document_id,
            "registry_id": self.registry_id,
            "name": self.filename,
            "type": self._get_file_type(),
            "category": self._get_court_category(),
            "doc_type": self.doc_type,
            "title": self.title,
            "summary": self.summary,
            "is_evidence": self.category == DocumentCategory.EVIDENCE,
            "starred": self.urgency_level in ["critical", "high"],
            "integrity_verified": self.integrity_verified,
            "content_hash": self.content_hash,
            "key_dates": self.key_dates,
            "key_parties": self.key_parties,
            "key_amounts": self.key_amounts,
            "law_references": self.law_references,
            "timeline_events": self.timeline_events,
        }

    def _get_file_type(self) -> str:
        """Get file type from mime type"""
        type_map = {
            "application/pdf": "pdf",
            "image/jpeg": "image",
            "image/png": "image",
            "image/gif": "image",
            "application/msword": "word",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "word",
            "text/plain": "text",
        }
        return type_map.get(self.mime_type, "other")

    def _get_briefcase_folder(self) -> str:
        """Determine appropriate briefcase folder"""
        if self.doc_type in ["court_summons", "court_complaint", "court_filing", "court_order", "motion", "affidavit"]:
            return "court"
        elif self.doc_type in ["photo_evidence", "video_evidence"]:
            return "evidence"
        elif self.doc_type in ["email_communication", "text_message", "letter"]:
            return "correspondence"
        elif self.doc_type in ["receipt", "payment_record", "bank_statement", "utility_bill"]:
            return "financial"
        elif self.doc_type in ["eviction_notice", "notice_to_quit", "rent_increase_notice", "late_fee_notice"]:
            return "court"  # Notices are court-related
        return "root"

    def _get_court_category(self) -> str:
        """Determine court packet category"""
        if self.doc_type in ["photo_evidence", "video_evidence"]:
            return "evidence_photos"
        elif self.doc_type in [
            "court_summons",
            "court_complaint",
            "court_filing",
            "court_order",
            "eviction_notice",
            "notice_to_quit",
        ]:
            return "legal_documents"
        elif self.doc_type in ["email_communication", "text_message", "letter"]:
            return "communications"
        elif self.doc_type in ["receipt", "payment_record", "bank_statement"]:
            return "financial"
        return "other"

    def _generate_tags(self) -> list[str]:
        """Generate tags based on document content"""
        tags = []

        if self.doc_type:
            tags.append(self.doc_type.replace("_", " ").title())

        if self.urgency_level == "critical":
            tags.append("Urgent")

        if self.category == DocumentCategory.EVIDENCE:
            tags.append("Evidence")

        if self.category == DocumentCategory.COURT:
            tags.append("Court")

        if len(self.key_amounts) > 0:
            tags.append("Financial")

        if self.requires_review:
            tags.append("Review Needed")

        return tags[:5]  # Limit to 5 tags


class DocumentDistributor:
    """
    Central service for document-distribution receipts and transient reads.

    When a document is uploaded and processed via unified upload, this service:
    1. Receives only stable document metadata
    2. Emits receipt-only notifications for consuming modules
    3. Rehydrates module-specific document views from tenant-owned vault data
    4. Retains no tenant document content in process memory
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        # Subscribe to document events
        self._setup_event_listeners()

        self._initialized = True
        logger.info("DocumentDistributor initialized")

    def _setup_event_listeners(self):
        """Set up event bus listeners"""
        try:
            event_bus.subscribe(EventType.DOCUMENT_FULLY_PROCESSED, self._on_document_processed)
            logger.info("DocumentDistributor subscribed to events")
        except Exception as e:
            logger.warning(f"Failed to set up event listeners: {e}")

    def _on_document_processed(self, event: Event):
        """Handle document processed events"""
        try:
            if event.source == "document_distributor":
                return
            doc_id = event.data.get("document_id") or event.data.get("doc_id")
            if not doc_id:
                return
            user_id = event.user_id or event.data.get("user_id") or ""
            doc_type = event.data.get("doc_type")
            doc = DistributedDocument(
                document_id=doc_id,
                registry_id=event.data.get("registry_id"),
                user_id=user_id,
                doc_type=doc_type,
                category=self._determine_category(doc_type),
                processed_at=utc_now(),
            )
            self._emit_distribution_events(doc, include_completion=False)
        except Exception as e:
            logger.error(f"Error handling document processed event: {e}")

    def distribute_document(
        self,
        document_id: str,
        user_id: str,
        registry_id: str | None = None,
        doc_type: str | None = None,
        confidence: float = 0.0,
    ) -> DistributedDocument:
        """
        Distribute a processed document receipt to all Semptify modules.

        This is the main entry point called after unified upload processing.
        Extraction content is deliberately not accepted here: the tenant-owned
        extraction overlay is the durable data channel.
        """
        # Determine category from doc_type
        category = self._determine_category(doc_type)

        # Create a transient metadata-only distribution receipt
        doc = DistributedDocument(
            document_id=document_id,
            registry_id=registry_id,
            user_id=user_id,
            doc_type=doc_type,
            category=category,
            confidence=confidence,
            uploaded_at=utc_now(),
            processed_at=utc_now(),
        )

        # Emit distribution events
        self._emit_distribution_events(doc)

        logger.info(f"Distributed document {document_id} receipt to all modules")
        return doc

    def _determine_category(self, doc_type: str | None) -> DocumentCategory:
        """Determine document category from type"""
        if not doc_type:
            return DocumentCategory.OTHER

        court_types = [
            "court_summons",
            "court_complaint",
            "court_filing",
            "court_order",
            "eviction_notice",
            "notice_to_quit",
            "motion",
            "affidavit",
        ]
        evidence_types = ["photo_evidence", "video_evidence", "inspection_report"]
        correspondence_types = ["email_communication", "text_message", "letter", "repair_request", "repair_response"]
        financial_types = [
            "receipt",
            "payment_record",
            "bank_statement",
            "utility_bill",
            "rent_increase_notice",
            "late_fee_notice",
        ]
        lease_types = [
            "lease",
            "lease_amendment",
            "move_in_checklist",
            "move_out_checklist",
            "security_deposit_receipt",
            "security_deposit_itemization",
        ]

        if doc_type in court_types:
            return DocumentCategory.COURT
        elif doc_type in evidence_types:
            return DocumentCategory.EVIDENCE
        elif doc_type in correspondence_types:
            return DocumentCategory.CORRESPONDENCE
        elif doc_type in financial_types:
            return DocumentCategory.FINANCIAL
        elif doc_type in lease_types:
            return DocumentCategory.LEASE

        return DocumentCategory.OTHER

    def _receipt_payload(self, doc: DistributedDocument, *, status: str) -> dict[str, Any]:
        """Build the receipt metadata modules may see without tenant content."""
        return {
            "document_id": doc.document_id,
            "registry_id": doc.registry_id,
            "user_id": doc.user_id,
            "doc_type": doc.doc_type,
            "category": doc.category.value if isinstance(doc.category, DocumentCategory) else doc.category,
            "status": status,
        }

    def _emit_distribution_events(self, doc: DistributedDocument, *, include_completion: bool = True):
        """Emit receipt-only events to notify all modules"""
        try:
            ready_payload = self._receipt_payload(doc, status="ready")

            # Event for Briefcase
            event_bus.publish_sync(
                EventType.DOCUMENT_READY_FOR_BRIEFCASE,
                ready_payload,
                source="document_distributor",
                user_id=doc.user_id,
            )

            # Event for Form Data
            event_bus.publish_sync(
                EventType.DOCUMENT_READY_FOR_FORMS,
                ready_payload,
                source="document_distributor",
                user_id=doc.user_id,
            )

            # Event for Court Packet
            event_bus.publish_sync(
                EventType.DOCUMENT_READY_FOR_COURT_PACKET,
                ready_payload,
                source="document_distributor",
                user_id=doc.user_id,
            )

            # General fully processed event
            if include_completion:
                event_bus.publish_sync(
                    EventType.DOCUMENT_FULLY_PROCESSED,
                    self._receipt_payload(doc, status="processed"),
                    source="document_distributor",
                    user_id=doc.user_id,
                )

            logger.debug(f"Emitted distribution receipt events for {doc.document_id}")
        except Exception as e:
            logger.error(f"Error emitting distribution events: {e}")

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        """Parse a vault timestamp without failing the document read."""
        if isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not value:
            return None
        try:
            return parse_iso(value)
        except (TypeError, ValueError):
            return None

    async def _fetch_extraction_payload(self, vault_doc, user_id: str) -> dict[str, Any]:
        """Fetch the DOCUMENT_EXTRACTION payload through Document Center's public surface."""
        try:
            from app.modules.document_center.public import extraction_overlay_payload, fetch_vault_overlays

            overlays = await fetch_vault_overlays(vault_doc, user_id)
            payload = extraction_overlay_payload(overlays)
            return payload if isinstance(payload, dict) else {}
        except Exception as exc:
            logger.debug(
                "document_distributor: extraction overlay read failed for user=%s: %s",
                user_id[:8],
                safe_exception_log_details(exc),
            )
            return {}

    async def _fetch_extraction_payload_map(self, vault_docs: list, user_id: str) -> dict[str, dict[str, Any]] | None:
        """Fetch extraction payloads for many vault documents with one registry read per provider.

        Returns None when the batched overlay path itself is unavailable, so the
        caller can fall back to the per-document Document Center read. An empty
        dict is a successful batch result meaning no overlays were found.
        """
        if not vault_docs:
            return {}

        try:
            from app.core.auto_refresh import ensure_valid_token
            from app.core.database import get_db_session
            from app.core.overlay_types import OverlayType
            from app.services.storage import get_provider
            from app.services.unified_overlay_manager import get_unified_overlay_manager

            access_token = None
            async with get_db_session() as db:
                _, token_obj, _ = await ensure_valid_token(user_id, db)
                access_token = token_obj.access_token if token_obj else None
            if not access_token:
                return None

            docs_by_provider: dict[str, list] = {}
            for vault_doc in vault_docs:
                provider_code = getattr(vault_doc, "storage_provider", None) or "google_drive"
                docs_by_provider.setdefault(provider_code, []).append(vault_doc)

            payload_map: dict[str, dict[str, Any]] = {}
            any_provider_success = False
            any_provider_failure = False
            for provider_code, provider_docs in docs_by_provider.items():
                try:
                    storage = get_provider(provider_code, access_token=access_token)
                    manager = await get_unified_overlay_manager(storage, user_id)
                    response = await manager.get_overlays(overlay_type=OverlayType.DOCUMENT_EXTRACTION)
                    if not response.success:
                        any_provider_failure = True
                        continue
                    any_provider_success = True

                    overlays_by_document: dict[str, dict[str, Any]] = {}
                    for overlay in response.overlays or []:
                        document_key = getattr(overlay, "document_id", None)
                        overlay_payload = getattr(overlay, "payload", None)
                        if document_key and isinstance(overlay_payload, dict):
                            overlays_by_document.setdefault(document_key, overlay_payload)

                    for vault_doc in provider_docs:
                        document_key = getattr(vault_doc, "safe_filename", None) or getattr(vault_doc, "filename", "")
                        payload_map[vault_doc.vault_id] = overlays_by_document.get(document_key, {})
                except Exception as exc:
                    any_provider_failure = True
                    logger.debug(
                        "document_distributor: batch overlay read failed for user=%s provider=%s: %s",
                        user_id[:8],
                        provider_code,
                        safe_exception_log_details(exc),
                    )

            # Batch results are all-or-nothing. A partial provider failure must
            # not masquerade as an empty overlay for documents in that provider.
            if any_provider_failure:
                return None
            return payload_map if any_provider_success else None
        except Exception as exc:
            logger.debug(
                "document_distributor: batch overlay setup failed for user=%s: %s",
                user_id[:8],
                safe_exception_log_details(exc),
            )
            return None

    async def _analyze_intelligence(self, text: str, filename: str, document_id: str) -> dict[str, Any]:
        """Derive missing intelligence transiently from overlay text.

        Canonical process/first-read overlays are descriptive-only. Some legacy
        overlays may already carry urgency/action/timeline/case-number fields;
        this local deterministic recomputation is the compatibility fallback
        for descriptive-only or sparse overlays and persists nothing here.
        """
        if not text or not text.strip():
            return {}

        def _run_analysis():
            from app.services.document_intelligence import DocumentIntelligenceService

            return asyncio.run(
                DocumentIntelligenceService().analyze(
                    text=text,
                    filename=filename,
                    document_id=document_id,
                )
            )

        try:
            result = await asyncio.to_thread(_run_analysis)
            if hasattr(result, "to_dict"):
                return result.to_dict()
        except Exception as exc:
            logger.debug(
                "document_distributor: transient intelligence analysis failed: %s",
                safe_exception_log_details(exc),
            )
        return {}

    @staticmethod
    def _normalize_extracted_items(items: list[dict[str, Any]] | None, *, kind: str) -> list[dict[str, Any]]:
        """Normalize overlay/intelligence item shapes for existing module consumers."""
        normalized = []
        for item in items or []:
            if not isinstance(item, dict):
                normalized.append({"value": item})
                continue
            copy = dict(item)
            label = copy.get("type") or copy.get("description") or copy.get("label") or copy.get("role")
            if label and "type" not in copy:
                copy["type"] = label
            if kind == "date" and "value" not in copy and copy.get("date") is not None:
                copy["value"] = copy.get("date")
            elif kind == "amount" and "value" not in copy and copy.get("amount") is not None:
                copy["value"] = copy.get("amount")
            normalized.append(copy)
        return normalized

    async def _law_reference_fields(
        self,
        payload: dict[str, Any],
        *,
        text: str,
        doc_type: str | None,
        key_terms: list[str],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Use stored law references when present, otherwise derive them transiently."""
        law_references = payload.get("law_references") or []
        if not law_references and text:
            try:
                def _match_laws():
                    from app.services.law_engine import get_law_engine

                    return get_law_engine().get_applicable_laws(
                        doc_type=doc_type or "unknown",
                        doc_text=text,
                        doc_terms=key_terms,
                    )

                law_references = await asyncio.to_thread(_match_laws)
            except Exception as exc:
                logger.debug(
                    "document_distributor: transient law matching failed: %s",
                    safe_exception_log_details(exc),
                )
                law_references = []

        matched_statutes = payload.get("matched_statutes") or [
            ref.get("statute", ref.get("title", ""))[:50] for ref in (law_references or [])[:5]
        ]
        return law_references or [], matched_statutes or []

    async def _hydrate_vault_document(
        self, vault_doc, user_id: str, *, payload: dict[str, Any] | None = None
    ) -> DistributedDocument | None:
        """Build one transient distributed-document view from tenant-owned vault state."""
        if payload is None:
            payload = await self._fetch_extraction_payload(vault_doc, user_id)

        # Unprocessed vault rows are not distribution results. A row with an
        # extraction overlay is included even if its processed flag lags behind.
        if not payload and not getattr(vault_doc, "processed", False):
            return None

        text = str(payload.get("text") or "")
        filename = getattr(vault_doc, "filename", None) or getattr(vault_doc, "safe_filename", "") or ""
        intelligence_overlay_keys = (
            "title",
            "summary",
            "dates",
            "amounts",
            "parties",
            "key_terms",
            "case_numbers",
            "urgency_level",
            "action_items",
            "timeline_events",
        )
        needs_intelligence = bool(text) and any(key not in payload for key in intelligence_overlay_keys)
        intelligence = await self._analyze_intelligence(text, filename, vault_doc.vault_id) if needs_intelligence else {}
        classification = intelligence.get("classification", {})
        understanding = intelligence.get("understanding", {})
        urgency = intelligence.get("urgency", {})
        extracted = intelligence.get("extracted_data", {})
        insights = intelligence.get("insights", {})

        doc_type = payload.get("document_type") or getattr(vault_doc, "document_type", None) or classification.get(
            "document_type"
        )
        key_terms = payload.get("key_terms") or extracted.get("terms") or []
        law_references, matched_statutes = await self._law_reference_fields(
            payload,
            text=text,
            doc_type=doc_type,
            key_terms=key_terms,
        )

        payload_case_numbers = payload.get("case_numbers") or []
        intelligence_case_numbers = extracted.get("case_numbers") or []
        case_numbers = list(dict.fromkeys([*payload_case_numbers, *intelligence_case_numbers]))

        verification_state = getattr(vault_doc, "verification_state", "unverified")
        confidence = payload.get("document_type_confidence")
        if confidence is None:
            confidence = classification.get("confidence") or 0.0

        key_dates = self._normalize_extracted_items(
            payload.get("dates") or extracted.get("dates") or [], kind="date"
        )
        key_parties = self._normalize_extracted_items(
            payload.get("parties") or extracted.get("parties") or [], kind="party"
        )
        key_amounts = self._normalize_extracted_items(
            payload.get("amounts") or extracted.get("amounts") or [], kind="amount"
        )

        return DistributedDocument(
            document_id=vault_doc.vault_id,
            registry_id=getattr(vault_doc, "registry_id", None),
            user_id=user_id,
            filename=filename,
            mime_type=getattr(vault_doc, "mime_type", "") or "",
            file_size=getattr(vault_doc, "file_size", 0) or 0,
            storage_path=getattr(vault_doc, "storage_path", None),
            content_hash=getattr(vault_doc, "sha256_hash", None),
            doc_type=doc_type,
            category=self._determine_category(doc_type),
            confidence=confidence or 0.0,
            title=payload.get("title") or understanding.get("title"),
            summary=payload.get("summary") or understanding.get("summary"),
            key_dates=key_dates,
            key_parties=key_parties,
            key_amounts=key_amounts,
            key_terms=key_terms,
            case_numbers=case_numbers,
            law_references=law_references,
            matched_statutes=matched_statutes,
            urgency_level=payload.get("urgency_level") or urgency.get("level"),
            action_items=(
                payload["action_items"] if "action_items" in payload else insights.get("action_items") or []
            ),
            timeline_events=(
                payload["timeline_events"] if "timeline_events" in payload else insights.get("timeline_events") or []
            ),
            is_duplicate=False,
            integrity_verified=getattr(vault_doc, "integrity_status", None) == "verified",
            forgery_score=0.0,
            requires_review=verification_state in {"in_review", "mismatched"},
            uploaded_at=self._parse_datetime(getattr(vault_doc, "uploaded_at", None)),
            processed_at=self._parse_datetime(payload.get("extracted_at")),
        )

    async def get_document(self, document_id: str, user_id: str) -> DistributedDocument | None:
        """Get a transient distributed document view by vault document ID"""
        try:
            from app.services.vault_upload_service import get_vault_service

            vault_doc = await get_vault_service().get_document(owner_user_id=user_id, vault_id=document_id)
            if not vault_doc or getattr(vault_doc, "user_id", user_id) != user_id:
                return None
            return await self._hydrate_vault_document(vault_doc, user_id)
        except Exception as exc:
            logger.warning(
                "document_distributor: document read failed for user=%s: %s",
                user_id[:8],
                safe_exception_log_details(exc),
            )
            return None

    async def get_user_documents(self, user_id: str) -> list[DistributedDocument]:
        """Get all transient distributed document views for a user"""
        try:
            from app.services.vault_upload_service import get_vault_service

            vault_docs = await get_vault_service().get_user_documents(user_id)
        except Exception as exc:
            logger.warning(
                "document_distributor: vault document list failed for user=%s: %s",
                user_id[:8],
                safe_exception_log_details(exc),
            )
            return []

        payload_map = await self._fetch_extraction_payload_map(vault_docs, user_id)
        use_batch_payloads = payload_map is not None

        documents: list[DistributedDocument] = []
        for vault_doc in vault_docs:
            try:
                if use_batch_payloads:
                    doc = await self._hydrate_vault_document(
                        vault_doc,
                        user_id,
                        payload=payload_map.get(vault_doc.vault_id, {}),
                    )
                else:
                    doc = await self._hydrate_vault_document(vault_doc, user_id)
            except Exception as exc:
                logger.debug(
                    "document_distributor: skipped unreadable vault document for user=%s: %s",
                    user_id[:8],
                    safe_exception_log_details(exc),
                )
                continue
            if doc is not None:
                documents.append(doc)
        return documents

    async def get_briefcase_documents(
        self, user_id: str, *, documents: list[DistributedDocument] | None = None
    ) -> list[dict[str, Any]]:
        """Get all documents formatted for briefcase"""
        docs = documents if documents is not None else await self.get_user_documents(user_id)
        return [doc.to_briefcase_format() for doc in docs]

    async def get_form_data_documents(
        self, user_id: str, *, documents: list[DistributedDocument] | None = None
    ) -> list[dict[str, Any]]:
        """Get all documents formatted for form data"""
        docs = documents if documents is not None else await self.get_user_documents(user_id)
        return [doc.to_form_data_format() for doc in docs]

    async def get_court_packet_documents(
        self, user_id: str, *, documents: list[DistributedDocument] | None = None
    ) -> list[dict[str, Any]]:
        """Get all documents formatted for court packet"""
        docs = documents if documents is not None else await self.get_user_documents(user_id)
        return [doc.to_court_packet_format() for doc in docs]

    async def get_documents_by_category(
        self, user_id: str, category: DocumentCategory, *, documents: list[DistributedDocument] | None = None
    ) -> list[DistributedDocument]:
        """Get documents by category"""
        docs = documents if documents is not None else await self.get_user_documents(user_id)
        return [doc for doc in docs if doc.category == category]

    async def get_urgent_documents(
        self, user_id: str, *, documents: list[DistributedDocument] | None = None
    ) -> list[DistributedDocument]:
        """Get urgent documents requiring attention"""
        docs = documents if documents is not None else await self.get_user_documents(user_id)
        return [doc for doc in docs if doc.urgency_level in ["critical", "high"]]

    async def get_documents_with_action_items(
        self, user_id: str, *, documents: list[DistributedDocument] | None = None
    ) -> list[DistributedDocument]:
        """Get documents that have pending action items"""
        docs = documents if documents is not None else await self.get_user_documents(user_id)
        return [doc for doc in docs if doc.action_items]

    async def get_extracted_case_info(
        self, user_id: str, *, documents: list[DistributedDocument] | None = None
    ) -> dict[str, Any]:
        """Aggregate case information from all documents"""
        docs = documents if documents is not None else await self.get_user_documents(user_id)

        all_dates = []
        all_parties = []
        all_amounts = []
        all_case_numbers = []
        all_action_items = []
        all_timeline_events = []

        for doc in docs:
            all_dates.extend(doc.key_dates)
            all_parties.extend(doc.key_parties)
            all_amounts.extend(doc.key_amounts)
            all_case_numbers.extend(doc.case_numbers)
            all_action_items.extend(doc.action_items)
            all_timeline_events.extend(doc.timeline_events)

        # Deduplicate case numbers in stable first-seen order
        unique_case_numbers = list(dict.fromkeys(all_case_numbers))

        return {
            "documents_count": len(docs),
            "dates": all_dates,
            "parties": all_parties,
            "amounts": all_amounts,
            "case_numbers": unique_case_numbers,
            "action_items": all_action_items,
            "timeline_events": all_timeline_events,
            "urgent_count": len([d for d in docs if d.urgency_level in ["critical", "high"]]),
        }


# =============================================================================
# Module contract registration
# =============================================================================

register_function_group(
    FunctionGroupContract(
        module="documents",
        group_name="document_distribution",
        title="Document Distribution Receipts and Vault Reads",
        description=(
            "Distributes receipt-only processed-document events and rehydrates module document views "
            "transiently from the tenant-owned vault manifest and DOCUMENT_EXTRACTION overlays. "
            "The service retains no tenant document content in process memory; full text is used only "
            "inside one transient read when deriving urgency/action/timeline intelligence."
        ),
        inputs=("user_id", "vault_id", "document_type?"),
        outputs=("receipt_events", "transient_documents", "extracted_case_info"),
        dependencies=(
            "app.services.vault_upload_service.VaultUploadService",
            "app.modules.document_center.public.fetch_vault_overlays",
            "app.services.document_intelligence.DocumentIntelligenceService",
        ),
        deterministic=True,
    )
)


# =============================================================================
# Singleton accessor
# =============================================================================

_distributor: DocumentDistributor | None = None


def get_document_distributor() -> DocumentDistributor:
    """Get or create the document distributor singleton"""
    global _distributor
    if _distributor is None:
        _distributor = DocumentDistributor()
    return _distributor
