"""OCR-first intake API — mounted at /api/dc/intake.

Endpoints
---------
POST /start                  — begin an intake session for an uploaded vault doc
GET  /{session_id}           — session state: proposals + answers so far
POST /{session_id}/answer    — record one review answer (yes | no | edit)
POST /{session_id}/finalize  — write reviewed fields + state into vault.db

The session is ephemeral in-memory (ADR-0007 server fallback is memory-only);
the documents row lands in vault.db at start (unverified) and the reviewed
fields land at finalize. Every proposed field must be answered — nothing is
written silently.
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auto_refresh import ensure_valid_token
from app.core.config import get_settings
from app.core.cookie_auth import verify_user_id
from app.core.database import get_db, get_db_session
from app.core.event_bus import EventType as BusEventType, event_bus
from app.core.security import StorageUser, yellow_access
from app.core.user_id import COOKIE_USER_ID
from app.core.validation import is_allowed_file_extension, is_upload_size_within_limit
from app.modules.document_center.vault_intake import (
    VaultIntakeExtractionError,
    analyze_vault_intake_bytes,
    extraction_count_payload,
    extraction_party_payloads,
)
from app.sdk.vault.db import VaultDbError
from app.services import intake_ocr
from app.services.storage import get_provider

logger = logging.getLogger(__name__)

router = APIRouter()


class StartBody(BaseModel):
    vault_id: str


class AnswerBody(BaseModel):
    field_id: str
    answer: str  # yes | no | edit
    value: str | None = None


class FinalizeBody(BaseModel):
    doc_type: str | None = None  # optional user-corrected doc type


def _auth(request: Request) -> str | None:
    cookie_value = request.cookies.get(COOKIE_USER_ID)
    if not cookie_value:
        return None
    return verify_user_id(cookie_value)


async def _storage_for(user_id: str, doc):
    """Provider handle for the doc's storage tier, or None when unavailable."""
    if not doc or doc.storage_provider == "local":
        return None
    async with get_db_session() as db:
        _, token_obj, _ = await ensure_valid_token(user_id, db)
    if not token_obj or not token_obj.access_token:
        return None
    return get_provider(doc.storage_provider, access_token=token_obj.access_token)


def _owned_session(session_id: str, user_id: str):
    session = intake_ocr.get_session(session_id)
    if session is None:
        return None, JSONResponse(status_code=404, content={"error": "session_not_found"})
    if session.user_id != user_id:
        return None, JSONResponse(status_code=403, content={"error": "forbidden"})
    return session, None


class VaultIntakeResponse(BaseModel):
    """Legacy-compatible upload/process response without a server intake record."""

    id: str
    filename: str
    status: str
    doc_type: str
    message: str
    vault_id: str | None = None
    overlay_record_ids: list[str] = Field(default_factory=list)
    extracted_data: dict = Field(default_factory=dict)
    segments: list[dict] = Field(default_factory=list)
    timeline_events: int = 0
    issues_found: int = 0


def _provider_value(value) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _reconnect_detail(message: str | None = None) -> dict:
    return {
        "error": "reconnect_required",
        "level": "yellow",
        "message": message or "We're reconnecting you to your storage. Your documents are safe.",
        "action": "redirect",
        "redirect_url": "/storage/reconnect",
    }


async def _resolve_storage_access(
    user: StorageUser,
    db: AsyncSession,
    access_token: str | None,
    storage_provider: str | None,
) -> tuple[str | None, str]:
    """Resolve the tolerant token/provider fallback chain used by legacy intake.

    Production clients historically sent inconsistent placeholders (`auto`,
    `local`, or nothing). The authenticated session and server-side token manager
    remain authoritative; form values are hints only.
    """
    resolved_provider = _provider_value(storage_provider)
    user_provider = _provider_value(getattr(user, "provider", None))
    if (not resolved_provider or resolved_provider in ("auto", "local")) and user_provider:
        resolved_provider = user_provider
    if not resolved_provider:
        resolved_provider = "local"

    real_token = access_token if access_token and access_token != "auto" else None
    if not real_token:
        real_token = getattr(user, "access_token", None)
    if not real_token or real_token in ("auto", "no-token"):
        try:
            _, token_obj, _ = await ensure_valid_token(user.user_id, db)
            real_token = token_obj.access_token if token_obj else None
        except Exception as exc:
            logger.warning(
                "Vault intake token resolution failed for user %s: %s",
                user.user_id,
                type(exc).__name__,
            )
            real_token = None

    if resolved_provider != "local" and not real_token:
        raise HTTPException(status_code=401, detail=_reconnect_detail())
    return real_token, resolved_provider


