import logging

"""
Document Registry API Router

Provides endpoints for:
- Document registration with unique IDs
- Integrity verification
- Tenant-scoped duplicate detection
- Forgery flagging
- Privacy-minimized transient chain-of-custody tracking

Server-side case association and registry persistence are disabled; durable
certification metadata belongs in the tenant's vault overlay.
"""


import contextlib

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel

from app.core.security import UserContext, green_access
from app.core.utc import utc_now
from app.services.document_registry import (
    CustodyAction,
    DocumentStatus,
    ForgeryIndicator,
    IntegrityStatus,
    RegisteredDocument,
    get_document_registry,
)

router = APIRouter(prefix="/api/registry", tags=["Document Registry"])


# =============================================================================
# PYDANTIC MODELS
# =============================================================================


class CustodyRecordResponse(BaseModel):
    """Custody chain record response."""

    timestamp: str
    action: str
    actor: str
    details: str
    ip_address: str | None = None
    integrity_hash: str | None = None


class ForgeryAlertResponse(BaseModel):
    """Forgery alert response."""

    indicator: str
    severity: str
    description: str
    affected_area: str | None = None
    evidence: str | None = None
    detected_at: str


class DocumentRegistrationResponse(BaseModel):
    """Response after document registration."""

    document_id: str
    status: str
    is_duplicate: bool
    original_document_id: str | None = None
    content_hash: str
    integrity_status: str
    forgery_score: float
    forgery_alerts: list[ForgeryAlertResponse]
    requires_review: bool
    registered_at: str
    message: str


class RegisteredDocumentResponse(BaseModel):
    """Full registered document response."""

    document_id: str
    user_id: str
    case_number: str | None = None
    original_filename: str
    file_size: int
    mime_type: str
    content_hash: str
    metadata_hash: str
    combined_hash: str
    status: str
    integrity_status: str
    is_duplicate: bool
    original_document_id: str | None = None
    duplicate_count: int
    forgery_alerts: list[ForgeryAlertResponse]
    forgery_score: float
    requires_review: bool
    registered_at: str
    last_verified_at: str | None = None
    last_accessed_at: str | None = None
    custody_chain: list[CustodyRecordResponse]
    intake_document_id: str | None = None


class VerificationResponse(BaseModel):
    """Integrity verification response."""

    document_id: str
    status: str
    verified: bool
    message: str
    timestamp: str


class FlagDocumentRequest(BaseModel):
    """Request to flag a document."""

    reason: str
    indicator: str | None = None


class AssociateCaseRequest(BaseModel):
    """Request to associate document with case."""

    case_number: str


class RegistryStatsResponse(BaseModel):
    """Registry statistics response."""

    total_documents: int
    total_cases: int
    total_users: int
    by_status: dict
    flagged_count: int
    duplicate_count: int


# =============================================================================
# REGISTRATION ENDPOINTS
# =============================================================================


@router.post("/register", response_model=DocumentRegistrationResponse)
async def register_document(
    file: UploadFile = File(...),
    user_id: str = Form(..., description="User ID"),
    case_number: str | None = Form(None, description="Deprecated; server-side case association is disabled"),
    intake_document_id: str | None = Form(None, description="Deprecated; server-side intake links are not retained"),
):
    """
    Register a new document in the system.

    Returns:
    - Unique SEMPTIFY document ID (SEM-YYYY-NNNNNN-XXXX)
    - Content hash for tamper detection
    - Duplicate detection results
    - Forgery analysis results
    - Initial custody record
    """
    registry = get_document_registry()

    # Read file content
    content = await file.read()

    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Empty file")

    if len(content) > 50 * 1024 * 1024:  # 50MB limit
        raise HTTPException(status_code=400, detail="File too large (max 50MB)")

    # Register the document. Client IP/User-Agent are deliberately not copied
    # into registry or custody records, and case numbers are not retained.
    doc = registry.register_document(
        user_id=user_id,
        content=content,
        filename=file.filename or "unknown",
        mime_type=file.content_type or "application/octet-stream",
    )

    # Build message based on results
    messages = []
    messages.append(f"Document registered with ID: {doc.document_id}")

    if case_number:
        messages.append("Case number was not stored server-side; keep case associations in the tenant vault")

    if intake_document_id:
        messages.append("Intake document link was not stored server-side")

    if doc.is_duplicate:
        messages.append(f"⚠️ DUPLICATE: This is a copy of document {doc.original_document_id}")

    if doc.forgery_score > 0.7:
        messages.append("🚨 HIGH FORGERY RISK: Document quarantined for review")
    elif doc.forgery_score > 0.3:
        messages.append("⚠️ FORGERY INDICATORS DETECTED: Flagged for review")
    elif doc.forgery_alerts:
        messages.append("ℹ️ Minor concerns detected - see alerts")

    return DocumentRegistrationResponse(
        document_id=doc.document_id,
        status=doc.status.value,
        is_duplicate=doc.is_duplicate,
        original_document_id=doc.original_document_id,
        content_hash=doc.content_hash,
        integrity_status=doc.integrity_status.value,
        forgery_score=doc.forgery_score,
        forgery_alerts=[
            ForgeryAlertResponse(
                indicator=a.indicator.value,
                severity=a.severity,
                description=a.description,
                affected_area=None,
                evidence=None,
                detected_at=a.detected_at.isoformat(),
            )
            for a in doc.forgery_alerts
        ],
        requires_review=doc.requires_review,
        registered_at=doc.registered_at.isoformat(),
        message=" | ".join(messages),
    )


