"""
Semptify 5.0 - Document Processing Pipeline
Handles the full lifecycle: Vault bytes → Analyze → Classify → Cross-reference.

Zero-possession boundary: this pipeline is an ephemeral, in-memory analysis
service. It must not write tenant document bytes, extracted text, or analysis
payloads to server-side files or database tables. Durable originals and
extraction output belong in the user's vault/overlays.
"""

import hashlib
import logging
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from app.core.id_gen import make_id
from app.core.utc import utc_now
from app.services.azure_ai import DocumentType, ExtractedDocument, get_azure_ai

logger = logging.getLogger(__name__)

# Import document intelligence service
try:
    from app.services.document_intelligence import (
        get_document_intelligence,
    )

    HAS_INTELLIGENCE = True
except ImportError:
    HAS_INTELLIGENCE = False

# Import context loop for event emission
try:
    from app.modules.context_loop.service import EventType, context_loop

    HAS_CONTEXT_LOOP = True
except ImportError:
    HAS_CONTEXT_LOOP = False

# Import module hub for routing documents to modules
try:
    from app.core.module_hub import route_document_to_module

    HAS_MODULE_HUB = True
except ImportError:
    HAS_MODULE_HUB = False


class ProcessingStatus(StrEnum):
    """Document processing states."""

    PENDING = "pending"
    ANALYZING = "analyzing"
    CLASSIFIED = "classified"
    CROSS_REFERENCED = "cross_referenced"
    FAILED = "failed"


@dataclass
class TenancyDocument:
    """A document in a tenant's record."""

    id: str
    user_id: str
    filename: str
    file_hash: str
    mime_type: str
    file_size: int
    storage_path: str

    # Processing state
    status: ProcessingStatus

    # Analysis results (populated after processing)
    doc_type: DocumentType | None = None
    confidence: float | None = None
    title: str | None = None
    summary: str | None = None
    full_text: str | None = None

    # Extracted data
    key_dates: list | None = None
    key_parties: list | None = None
    key_amounts: list | None = None
    key_terms: list | None = None

    # Law cross-references (populated by law engine)
    law_references: list | None = None

    # Intelligence analysis (populated by document intelligence service)
    intelligence_result: dict | None = None
    urgency_level: str | None = None
    action_items: list | None = None

    # Timestamps
    uploaded_at: datetime | None = None
    analyzed_at: datetime | None = None
    title_updated_at: datetime | None = None  # Timestamp when title was last edited

    # Vault linkage (optional; durable bytes live only in the user's vault)
    vault_id: str | None = None
    storage_provider: str | None = None

    def to_dict(self) -> dict:
        """Convert to dictionary for storage/API."""
        data = asdict(self)
        # Convert enums and datetimes
        if self.status:
            data["status"] = self.status.value
        if self.doc_type:
            data["doc_type"] = self.doc_type.value
        if self.uploaded_at:
            data["uploaded_at"] = self.uploaded_at.isoformat()
        if self.analyzed_at:
            data["analyzed_at"] = self.analyzed_at.isoformat()
        if self.title_updated_at:
            data["title_updated_at"] = self.title_updated_at.isoformat()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "TenancyDocument":
        """Create from dictionary."""
        if data.get("status"):
            data["status"] = ProcessingStatus(data["status"])
        if data.get("doc_type"):
            data["doc_type"] = DocumentType(data["doc_type"])
        if data.get("uploaded_at") and isinstance(data["uploaded_at"], str):
            data["uploaded_at"] = datetime.fromisoformat(data["uploaded_at"])
        if data.get("analyzed_at") and isinstance(data["analyzed_at"], str):
            data["analyzed_at"] = datetime.fromisoformat(data["analyzed_at"])
        if data.get("title_updated_at") and isinstance(data["title_updated_at"], str):
            data["title_updated_at"] = datetime.fromisoformat(data["title_updated_at"])
        return cls(**data)