async def _publish_vault_processed(user_id: str, vault_id: str, doc_type: str) -> None:
    """Best-effort completion event; downstream consumers must not depend on it."""
    try:
        await event_bus.publish(
            BusEventType.DOCUMENT_PROCESSED,
            {
                "doc_id": vault_id,
                "vault_id": vault_id,
                "user_id": user_id,
                "doc_type": doc_type,
                "pipeline": "document_center_vault_intake",
            },
            user_id=user_id,
        )
    except Exception as exc:
        logger.debug("Vault intake completion event failed for %s: %s", vault_id, type(exc).__name__)


async def _analyze_and_mark_processed(
    *,
    vault_service,
    vault_id: str,
    filename: str,
    content: bytes,
    mime_type: str,
    access_token: str | None,
    storage_provider: str,
):
    """Run in-memory Pass 1 and write only vault overlays/index state."""
    analysis = await analyze_vault_intake_bytes(content, mime_type, filename)
    parties = extraction_party_payloads(analysis.extraction)
    try:
        await vault_service.mark_processed(
            vault_id=vault_id,
            extracted_data=analysis.descriptive_payload,
            parties=parties or None,
            access_token=access_token,
            storage_provider=storage_provider,
        )
    except Exception as exc:
        # The upload itself is already safe in the tenant's vault. Do not turn an
        # overlay-write failure into a false "upload failed" response, but do not
        # log provider exception text either — it can contain transport details.
        logger.warning(
            "Vault intake overlay write failed for %s: %s",
            vault_id,
            type(exc).__name__,
        )
    return analysis


def _vault_intake_response(
    *,
    vault_id: str,
    filename: str,
    analysis,
    message: str,
) -> VaultIntakeResponse:
    extraction = analysis.extraction
    doc_type = extraction.doc_type.value if extraction.doc_type else "unknown"
    return VaultIntakeResponse(
        id=vault_id,
        filename=filename,
        status="complete",
        doc_type=doc_type,
        message=message,
        vault_id=vault_id,
        overlay_record_ids=[],
        extracted_data=extraction_count_payload(extraction),
        segments=analysis.segments,
        timeline_events=0,
        issues_found=len(extraction.issues) if extraction.issues else 0,
    )