# =============================================================================
# RETRIEVAL ENDPOINTS
# =============================================================================


@router.get("/documents/{doc_id}", response_model=RegisteredDocumentResponse)
async def get_document(doc_id: str, user: UserContext = Depends(green_access)):
    """Get a registered document by its ID. User must own the document."""
    registry = get_document_registry()

    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    # SECURITY: Verify user owns this document
    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied - you do not own this document")

    # Record access without client IP/device data.
    registry.record_access(
        doc_id=doc_id,
        actor=user.user_id,
        action=CustodyAction.ACCESSED,
        details="Document retrieved via API",
    )

    return _doc_to_response(doc)


@router.get("/documents", response_model=list[RegisteredDocumentResponse])
async def list_documents(
    user: UserContext = Depends(green_access),
    case_number: str | None = Query(None, description="Deprecated; server-side case filtering is disabled"),
    status: str | None = Query(None, description="Filter by status"),
):
    """List registered documents for the authenticated user with optional filters."""
    registry = get_document_registry()

    # SECURITY: Always filter by user_id - never return all documents.
    # Case-filtered listing is intentionally unavailable because case details are vault-only.
    if case_number:
        raise HTTPException(
            status_code=410,
            detail="Server-side case filtering is disabled; query the tenant vault instead",
        )
    docs = registry.get_documents_by_user(user.user_id)

    if status:
        try:
            status_filter = DocumentStatus(status)
            docs = [d for d in docs if d.status == status_filter]
        except ValueError as e:
            logging.warning(f"Document query failed: {e}")

    return [_doc_to_response(d) for d in docs]


@router.delete("/documents/{doc_id}")
async def delete_document(doc_id: str, user: UserContext = Depends(green_access)):
    """Delete a single registered document. User must own the document."""
    registry = get_document_registry()

    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    # SECURITY: Verify user owns this document
    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied - you do not own this document")

    removed = registry.remove_document(doc_id)
    if not removed:
        raise HTTPException(status_code=500, detail="Failed to delete document")

    return {"status": "deleted", "document_id": doc_id, "message": f"Document {doc_id} has been removed"}


@router.delete("/documents")
async def clear_all_documents(
    user: UserContext = Depends(green_access),
    confirm: bool = Query(False, description="Set to true to confirm deletion"),
):
    """Clear all registered documents FOR THE CURRENT USER. Requires confirm=true."""
    if not confirm:
        raise HTTPException(
            status_code=400, detail="Set confirm=true to delete all your documents. This action cannot be undone."
        )

    registry = get_document_registry()

    # SECURITY: Only delete user's own documents
    count = registry.remove_documents_for_user(user.user_id)

    return {"status": "cleared", "deleted_count": count, "message": f"Successfully deleted {count} of your documents"}


@router.get("/documents/{doc_id}/duplicates", response_model=list[RegisteredDocumentResponse])
async def get_duplicates(doc_id: str, user: UserContext = Depends(green_access)):
    """Get all duplicates of a document. User must own the document."""
    registry = get_document_registry()

    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    # SECURITY: Verify user owns this document
    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied - you do not own this document")

    duplicates = registry.get_duplicates(doc_id)
    # Also filter duplicates to only show user's own duplicates
    duplicates = [d for d in duplicates if d.user_id == user.user_id]
    return [_doc_to_response(d) for d in duplicates]