class DocumentPipeline:
    """
    Ephemeral document processing pipeline.

    The in-memory index is process-local, in-flight compatibility state only.
    It is never loaded from or written to server-side storage, and ``process()``
    evicts the index entry when processing reaches success or failure. The
    returned document is a detached transient result owned by the caller;
    durable bytes and extraction output belong in the user's vault/overlays.
    """

    def __init__(self, data_dir: str = "data/documents"):
        # Constructor compatibility only: do not create, read, or write this path.
        self.data_dir = Path(data_dir)
        self.azure_ai = get_azure_ai()
        self._documents: dict[str, TenancyDocument] = {}

    async def ingest(
        self,
        user_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
        *,
        vault_id: str | None = None,
        storage_provider: str | None = None,
        storage_path: str | None = None,
    ) -> TenancyDocument:
        """
        Register a document for ephemeral processing.

        The bytes are used only to hash/size the in-memory record. They are not
        written to disk. When ``vault_id`` is supplied it becomes the pipeline
        document id so vault-first callers can use one stable identifier. Vault
        documents are never collapsed by content hash here; vault upload owns
        duplicate detection, and two vault objects must not misdirect overlays.
        """
        file_hash = hashlib.sha256(content).hexdigest()

        existing = None if vault_id else self._find_by_hash(user_id, file_hash)
        if existing:
            return existing

        doc_id = vault_id or make_id("doc")
        vault_storage_path = storage_path or (f"vault://{vault_id}" if vault_id else "")

        doc = TenancyDocument(
            id=doc_id,
            user_id=user_id,
            filename=filename,
            file_hash=file_hash,
            mime_type=mime_type,
            file_size=len(content),
            storage_path=vault_storage_path,
            status=ProcessingStatus.PENDING,
            uploaded_at=utc_now(),
            vault_id=vault_id,
            storage_provider=storage_provider,
        )

        self._documents[doc_id] = doc
        return doc

    def _find_by_hash(self, user_id: str, file_hash: str) -> TenancyDocument | None:
        """Find an existing document by file hash for a specific user."""
        for doc in self._documents.values():
            if doc.user_id == user_id and doc.file_hash == file_hash:
                return doc
        return None

    async def _resolve_storage_token(self, user_id: str) -> str | None:
        """Resolve the user's storage token for a vault re-read, if available."""
        try:
            from app.core.auto_refresh import ensure_valid_token
            from app.core.database import get_db_session

            async with get_db_session() as db:
                _, token_obj, _ = await ensure_valid_token(user_id, db)
            return token_obj.access_token if token_obj else None
        except Exception as exc:
            logger.debug("Storage token resolution failed for vault re-read: %s", exc)
            return None

    async def _read_vault_content(self, doc: TenancyDocument) -> bytes:
        """Read bytes back from the user's vault without persisting them here."""
        if not doc.vault_id:
            raise ValueError("Document content must be supplied or linked to a vault document")

        from app.services.vault_upload_service import get_vault_service

        access_token = await self._resolve_storage_token(doc.user_id)
        content = await get_vault_service().get_document_content(doc.vault_id, access_token=access_token)
        if content is None:
            raise ValueError(f"Vault content unavailable for document: {doc.vault_id}")
        return content

    async def process(self, doc_id: str, *, content: bytes | None = None) -> TenancyDocument:
        """
        Process a document through the ephemeral pipeline.

        Bytes may be supplied by the caller for the duration of this call. If
        omitted, they are re-read from the linked vault document. Neither the
        bytes nor the analysis payload are written to server-side storage. The
        pipeline-owned index entry is evicted when this call reaches success or
        failure; the returned document is the caller-owned transient result.
        """
        stored_doc = self._documents.get(doc_id)
        if not stored_doc:
            raise ValueError(f"Document not found: {doc_id}")

        stored_doc.status = ProcessingStatus.ANALYZING

        try:
            doc = deepcopy(stored_doc)
            return await self._process_detached_document(doc, content=content)
        finally:
            self._documents.pop(doc_id, None)

    async def _process_detached_document(self, doc: TenancyDocument, *, content: bytes | None) -> TenancyDocument:
        """Process a caller-owned transient document outside the memory index."""
        try:
            if content is None:
                content = await self._read_vault_content(doc)

            result: ExtractedDocument = await self.azure_ai.analyze_document(
                content=content, filename=doc.filename, mime_type=doc.mime_type
            )

            doc.doc_type = result.doc_type
            doc.confidence = result.confidence
            doc.title = result.title
            doc.summary = result.summary
            doc.full_text = result.full_text
            doc.key_dates = result.key_dates
            doc.key_parties = result.key_parties
            doc.key_amounts = result.key_amounts
            doc.key_terms = result.key_terms
            doc.analyzed_at = result.analyzed_at
            doc.status = ProcessingStatus.CLASSIFIED

        except Exception:
            doc.status = ProcessingStatus.FAILED
            doc.summary = "Processing failed"

        # Emit event to context loop
        if HAS_CONTEXT_LOOP and doc.status == ProcessingStatus.CLASSIFIED:
            try:
                context_loop.emit_event(
                    EventType.DOCUMENT_UPLOADED,
                    doc.user_id,
                    {
                        "type": doc.doc_type.value if doc.doc_type else "unknown",
                        "id": doc.id,
                        "filename": doc.filename,
                    },
                    source="document_pipeline",
                )

                context_loop.emit_event(
                    EventType.DOCUMENT_ANALYZED,
                    doc.user_id,
                    {
                        "document_id": doc.id,
                        "type": doc.doc_type.value if doc.doc_type else "unknown",
                        "confidence": doc.confidence,
                        "key_dates_count": len(doc.key_dates or []),
                        "key_parties_count": len(doc.key_parties or []),
                    },
                    source="document_pipeline",
                )
            except Exception as ctx_err:
                logger.error(f"Context loop event failed: {ctx_err}")

        # Route document to appropriate module via Module Hub
        if HAS_MODULE_HUB and doc.status == ProcessingStatus.CLASSIFIED:
            try:
                extracted_data = {
                    "title": doc.title,
                    "summary": doc.summary,
                    "full_text": doc.full_text,
                }

                if doc.key_dates:
                    for date_info in doc.key_dates:
                        if isinstance(date_info, dict):
                            desc = date_info.get("description", "").lower().replace(" ", "_")
                            extracted_data[desc] = date_info.get("date")

                if doc.key_parties:
                    for party_info in doc.key_parties:
                        if isinstance(party_info, dict):
                            role = party_info.get("role", "").lower().replace(" ", "_")
                            if role:
                                extracted_data[f"{role}_name"] = party_info.get("name")

                if doc.key_amounts:
                    for amount_info in doc.key_amounts:
                        if isinstance(amount_info, dict):
                            desc = amount_info.get("description", "amount").lower().replace(" ", "_")
                            extracted_data[desc] = amount_info.get("amount")

                if doc.key_terms:
                    extracted_data["key_terms"] = doc.key_terms

                info_pack = await route_document_to_module(
                    user_id=doc.user_id,
                    document_id=doc.id,
                    document_type=doc.doc_type.value if doc.doc_type else "other",
                    extracted_data=extracted_data,
                    confidence_scores={"overall": doc.confidence or 0.5},
                )

                if info_pack:
                    logger.info(f"📦 Document routed to module: {info_pack.target_module}")

            except Exception as hub_err:
                logger.error(f"Module hub routing failed: {hub_err}")

        return doc

    async def ingest_and_process(
        self,
        user_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
        *,
        vault_id: str | None = None,
        storage_provider: str | None = None,
        storage_path: str | None = None,
    ) -> TenancyDocument:
        """Convenience method: ingest and process in one ephemeral call."""
        doc = await self.ingest(
            user_id,
            filename,
            content,
            mime_type,
            vault_id=vault_id,
            storage_provider=storage_provider,
            storage_path=storage_path,
        )
        return await self.process(doc.id, content=content)

    def get_document(self, doc_id: str) -> TenancyDocument | None:
        """Get a document by ID."""
        return self._documents.get(doc_id)

    def get_user_documents(self, user_id: str) -> list[TenancyDocument]:
        """Get all documents for a user."""
        return [doc for doc in self._documents.values() if doc.user_id == user_id]

    def get_user_documents_by_type(self, user_id: str, doc_type: DocumentType) -> list[TenancyDocument]:
        """Get user documents filtered by type."""
        return [doc for doc in self._documents.values() if doc.user_id == user_id and doc.doc_type == doc_type]

    def get_timeline(self, user_id: str) -> list[dict]:
        """
        Get chronological timeline of all documents/events for a user.
        Combines document dates into a single timeline.
        """
        timeline = []

        for doc in self.get_user_documents(user_id):
            # Add document upload event
            timeline.append(
                {
                    "date": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
                    "type": "document_uploaded",
                    "doc_id": doc.id,
                    "doc_type": doc.doc_type.value if doc.doc_type else "unknown",
                    "title": doc.title or doc.filename,
                    "summary": doc.summary,
                }
            )

            # Add key dates from document
            if doc.key_dates:
                for date_info in doc.key_dates:
                    timeline.append(
                        {
                            "date": date_info.get("date"),
                            "type": "document_date",
                            "doc_id": doc.id,
                            "doc_type": doc.doc_type.value if doc.doc_type else "unknown",
                            "title": date_info.get("description", "Date"),
                            "summary": f"From: {doc.title or doc.filename}",
                        }
                    )

        # Sort by date
        timeline.sort(key=lambda x: x.get("date") or "")
        return timeline

    def get_summary(self, user_id: str) -> dict:
        """Get summary statistics for a user's documents."""
        docs = self.get_user_documents(user_id)

        by_type = {}
        for doc in docs:
            doc_type = doc.doc_type.value if doc.doc_type else "unknown"
            by_type[doc_type] = by_type.get(doc_type, 0) + 1

        by_status = {}
        for doc in docs:
            status = doc.status.value
            by_status[status] = by_status.get(status, 0) + 1

        return {
            "total_documents": len(docs),
            "by_type": by_type,
            "by_status": by_status,
            "total_parties": len({p.get("name", "") for doc in docs for p in (doc.key_parties or [])}),
            "date_range": self._get_date_range(docs),
        }

    def _get_date_range(self, docs: list[TenancyDocument]) -> dict:
        """Get earliest and latest dates from documents."""
        all_dates = []
        for doc in docs:
            if doc.uploaded_at:
                all_dates.append(doc.uploaded_at)
            for date_info in doc.key_dates or []:
                if date_info.get("date"):
                    try:
                        all_dates.append(datetime.fromisoformat(date_info["date"]))
                    except ValueError:
                        # Invalid date format, skip this date
                        pass

        if not all_dates:
            return {"earliest": None, "latest": None}

        return {"earliest": min(all_dates).isoformat(), "latest": max(all_dates).isoformat()}

    async def get_intelligence(self, doc_id: str) -> dict | None:
        """
        Get full document intelligence analysis.

        This uses the world-class Document Intelligence Service to provide:
        - Multi-layered classification with reasoning
        - Entity extraction with contextual understanding
        - Legal reasoning with MN tenant law
        - Automatic timeline event generation
        - Action items with deadlines
        - Urgency assessment

        The result is returned to the caller only; it is never cached on the
        pipeline-owned document record.
        """
        doc = self._documents.get(doc_id)
        if not doc:
            return None

        if not doc.full_text:
            return None

        if not HAS_INTELLIGENCE:
            logger.warning("Document Intelligence service not available")
            return None

        try:
            intelligence = get_document_intelligence()
            result = await intelligence.analyze(
                text=doc.full_text,
                filename=doc.filename,
                document_id=doc.id,
            )

            return result.to_dict()

        except Exception as e:
            logger.error(f"Intelligence analysis failed: {e}")
            return None

    async def get_urgent_documents(self, user_id: str) -> list[dict]:
        """
        Get all urgent documents for a user.

        Returns documents sorted by urgency level.
        """
        urgent_docs = []

        for doc in self.get_user_documents(user_id):
            if doc.status == ProcessingStatus.CLASSIFIED and doc.full_text:
                intelligence = await self.get_intelligence(doc.id)
                urgency_level = (intelligence.get("urgency") or {}).get("level") if intelligence else None
                action_items = (intelligence.get("insights") or {}).get("action_items") if intelligence else []

                if urgency_level in ["critical", "high"]:
                    urgent_docs.append(
                        {
                            "id": doc.id,
                            "filename": doc.filename,
                            "doc_type": doc.doc_type.value if doc.doc_type else "unknown",
                            "title": doc.title,
                            "urgency_level": urgency_level,
                            "action_items": action_items or [],
                            "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
                        }
                    )

        # Sort by urgency (critical first)
        urgency_order = {"critical": 0, "high": 1, "medium": 2, "normal": 3, "low": 4}
        urgent_docs.sort(key=lambda d: urgency_order.get(d["urgency_level"], 5))

        return urgent_docs


# Singleton instance
_pipeline: DocumentPipeline | None = None


def get_document_pipeline() -> DocumentPipeline:
    """Get or create document pipeline instance."""
    global _pipeline
    if _pipeline is None:
        _pipeline = DocumentPipeline()
    return _pipeline