@router.post("/upload/auto", response_model=VaultIntakeResponse)
async def upload_and_process_vault_document(
    file: UploadFile = File(...),
    user_id: str | None = Form(None, description="Ignored — authenticated session is authoritative"),
    username: str = Form("unknown"),
    access_token: str | None = Form(None),
    storage_provider: str | None = Form(None),
    document_type: str | None = Form(None),
    description: str | None = Form(None),
    tags: str | None = Form(None),
    urgency: str | None = Form("normal"),
    user: StorageUser = Depends(yellow_access),
    db: AsyncSession = Depends(get_db),
) -> VaultIntakeResponse:
    """Upload a document to the tenant vault and analyze it without server copies.

    This preserves the production `/api/intake/upload/auto` response shape while
    replacing the disk-backed DocumentIntakeEngine pipeline. `username` and
    `urgency` are accepted for client compatibility; the vault service performs
    certification and the MVP no longer queues a deep-OCR pass.
    """
    # Session identity is authoritative; there is no deep-OCR queue in MVP.
    # document_type/description/tags are accepted for client compatibility but
    # deliberately not forwarded: vault_index currently persists those fields in
    # Postgres, and tenant-authored metadata must not gain a new server-side
    # write path here. Durable metadata belongs in vault.db/overlays.
    del user_id, username, urgency, document_type, description, tags

    real_token, resolved_provider = await _resolve_storage_access(user, db, access_token, storage_provider)

    content = await file.read()
    settings = get_settings()
    filename = file.filename or "unknown"
    mime_type = file.content_type or "application/octet-stream"

    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Empty file")
    if not is_upload_size_within_limit(content, settings.max_upload_size_mb):
        raise HTTPException(status_code=400, detail=f"File too large (max {settings.max_upload_size_mb}MB)")
    if not is_allowed_file_extension(filename, settings.allowed_extensions):
        raise HTTPException(
            status_code=400,
            detail=f"File type not allowed. Allowed: {settings.allowed_extensions}",
        )

    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    try:
        vault_doc = await vault_service.upload(
            user_id=user.user_id,
            filename=filename,
            content=content,
            mime_type=mime_type,
            source_module="document_center_intake",
            access_token=real_token,
            storage_provider=resolved_provider,
        )
    except Exception as exc:
        logger.warning(
            "Vault-first upload failed for user %s: %s",
            user.user_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail={
                "error": "vault_upload_failed",
                "message": "The document could not be stored in your vault. No server copy was kept.",
            },
        ) from None

    try:
        analysis = await _analyze_and_mark_processed(
            vault_service=vault_service,
            vault_id=vault_doc.vault_id,
            filename=filename,
            content=content,
            mime_type=mime_type,
            access_token=real_token,
            storage_provider=resolved_provider,
        )
    except VaultIntakeExtractionError:
        logger.info("Vault upload stored but text extraction unavailable for %s", vault_doc.vault_id)
        return VaultIntakeResponse(
            id=vault_doc.vault_id,
            filename=filename,
            status="error",
            doc_type="unknown",
            message="Document is stored in your vault, but Semptify could not read its text yet.",
            vault_id=vault_doc.vault_id,
        )
    except Exception as exc:
        logger.warning(
            "Vault upload stored but Pass 1 analysis failed for %s: %s",
            vault_doc.vault_id,
            type(exc).__name__,
        )
        return VaultIntakeResponse(
            id=vault_doc.vault_id,
            filename=filename,
            status="error",
            doc_type="unknown",
            message="Document is stored in your vault, but Semptify could not finish reading it yet.",
            vault_id=vault_doc.vault_id,
        )

    await _publish_vault_processed(user.user_id, vault_doc.vault_id, analysis.extraction.doc_type.value)
    return _vault_intake_response(
        vault_id=vault_doc.vault_id,
        filename=filename,
        analysis=analysis,
        message="Document stored in your vault and read.",
    )


@router.post("/process/vault/{vault_id}", response_model=VaultIntakeResponse)
async def process_existing_vault_document(
    vault_id: str,
    user: StorageUser = Depends(yellow_access),
    db: AsyncSession = Depends(get_db),
) -> VaultIntakeResponse:
    """Re-run Pass 1 on a vault document using bytes fetched transiently in memory."""
    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    doc = await vault_service.get_document(vault_id)
    if doc is None or doc.user_id != user.user_id:
        raise HTTPException(status_code=404, detail="Document not found in vault")

    storage_provider = (
        _provider_value(doc.storage_provider) or _provider_value(getattr(user, "provider", None)) or "local"
    )
    real_token, _ = await _resolve_storage_access(user, db, None, storage_provider)

    content = await vault_service.get_document_content(vault_id, access_token=real_token)
    if content is None:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "content_unavailable",
                "message": "The document could not be read from your vault right now.",
            },
        )

    filename = doc.filename or doc.safe_filename or "document"
    mime_type = doc.mime_type or "application/octet-stream"
    try:
        analysis = await _analyze_and_mark_processed(
            vault_service=vault_service,
            vault_id=vault_id,
            filename=filename,
            content=content,
            mime_type=mime_type,
            access_token=real_token,
            storage_provider=storage_provider,
        )
    except VaultIntakeExtractionError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "text_extraction_unavailable",
                "message": "Semptify could not extract readable text from this document.",
            },
        ) from exc
    except Exception as exc:
        logger.warning("Vault Pass 1 reprocess failed for %s: %s", vault_id, type(exc).__name__)
        raise HTTPException(
            status_code=422,
            detail={
                "error": "processing_failed",
                "message": "Semptify could not finish reading this document right now.",
            },
        ) from None

    doc_type = analysis.extraction.doc_type.value
    await _publish_vault_processed(user.user_id, vault_id, doc_type)
    return _vault_intake_response(
        vault_id=vault_id,
        filename=filename,
        analysis=analysis,
        message="Document processed successfully from vault",
    )