@router.get("/documents/{doc_id}/custody", response_model=list[CustodyRecordResponse])
async def get_custody_chain(doc_id: str, user: UserContext = Depends(green_access)):
    """Get the full chain of custody for a document. User must own the document."""
    registry = get_document_registry()

    # First check document exists and user owns it
    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    # SECURITY: Verify user owns this document
    if doc.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Access denied - you do not own this document")

    chain = registry.get_custody_chain(doc_id)
    if not chain:
        raise HTTPException(status_code=404, detail=f"No custody records for document {doc_id}")

    return [
        CustodyRecordResponse(
            timestamp=c.timestamp.isoformat(),
            action=c.action.value,
            actor=c.actor,
            details=c.details,
            ip_address=None,
            integrity_hash=c.integrity_hash,
        )
        for c in chain
    ]


# =============================================================================
# VERIFICATION ENDPOINTS
# =============================================================================


@router.post("/documents/{doc_id}/verify", response_model=VerificationResponse)
async def verify_document(
    doc_id: str,
    file: UploadFile = File(..., description="File to verify against stored hash"),
):
    """
    Verify a document hasn't been tampered with.

    Compares the uploaded file's hash against the stored hash
    to detect any modifications.
    """
    registry = get_document_registry()

    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    content = await file.read()
    status = registry.verify_integrity(doc_id, content)

    verified = status == IntegrityStatus.VERIFIED

    messages = {
        IntegrityStatus.VERIFIED: "✅ Document integrity verified - no tampering detected",
        IntegrityStatus.TAMPERED: "🚨 TAMPER DETECTED - Document content has been modified!",
        IntegrityStatus.METADATA_CHANGED: "⚠️ Document metadata has been altered",
        IntegrityStatus.CORRUPTED: "❌ Document appears to be corrupted",
        IntegrityStatus.UNVERIFIED: "⏳ Document could not be verified",
    }

    return VerificationResponse(
        document_id=doc_id,
        status=status.value,
        verified=verified,
        message=messages.get(status, "Unknown status"),
        timestamp=utc_now().isoformat(),
    )


@router.get("/documents/{doc_id}/verify")
async def get_integrity_status(doc_id: str):
    """
    Get the current integrity status of a document.

    This returns the stored integrity status without re-verification.
    Use POST /verify with a file upload for full re-verification.
    """
    registry = get_document_registry()

    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    messages = {
        IntegrityStatus.VERIFIED: "✅ Document integrity verified - no tampering detected",
        IntegrityStatus.TAMPERED: "🚨 TAMPER DETECTED - Document content has been modified!",
        IntegrityStatus.METADATA_CHANGED: "⚠️ Document metadata has been altered",
        IntegrityStatus.CORRUPTED: "❌ Document appears to be corrupted",
        IntegrityStatus.UNVERIFIED: "⏳ Document has not been verified yet",
    }

    return {
        "document_id": doc.document_id,
        "status": doc.integrity_status.value,
        "is_valid": doc.integrity_status == IntegrityStatus.VERIFIED,
        "message": messages.get(doc.integrity_status, "Unknown status"),
        "content_hash": doc.content_hash,
        "registered_at": doc.registered_at.isoformat(),
    }


@router.get("/documents/{doc_id}/hash")
async def get_document_hash(doc_id: str):
    """Get the stored hashes for a document (for external verification)."""
    registry = get_document_registry()

    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    return {
        "document_id": doc.document_id,
        "content_hash": doc.content_hash,
        "metadata_hash": doc.metadata_hash,
        "combined_hash": doc.combined_hash,
        "algorithm": "SHA-256",
        "registered_at": doc.registered_at.isoformat(),
    }


# =============================================================================
# FLAGGING & CASE ASSOCIATION
# =============================================================================


@router.post("/documents/{doc_id}/flag")
async def flag_document(
    doc_id: str,
    flag_request: FlagDocumentRequest,
):
    """Flag a document for review (suspected forgery, alteration, etc.)."""
    registry = get_document_registry()

    doc = registry.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")

    indicator = ForgeryIndicator.NONE
    if flag_request.indicator:
        with contextlib.suppress(ValueError):
            indicator = ForgeryIndicator(flag_request.indicator)

    actor = "api_user"

    success = registry.flag_document(
        doc_id=doc_id,
        reason=flag_request.reason,
        actor=actor,
        indicator=indicator,
    )

    if not success:
        raise HTTPException(status_code=500, detail="Failed to flag document")

    return {
        "document_id": doc_id,
        "status": "flagged",
        "reason": "Document flagged for review",
        "message": "Document has been flagged for review",
    }


@router.post("/documents/{doc_id}/case")
async def associate_case(
    doc_id: str,
    case_request: AssociateCaseRequest,
):
    """Server-side case association is disabled because case details are vault-only."""
    _ = (doc_id, case_request)
    raise HTTPException(
        status_code=410,
        detail="Server-side case association is disabled; store case associations in the tenant vault",
    )


# =============================================================================
# FLAGGED DOCUMENTS & REVIEW
# =============================================================================


@router.get("/flagged", response_model=list[RegisteredDocumentResponse])
async def get_flagged_documents():
    """Get all documents flagged for review."""
    registry = get_document_registry()
    docs = registry.get_flagged_documents()
    return [_doc_to_response(d) for d in docs]


@router.get("/quarantined")
async def get_quarantined_documents():
    """Get all quarantined documents (high forgery risk)."""
    registry = get_document_registry()
    docs = [d for d in registry._documents.values() if d.status == DocumentStatus.QUARANTINED]
    return {
        "count": len(docs),
        "documents": [_doc_to_response(d) for d in docs],
    }


# =============================================================================
# STATISTICS & ENUMS
# =============================================================================


@router.get("/stats", response_model=RegistryStatsResponse)
async def get_registry_stats():
    """Get registry statistics."""
    registry = get_document_registry()
    stats = registry.get_statistics()
    return RegistryStatsResponse(**stats)


@router.get("/enums/statuses")
async def get_document_statuses():
    """Get all document statuses."""
    return [{"value": s.value, "name": s.name} for s in DocumentStatus]


@router.get("/enums/integrity-statuses")
async def get_integrity_statuses():
    """Get all integrity statuses."""
    return [{"value": s.value, "name": s.name} for s in IntegrityStatus]


@router.get("/enums/forgery-indicators")
async def get_forgery_indicators():
    """Get all forgery indicators."""
    return [{"value": i.value, "name": i.name} for i in ForgeryIndicator]


@router.get("/enums/custody-actions")
async def get_custody_actions():
    """Get all custody actions."""
    return [{"value": a.value, "name": a.name} for a in CustodyAction]


# =============================================================================
# CASE ENDPOINTS
# =============================================================================


@router.get("/cases/{case_number}/documents")
async def get_case_documents(case_number: str):
    """Server-side case document lookup is disabled because case details are vault-only."""
    _ = case_number
    raise HTTPException(
        status_code=410,
        detail="Server-side case document lookup is disabled; query the tenant vault instead",
    )


@router.get("/cases")
async def list_cases():
    """Server-side case listing is disabled because case details are vault-only."""
    raise HTTPException(
        status_code=410,
        detail="Server-side case listing is disabled; query the tenant vault instead",
    )


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def _doc_to_response(doc: RegisteredDocument) -> RegisteredDocumentResponse:
    """Convert RegisteredDocument to response model."""
    return RegisteredDocumentResponse(
        document_id=doc.document_id,
        user_id=doc.user_id,
        case_number=None,
        original_filename="",
        file_size=doc.file_size,
        mime_type=doc.mime_type,
        content_hash=doc.content_hash,
        metadata_hash=doc.metadata_hash,
        combined_hash=doc.combined_hash,
        status=doc.status.value,
        integrity_status=doc.integrity_status.value,
        is_duplicate=doc.is_duplicate,
        original_document_id=doc.original_document_id,
        duplicate_count=doc.duplicate_count,
        forgery_alerts=[
            ForgeryAlertResponse(
                indicator=a.indicator.value,
                severity=a.severity,
                description=a.description,
                affected_area=None,
                evidence=None,
                detected_at=a.detected_at.isoformat(),
            )
            for a in doc.forgery_alerts
        ],
        forgery_score=doc.forgery_score,
        requires_review=doc.requires_review,
        registered_at=doc.registered_at.isoformat(),
        last_verified_at=doc.last_verified_at.isoformat() if doc.last_verified_at else None,
        last_accessed_at=doc.last_accessed_at.isoformat() if doc.last_accessed_at else None,
        custody_chain=[
            CustodyRecordResponse(
                timestamp=c.timestamp.isoformat(),
                action=c.action.value,
                actor=c.actor,
                details=c.details,
                ip_address=None,
                integrity_hash=c.integrity_hash,
            )
            for c in doc.custody_chain
        ],
        intake_document_id=None,
    )