@router.post("/start")
async def intake_start(body: StartBody, request: Request) -> JSONResponse:
    """Extract -> unverified documents row -> confirm-loop session."""
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})

    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    doc = await vault_service.get_document(body.vault_id)
    if doc is None or doc.user_id != user_id:
        return JSONResponse(status_code=404, content={"error": "document_not_found"})

    storage = await _storage_for(user_id, doc)
    if storage is None:
        return JSONResponse(
            status_code=409,
            content={
                "error": "vault_unavailable",
                "detail": "Document lives outside a connected cloud vault — intake needs the provisioned vault.",
            },
        )

    access_token = None
    async with get_db_session() as db:
        _, token_obj, _ = await ensure_valid_token(user_id, db)
        access_token = token_obj.access_token if token_obj else None
    content = await vault_service.get_document_content(body.vault_id, access_token=access_token)
    if content is None:
        return JSONResponse(status_code=422, content={"error": "content_unavailable"})

    # Register the session now and return it status=processing — the client
    # watches the document while the pipeline runs in a background task and
    # polls GET /{session_id} as regions and fields resolve (Pass 0).
    session = intake_ocr.create_pending_session(
        user_id=user_id,
        vault_id=doc.vault_id,
        filename=doc.filename,
        storage_ref=doc.storage_path,
    )
    asyncio.create_task(intake_ocr.run_intake_pipeline(session, content, storage))
    return JSONResponse(session.to_dict())


@router.get("/{session_id}")
async def intake_state(session_id: str, request: Request) -> JSONResponse:
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})
    session, err = _owned_session(session_id, user_id)
    if err:
        return err
    return JSONResponse(session.to_dict())


@router.post("/{session_id}/answer")
async def intake_answer(session_id: str, body: AnswerBody, request: Request) -> JSONResponse:
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})
    session, err = _owned_session(session_id, user_id)
    if err:
        return err
    try:
        updated = intake_ocr.answer_field(session, body.field_id, body.answer, body.value)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": "field_not_found"})
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"error": str(exc)})
    return JSONResponse(
        {
            "success": True,
            "field": updated.to_dict(),
            "fields_answered": sum(1 for f in session.fields if f.answer),
            "fields_total": len(session.fields),
        }
    )


@router.post("/{session_id}/finalize")
async def intake_finalize(session_id: str, body: FinalizeBody, request: Request) -> JSONResponse:
    """All fields answered -> single vault.db write of fields + state."""
    user_id = _auth(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "not_authenticated"})
    session, err = _owned_session(session_id, user_id)
    if err:
        return err

    from app.services.vault_upload_service import get_vault_service

    doc = await get_vault_service().get_document(session.vault_id)
    storage = await _storage_for(user_id, doc)
    if storage is None:
        return JSONResponse(status_code=409, content={"error": "vault_unavailable"})
    try:
        result = await intake_ocr.finalize(session, storage, doc_type=body.doc_type)
    except VaultDbError as exc:
        return JSONResponse(status_code=409, content={"error": "vault_db_missing", "detail": str(exc)})
    if result.get("success"):
        await _sync_doc_index(session, body.doc_type, result)
    status = 200 if result.get("success") else 422
    return JSONResponse(status_code=status, content=result)


async def _sync_doc_index(session, doc_type_override: str | None, result: dict) -> None:
    """Mirror the finalized review onto the server-side doc index.

    vault.db owns the reviewed fields; the index record carries the
    summary (document_type, processed flag, review_state_json) that the
    document list, checklist, and status filter read. Failures here are
    logged, never raised — the vault write already succeeded.
    """
    try:
        from app.services.vault_upload_service import get_vault_service

        vault_service = get_vault_service()
        doc = await vault_service.get_document(session.vault_id)
        try:
            review_state = json.loads((doc.review_state_json if doc else None) or "{}")
        except Exception:
            review_state = {}
        field_state = review_state.get("field_confirm_state", {})
        for f in session.fields:
            if f.answer == "yes":
                field_state[f.name] = "confirmed"
            elif f.answer == "edit":
                field_state[f.name] = "corrected"
                field_state[f.name + "_value"] = f.final_value
            elif f.answer == "no":
                field_state[f.name] = "rejected"
        review_state["field_confirm_state"] = field_state
        manual = {
            "verified": "verified",
            "in_review": "review",
            "mismatched": "mismatched",
        }.get(result.get("verification_state"))
        if manual:
            review_state["manual_status"] = manual
        await vault_service.index.update(
            session.vault_id,
            document_type=doc_type_override or session.doc_type,
            processed=True,
            review_state_json=json.dumps(review_state),
        )
    except Exception:
        logger.warning("intake finalize index sync failed for %s", session.vault_id)
