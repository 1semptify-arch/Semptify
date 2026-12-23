"""
Court Forms Router
==================
API endpoints for generating court forms:
- Answer to Eviction Complaint
- Motion to Dismiss
- Motion for Continuance
- Counterclaim
- Request for Hearing

Integrates with FormDataHub and DocumentHub for auto-filling.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auto_refresh import ensure_valid_token
from app.core.database import get_db
from app.core.document_hub import get_document_hub
from app.core.event_bus import EventType as BusEventType, event_bus
from app.core.security import StorageUser, red_access
from app.core.utc import utc_now
from app.core.vault_paths import VAULT_ROOT
from app.models.unified_overlay_models import CreateOverlayRequest
from app.services.unified_overlay_manager import UnifiedOverlayManager
from app.services.vault_upload_service import get_vault_service

from .service import form_generator

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/forms", tags=["Court Forms"])


# =============================================================================
# Request/Response Models
# =============================================================================


class FormGenerateRequest(BaseModel):
    """Request to generate a court form."""

    form_type: str  # answer_to_complaint, motion_to_dismiss, etc.
    case_data: dict | None = None  # Override/supplement auto-filled data
    defenses: list[str] | None = None  # Defense types to include
    output_format: str = "html"  # html, pdf, text


class FormResponse(BaseModel):
    """Response with generated form."""

    form_type: str
    title: str
    description: str
    format: str
    content: str  # HTML/text content or base64 PDF
    fields_used: list[str]
    generated_at: str


class FormTypeInfo(BaseModel):
    """Information about a form type."""

    type: str
    title: str
    description: str


class DefenseInfo(BaseModel):
    """Information about a defense type."""

    type: str
    title: str
    statute: str


class LibraryFormRenderRequest(BaseModel):
    """Request to render a library form."""

    field_values: dict
    output_format: str = "pdf"  # html, pdf, text


class LibraryFormSaveRequest(LibraryFormRenderRequest):
    """Request to generate and save a library form to the user's vault."""

    filename: str | None = None


class LibraryFormPacketItem(BaseModel):
    """One form to include in a packet."""

    form_id: str
    field_values: dict


class LibraryFormPacketRequest(BaseModel):
    """Request to assemble a packet of library forms."""

    items: list[LibraryFormPacketItem]
    filename: str = "Court_Filing_Packet.pdf"


class LibraryFormRenderResponse(BaseModel):
    """Response with rendered library form."""

    form_id: str
    title: str
    description: str
    format: str
    content: str
    fields_used: list[str]
    generated_at: str
    missing_required: list[dict[str, str]] = []
    court_rules: list[str] = []
    signature_required: bool = True


class LibraryFormSaveResponse(BaseModel):
    """Response after saving a generated library form to the user's vault."""

    form_id: str
    title: str
    vault_id: str
    overlay_id: str | None = None
    storage_path: str
    storage_provider: str
    filename: str
    generated_at: str
    missing_required: list[dict[str, str]] = []


# =============================================================================
# Endpoints
# =============================================================================


@router.get("/types", response_model=list[FormTypeInfo])
async def list_form_types():
    """
    List all available court form types.

    Returns list of forms that can be generated:
    - answer_to_complaint: Answer to Eviction Complaint
    - motion_to_dismiss: Motion to Dismiss
    - motion_for_continuance: Motion for Continuance
    - counterclaim: Counterclaim
    - request_for_hearing: Request for Hearing
    """
    return form_generator.get_available_forms()


@router.get("/defenses", response_model=list[DefenseInfo])
async def list_defense_types():
    """
    List all available defense types for Answer forms.

    Returns defenses with their legal citations:
    - improper_notice: Notice defects
    - retaliation: Retaliatory eviction
    - habitability: Warranty of habitability
    - improper_service: Service defects
    - rent_escrow: Rent paid/escrowed
    - discrimination: Fair housing violations
    - waiver: Landlord waived right to evict
    - cure_within_time: Violation cured
    """
    return form_generator.get_available_defenses()


@router.post("/generate", response_model=FormResponse)
async def generate_form(
    request: FormGenerateRequest,
    user: StorageUser = Depends(red_access),
    db: AsyncSession = Depends(get_db),
):
    """
    Generate a court form with auto-filled data.

    Form will be populated from FormDataHub + any provided case_data.
    Creates a FORM_FILL overlay in user's vault for tracking.
    For Answer forms, include defense types to add defense paragraphs.

    Example:
    ```json
    {
        "form_type": "answer_to_complaint",
        "defenses": ["improper_notice", "habitability", "retaliation"],
        "output_format": "html"
    }
    ```
    """
    # Layer 1: Cloud vault — tenant name, landlord, address (PII lives in vault)
    case_data = {}
    try:
        from app.modules.public_forms.router import load_tenant_autofill

        vault_data = await load_tenant_autofill(user.user_id)
        if vault_data.get("tenant_name"):
            case_data["defendant_name"] = vault_data["tenant_name"]
            case_data["tenant_name"] = vault_data["tenant_name"]
        if vault_data.get("landlord_name"):
            case_data["plaintiff_name"] = vault_data["landlord_name"]
            case_data["landlord_name"] = vault_data["landlord_name"]
        if vault_data.get("property_address"):
            case_data["defendant_address"] = vault_data["property_address"]
            case_data["property_address"] = vault_data["property_address"]
        if vault_data.get("landlord_address"):
            case_data["plaintiff_address"] = vault_data["landlord_address"]
    except Exception as e:
        logger.warning("court_forms: vault autofill unavailable: %s", e)

    # Layer 2: FormDataHub — case number, hearing date, extracted document data
    try:
        from app.services.form_data import get_form_data_service

        form_service = get_form_data_service(user.user_id)
        if form_service:
            await form_service.load()
            hub_data = form_service.get_answer_form_data()
            for key, value in hub_data.items():
                if key not in case_data or not case_data[key]:
                    case_data[key] = value
    except Exception as e:
        logger.warning(f"Could not load FormDataHub: {e}")

    # Layer 3: caller-provided overrides
    if request.case_data:
        case_data.update(request.case_data)

    case_data.setdefault("defendant_name", user.user_id)

    # Generate form
    result = await form_generator.generate_form(
        form_type=request.form_type,
        case_data=case_data,
        defenses=request.defenses,
        output_format=request.output_format,
    )

    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])

    # Convert bytes to base64 for PDF
    content = result["content"]
    if isinstance(content, bytes):
        import base64

        content = base64.b64encode(content).decode("utf-8")

    # Create FORM_FILL overlay in user's vault
    try:
        from app.core.overlay_types import OverlayType
        from app.core.user_id import get_provider_from_user_id
        from app.models.unified_overlay_models import CreateOverlayRequest
        from app.services.storage import get_provider
        from app.services.unified_overlay_manager import UnifiedOverlayManager

        provider_code = get_provider_from_user_id(user.user_id) or "google_drive"
        _, token_obj, _ = await ensure_valid_token(user.user_id, db)
        token = token_obj.access_token if token_obj else None
        if token:
            storage_provider = get_provider(provider_code, access_token=token)
            overlay_manager = UnifiedOverlayManager(storage_provider, user.user_id)

            # Build checklist from form fields
            checklist = result.get("fields_used", [])

            # Determine jurisdiction from case data
            jurisdiction = case_data.get("county", case_data.get("court_county", "Unknown"))

            overlay_request = CreateOverlayRequest(
                overlay_type=OverlayType.FORM_FILL,
                document_id=f"form_{request.form_type}",
                vault_path=f"{VAULT_ROOT}/forms/{request.form_type}",
                payload={
                    "form_type": request.form_type,
                    "form_title": result["title"],
                    "jurisdiction": jurisdiction,
                    "generated_at": result["generated_at"],
                    "checklist": checklist,
                    "defenses_selected": request.defenses or [],
                    "output_format": request.output_format,
                },
                metadata={
                    "source": "court_forms_api",
                    "form_description": result["description"],
                },
            )

            overlay_response = await overlay_manager.create_overlay(overlay_request)
            if overlay_response.success:
                logger.info(f"Created FORM_FILL overlay {overlay_response.overlay_id} for {request.form_type}")
            else:
                logger.warning(f"Failed to create FORM_FILL overlay: {overlay_response.message}")
    except Exception as e:
        logger.warning(f"Could not create FORM_FILL overlay: {e}")

    # Publish event to brain/event bus (non-blocking)
    try:
        await event_bus.publish(
            BusEventType.COURT_FORM_GENERATED,
            {
                "user_id": user.user_id,
                "form_type": result["form_type"],
                "title": result["title"],
                "generated_at": result["generated_at"],
            },
        )
    except Exception as e:
        logger.warning(f"Optional form data service enrichment failed: {e}")
        pass  # Event publishing is optional

    return FormResponse(
        form_type=result["form_type"],
        title=result["title"],
        description=result["description"],
        format=result["format"],
        content=content,
        fields_used=result["fields_used"],
        generated_at=result["generated_at"],
    )


@router.get("/generate/{form_type}", response_class=HTMLResponse)
async def generate_form_html(
    form_type: str,
    defenses: str | None = None,  # Comma-separated defense types
    user: StorageUser = Depends(red_access),
):
    """
    Generate a court form and return HTML directly.

    Useful for preview in browser or embedding in UI.

    Query params:
    - defenses: Comma-separated list of defense types

    Example: /api/forms/generate/answer_to_complaint?defenses=improper_notice,habitability
    """
    # Layer 1: Cloud vault
    case_data = {}
    try:
        from app.modules.public_forms.router import load_tenant_autofill

        vault_data = await load_tenant_autofill(user.user_id)
        if vault_data.get("tenant_name"):
            case_data["defendant_name"] = vault_data["tenant_name"]
            case_data["tenant_name"] = vault_data["tenant_name"]
        if vault_data.get("landlord_name"):
            case_data["plaintiff_name"] = vault_data["landlord_name"]
        if vault_data.get("property_address"):
            case_data["defendant_address"] = vault_data["property_address"]
            case_data["property_address"] = vault_data["property_address"]
        if vault_data.get("landlord_address"):
            case_data["plaintiff_address"] = vault_data["landlord_address"]
    except Exception as e:
        logger.warning("court_forms: vault autofill unavailable: %s", e)

    # Layer 2: FormDataHub — case number, hearing date, document extraction
    try:
        from app.services.form_data import get_form_data_service

        form_service = get_form_data_service(user.user_id)
        if form_service:
            await form_service.load()
            hub_data = form_service.get_answer_form_data()
            for key, value in hub_data.items():
                if key not in case_data or not case_data[key]:
                    case_data[key] = value
    except Exception as e:
        logger.warning(f"Could not load FormDataHub: {e}")

    case_data.setdefault("defendant_name", user.user_id)

    # Parse defenses
    defense_list = defenses.split(",") if defenses else None

    # Generate HTML form
    result = await form_generator.generate_form(
        form_type=form_type,
        case_data=case_data,
        defenses=defense_list,
        output_format="html",
    )

    if "error" in result:
        return HTMLResponse(f"<h1>Error</h1><p>{result['error']}</p>", status_code=400)

    return HTMLResponse(result["content"])


@router.get("/download/{form_type}")
async def download_form_pdf(
    form_type: str,
    defenses: str | None = None,
    user: StorageUser = Depends(red_access),
):
    """
    Generate and download a court form as PDF.

    Returns PDF file for download/printing.
    """
    # Layer 1: Cloud vault
    case_data = {}
    try:
        from app.modules.public_forms.router import load_tenant_autofill

        vault_data = await load_tenant_autofill(user.user_id)
        if vault_data.get("tenant_name"):
            case_data["defendant_name"] = vault_data["tenant_name"]
            case_data["tenant_name"] = vault_data["tenant_name"]
        if vault_data.get("landlord_name"):
            case_data["plaintiff_name"] = vault_data["landlord_name"]
        if vault_data.get("property_address"):
            case_data["defendant_address"] = vault_data["property_address"]
            case_data["property_address"] = vault_data["property_address"]
        if vault_data.get("landlord_address"):
            case_data["plaintiff_address"] = vault_data["landlord_address"]
    except Exception as e:
        logger.warning("court_forms: vault autofill unavailable: %s", e)

    # Layer 2: FormDataHub — case number, hearing date
    try:
        from app.services.form_data import get_form_data_service

        form_service = get_form_data_service(user.user_id)
        if form_service:
            await form_service.load()
            hub_data = form_service.get_answer_form_data()
            for key, value in hub_data.items():
                if key not in case_data or not case_data[key]:
                    case_data[key] = value
    except Exception as e:
        logger.warning(f"Could not load FormDataHub: {e}")

    case_data.setdefault("defendant_name", user.user_id)

    # Parse defenses
    defense_list = defenses.split(",") if defenses else None

    # Generate PDF
    result = await form_generator.generate_form(
        form_type=form_type,
        case_data=case_data,
        defenses=defense_list,
        output_format="pdf",
    )

    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])

    content = result["content"]

    # Determine content type
    if isinstance(content, bytes):
        media_type = "application/pdf"
        filename = f"{form_type}_{utc_now().strftime('%Y%m%d')}.pdf"
    else:
        # Fallback to HTML
        media_type = "text/html"
        filename = f"{form_type}_{utc_now().strftime('%Y%m%d')}.html"
        content = content.encode("utf-8")

    return Response(
        content=content, media_type=media_type, headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@router.post("/preview")
async def preview_form(
    request: FormGenerateRequest,
    user: StorageUser = Depends(red_access),
):
    """
    Preview form data mapping without generating full form.

    Shows which fields will be populated and from where.
    Useful for debugging data flow.
    """
    from .service import FORM_MAPPINGS

    if request.form_type not in FORM_MAPPINGS:
        raise HTTPException(status_code=400, detail=f"Unknown form type. Available: {list(FORM_MAPPINGS.keys())}")

    mapping = FORM_MAPPINGS[request.form_type]

    # Layer 1: Cloud vault
    case_data = {}
    try:
        from app.modules.public_forms.router import load_tenant_autofill

        vault_data = await load_tenant_autofill(user.user_id)
        if vault_data.get("tenant_name"):
            case_data["defendant_name"] = vault_data["tenant_name"]
            case_data["tenant_name"] = vault_data["tenant_name"]
        if vault_data.get("landlord_name"):
            case_data["plaintiff_name"] = vault_data["landlord_name"]
        if vault_data.get("property_address"):
            case_data["defendant_address"] = vault_data["property_address"]
            case_data["property_address"] = vault_data["property_address"]
        if vault_data.get("landlord_address"):
            case_data["plaintiff_address"] = vault_data["landlord_address"]
    except Exception as e:
        logger.warning(f"Optional form data service enrichment failed: {e}")

    # Layer 2: FormDataHub
    try:
        from app.services.form_data import get_form_data_service

        form_service = get_form_data_service(user.user_id)
        if form_service:
            await form_service.load()
            hub_data = form_service.get_answer_form_data()
            for key, value in hub_data.items():
                if key not in case_data or not case_data[key]:
                    case_data[key] = value
    except Exception as e:
        logger.warning(f"Optional form data service enrichment failed: {e}")

    if request.case_data:
        case_data.update(request.case_data)

    # Show field mapping
    field_preview = {}
    for form_field, source_fields in mapping["fields"].items():
        value = None
        source = None
        for src in source_fields:
            if src in case_data and case_data[src]:
                value = case_data[src]
                source = src
                break

        field_preview[form_field] = {
            "value": value,
            "source": source,
            "possible_sources": source_fields,
            "populated": value is not None,
        }

    return {
        "form_type": request.form_type,
        "title": mapping["title"],
        "description": mapping["description"],
        "sections": mapping.get("sections", []),
        "fields": field_preview,
        "defenses_requested": request.defenses,
        "available_case_data": list(case_data.keys()),
    }


@router.get("/quick-answer")
async def quick_generate_answer(
    case_number: str | None = None,
    defendant_name: str | None = None,
    defenses: str = "improper_notice",
    user: StorageUser = Depends(red_access),
):
    """
    Quick endpoint to generate Answer to Eviction Complaint.

    Query params:
    - case_number: Override case number
    - defendant_name: Override defendant name
    - defenses: Comma-separated defense types (default: improper_notice)

    Returns HTML form ready for printing.
    """
    # Layer 1: Cloud vault
    case_data = {}
    try:
        from app.modules.public_forms.router import load_tenant_autofill

        vault_data = await load_tenant_autofill(user.user_id)
        if vault_data.get("tenant_name"):
            case_data["defendant_name"] = vault_data["tenant_name"]
            case_data["tenant_name"] = vault_data["tenant_name"]
        if vault_data.get("landlord_name"):
            case_data["plaintiff_name"] = vault_data["landlord_name"]
        if vault_data.get("property_address"):
            case_data["defendant_address"] = vault_data["property_address"]
            case_data["property_address"] = vault_data["property_address"]
        if vault_data.get("landlord_address"):
            case_data["plaintiff_address"] = vault_data["landlord_address"]
    except Exception as e:
        logger.warning(f"Optional form data service enrichment failed: {e}")

    # Layer 2: FormDataHub
    try:
        from app.services.form_data import get_form_data_service

        form_service = get_form_data_service(user.user_id)
        if form_service:
            await form_service.load()
            hub_data = form_service.get_answer_form_data()
            for key, value in hub_data.items():
                if key not in case_data or not case_data[key]:
                    case_data[key] = value
    except Exception as e:
        logger.warning(f"Optional form data service enrichment failed: {e}")

    if case_number:
        case_data["case_number"] = case_number
    if defendant_name:
        case_data["defendant_name"] = defendant_name

    case_data.setdefault("defendant_name", user.user_id)

    defense_list = defenses.split(",") if defenses else ["improper_notice"]

    result = await form_generator.generate_form(
        form_type="answer_to_complaint",
        case_data=case_data,
        defenses=defense_list,
        output_format="html",
    )

    return HTMLResponse(result["content"])


# =============================================================================
# Dynamic Form Library (CIV/HOU/Rule 60.02 forms)
# =============================================================================


@router.get("/library", response_model=list[dict])
async def list_library_forms():
    """List all forms in the JSON library."""
    return form_generator.get_library_forms()


@router.get("/library/{form_id}")
async def get_library_form_definition(form_id: str):
    """Get a single form definition from the library."""
    form = form_generator.get_library_form(form_id)
    if not form:
        raise HTTPException(status_code=404, detail=f"Unknown form: {form_id}")
    return form


@router.post("/library/{form_id}/render", response_model=LibraryFormRenderResponse)
async def render_library_form(
    form_id: str,
    request: LibraryFormRenderRequest,
    user: StorageUser = Depends(red_access),
):
    """Render a library form as HTML, text, or base64 PDF."""
    result = await form_generator.generate_form(
        form_type=form_id,
        case_data=request.field_values,
        output_format=request.output_format,
    )
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])

    content = result["content"]
    if isinstance(content, bytes):
        import base64

        content = base64.b64encode(content).decode("utf-8")

    return LibraryFormRenderResponse(
        form_id=form_id,
        title=result["title"],
        description=result["description"],
        format=request.output_format,
        content=content,
        fields_used=result["fields_used"],
        generated_at=result["generated_at"],
        missing_required=result.get("missing_required", []),
        court_rules=result.get("court_rules", []),
        signature_required=result.get("signature_required", True),
    )


@router.post("/library/{form_id}/save", response_model=LibraryFormSaveResponse)
async def save_library_form(
    form_id: str,
    request: LibraryFormSaveRequest,
    user: StorageUser = Depends(red_access),
    db: AsyncSession = Depends(get_db),
):
    """Generate a library form as PDF and save it to the user's connected vault."""
    from app.core.overlay_types import OverlayType
    from app.core.user_id import get_provider_from_user_id
    from app.services.storage import get_provider

    # Generate PDF
    result = await form_generator.generate_form(
        form_type=form_id,
        case_data=request.field_values,
        output_format="pdf",
    )
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])

    pdf_bytes = result["content"]
    if not isinstance(pdf_bytes, bytes):
        raise HTTPException(status_code=500, detail="PDF generation did not produce bytes")

    # Determine storage provider and token
    provider_code = get_provider_from_user_id(user.user_id) or "local"
    _, token_obj, _ = await ensure_valid_token(user.user_id, db)
    token = token_obj.access_token if token_obj else None

    # Save the PDF to the user's vault
    vault_service = get_vault_service()
    filename = request.filename or f"{form_id}_{utc_now().strftime('%Y%m%d')}.pdf"
    try:
        vault_doc = await vault_service.upload(
            user_id=user.user_id,
            filename=filename,
            content=pdf_bytes,
            mime_type="application/pdf",
            document_type="court_form",
            description=f"{result['title']} generated via court forms library",
            tags=["court_forms", form_id, result.get('case_type', form_id)],
            source_module="court_forms",
            access_token=token,
            storage_provider=provider_code,
        )
    except Exception as exc:
        logger.exception("Vault upload failed for %s: %s", form_id, exc)
        raise HTTPException(status_code=500, detail="Could not save form to vault") from exc

    # Create a FORM_FILL overlay attached to the generated PDF
    # Local/dev storage has no live cloud provider, so overlay creation is best-effort.
    overlay_id = None
    if token and provider_code and provider_code != "local":
        try:
            storage_provider = get_provider(provider_code, access_token=token)
            overlay_manager = UnifiedOverlayManager(storage_provider, user.user_id)

            overlay_request = CreateOverlayRequest(
                overlay_type=OverlayType.FORM_FILL,
                document_id=vault_doc.vault_id,
                vault_path=vault_doc.storage_path,
                payload={
                    "form_id": form_id,
                    "form_title": result["title"],
                    "field_values": request.field_values,
                    "court_rules": result.get("court_rules", []),
                    "generated_at": result["generated_at"],
                    "fields_used": result.get("fields_used", []),
                    "missing_required": result.get("missing_required", []),
                },
                metadata={
                    "source": "court_forms_library",
                    "form_description": result["description"],
                    "storage_provider": vault_doc.storage_provider,
                },
            )
            overlay_response = await overlay_manager.create_overlay(overlay_request)
            if overlay_response.success:
                overlay_id = overlay_response.overlay_id
            else:
                logger.warning("FORM_FILL overlay failed: %s", overlay_response.message)
        except Exception as exc:
            logger.warning("Could not create FORM_FILL overlay: %s", exc)

    return LibraryFormSaveResponse(
        form_id=form_id,
        title=result["title"],
        vault_id=vault_doc.vault_id,
        overlay_id=overlay_id,
        storage_path=vault_doc.storage_path,
        storage_provider=vault_doc.storage_provider,
        filename=filename,
        generated_at=result["generated_at"],
        missing_required=result.get("missing_required", []),
    )


@router.post("/library/packet")
async def generate_library_packet(
    request: LibraryFormPacketRequest,
    user: StorageUser = Depends(red_access),
):
    """Generate multiple library forms and merge them into one PDF packet."""
    packet_bytes = await form_generator.assemble_packet(
        [item.model_dump() for item in request.items]
    )
    if not packet_bytes:
        raise HTTPException(status_code=400, detail="No forms could be generated for packet")

    import base64

    content = base64.b64encode(packet_bytes).decode("utf-8")
    return {
        "filename": request.filename,
        "content": content,
        "form_ids": [item.form_id for item in request.items],
    }


# =============================================================================
# Document Hub Integration - Auto-fill forms from uploaded documents
# =============================================================================


@router.get("/autofill/{form_type}")
async def get_autofill_data(
    form_type: str,
    user: StorageUser = Depends(red_access),
):
    """
    Get auto-fill data for a form type from uploaded documents.

    Returns field values extracted from documents that can be used
    to pre-populate the specified form type.

    Supported form_types:
    - HOU301: Answer to Eviction Complaint
    - HOU302: Motion to Dismiss
    - HOU303: Motion for Continuance
    - HOU304: Counterclaim
    - GENERAL: Generic form fields
    """
    hub = get_document_hub()
    case_data = await hub.get_case_data(user.user_id)
    autofill = await hub.get_form_autofill(user.user_id, form_type, case_data=case_data)

    return {
        "form_type": form_type,
        "autofill_data": autofill,
        "documents_analyzed": case_data.document_count,
        "confidence_score": case_data.confidence_score,
        "source": "document_extraction",
    }


@router.post("/generate-from-documents")
async def generate_form_from_documents(
    form_type: str = Query(..., description="Form type: answer_to_complaint, motion_to_dismiss, etc."),
    defenses: str | None = Query(None, description="Comma-separated defense types"),
    output_format: str = Query("html", description="Output format: html, pdf, text"),
    user: StorageUser = Depends(red_access),
):
    """
    Generate a court form using data extracted from uploaded documents.

    This combines data from:
    1. DocumentHub (extracted from uploaded documents)
    2. FormDataHub (user-entered form data)

    Document-extracted data takes priority for critical fields like
    case number, hearing date, and party names.
    """
    # Layer 1: Cloud vault — tenant name, landlord, address
    form_data = {}
    try:
        from app.modules.public_forms.router import load_tenant_autofill

        vault_data = await load_tenant_autofill(user.user_id)
        if vault_data.get("tenant_name"):
            form_data["defendant_name"] = vault_data["tenant_name"]
            form_data["tenant_name"] = vault_data["tenant_name"]
        if vault_data.get("landlord_name"):
            form_data["plaintiff_name"] = vault_data["landlord_name"]
        if vault_data.get("property_address"):
            form_data["defendant_address"] = vault_data["property_address"]
            form_data["property_address"] = vault_data["property_address"]
        if vault_data.get("landlord_address"):
            form_data["plaintiff_address"] = vault_data["landlord_address"]
    except Exception as e:
        logger.warning("court_forms: vault autofill unavailable: %s", e)

    # Layer 2: Document extraction — case number, hearing date, financials
    hub = get_document_hub()
    case_data = await hub.get_case_data(user.user_id)
    doc_autofill = await hub.get_form_autofill(user.user_id, "GENERAL", case_data=case_data)

    # Merge document data without overwriting vault data
    for key, value in doc_autofill.items():
        if key not in form_data or not form_data[key]:
            form_data[key] = value

    # Add additional extracted data
    form_data["case_number"] = case_data.primary_case_number or form_data.get("case_number")
    form_data["hearing_date"] = case_data.hearing_date or form_data.get("hearing_date")
    form_data["hearing_time"] = case_data.hearing_time or form_data.get("hearing_time")
    form_data["plaintiff_name"] = case_data.landlord_name or form_data.get("plaintiff_name")
    form_data["defendant_name"] = case_data.tenant_name or form_data.get("defendant_name")
    form_data["property_address"] = case_data.property_address or form_data.get("property_address")
    form_data["rent_amount"] = case_data.rent_amount or form_data.get("rent_amount")
    form_data["rent_claimed"] = case_data.rent_claimed or form_data.get("rent_claimed")
    form_data["deposit_amount"] = case_data.deposit_amount or form_data.get("deposit_amount")
    form_data["total_claimed"] = case_data.total_claimed or form_data.get("total_claimed")
    form_data["answer_deadline"] = case_data.answer_deadline or form_data.get("answer_deadline")

    # Add matched statutes for legal references
    form_data["applicable_statutes"] = case_data.matched_statutes

    # Layer 3: FormDataHub — fill any remaining gaps
    try:
        from app.services.form_data import get_form_data_service

        form_service = get_form_data_service(user.user_id)
        if form_service:
            await form_service.load()
            hub_data = form_service.get_answer_form_data()
            for key, value in hub_data.items():
                if key not in form_data or not form_data[key]:
                    form_data[key] = value
    except Exception as e:
        logger.warning(f"Could not load FormDataHub: {e}")

    # Set defendant name from user if still empty
    form_data.setdefault("defendant_name", user.user_id)

    # Parse defenses
    defense_list = defenses.split(",") if defenses else None

    # Auto-suggest defenses based on documents if not specified
    if not defense_list and doc_autofill.get("suggested_defenses"):
        defense_list = doc_autofill["suggested_defenses"]

    # Generate the form
    result = await form_generator.generate_form(
        form_type=form_type,
        case_data=form_data,
        defenses=defense_list,
        output_format=output_format,
    )

    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])

    # Convert bytes to base64 for PDF
    content = result["content"]
    if isinstance(content, bytes):
        import base64

        content = base64.b64encode(content).decode("utf-8")

    return FormResponse(
        form_type=result["form_type"],
        title=result["title"],
        description=result["description"],
        format=result["format"],
        content=content,
        fields_used=result["fields_used"],
        generated_at=result["generated_at"],
    )


@router.get("/document-data-preview")
async def preview_document_data(
    user: StorageUser = Depends(red_access),
):
    """
    Preview all data extracted from documents that can be used for forms.

    This shows:
    - All extracted fields with their values
    - Which forms each field applies to
    - Confidence level for each extraction
    - Suggested defenses and counterclaims based on document types
    """
    hub = get_document_hub()
    case_data = await hub.get_case_data(user.user_id)

    # Get autofill for each form type
    form_autofills = {
        "HOU301_answer": await hub.get_form_autofill(user.user_id, "HOU301", case_data=case_data),
        "HOU302_dismiss": await hub.get_form_autofill(user.user_id, "HOU302", case_data=case_data),
        "HOU303_continuance": await hub.get_form_autofill(user.user_id, "HOU303", case_data=case_data),
        "HOU304_counterclaim": await hub.get_form_autofill(user.user_id, "HOU304", case_data=case_data),
        "GENERAL": await hub.get_form_autofill(user.user_id, "GENERAL", case_data=case_data),
    }

    return {
        "documents_analyzed": case_data.document_count,
        "documents_by_type": case_data.documents_by_type,
        "urgency_level": case_data.urgency_level,
        "confidence_score": case_data.confidence_score,
        "core_data": {
            "case_number": case_data.primary_case_number,
            "plaintiff_name": case_data.landlord_name,
            "defendant_name": case_data.tenant_name,
            "property_address": case_data.property_address,
            "hearing_date": case_data.hearing_date,
            "answer_deadline": case_data.answer_deadline,
        },
        "financial_data": {
            "rent_amount": case_data.rent_amount,
            "rent_claimed": case_data.rent_claimed,
            "deposit_amount": case_data.deposit_amount,
            "late_fees": case_data.late_fees,
            "total_claimed": case_data.total_claimed,
        },
        "legal_data": {
            "matched_statutes": case_data.matched_statutes,
            "law_references_count": len(case_data.law_references),
        },
        "form_autofills": form_autofills,
        "action_items_count": len(case_data.action_items),
        "urgent_actions_count": len(case_data.urgent_actions),
    }


# =============================================================================
# Module Contracts — SSOT signatures, visible in admin contract browser
# =============================================================================

try:
    from app.core.module_contracts import FunctionGroupContract, register_function_group

    register_function_group(
        FunctionGroupContract(
            module="court_forms",
            group_name="form_generate",
            title="Court Form Generation (SSOT)",
            description=(
                "CANONICAL form generation via POST /api/court-forms/generate. "
                "Creates FORM_FILL overlay in user's vault with filled form data. "
                "Uses oauth_token_manager + services.storage.get_provider pattern (NOT storage_factory). "
                "Required CreateOverlayRequest fields: overlay_type, document_id, vault_path, payload, metadata."
            ),
            inputs=("form_type", "case_data", "defenses", "output_format", "user_id"),
            outputs=("content", "form_type", "fields_used", "overlay_id"),
            dependencies=(
                "app.modules.court_forms.router",
                "app.services.unified_overlay_manager.UnifiedOverlayManager",
                "app.core.overlay_types.OverlayType.FORM_FILL",
            ),
            deterministic=True,
        )
    )

    register_function_group(
        FunctionGroupContract(
            module="court_forms",
            group_name="form_autofill",
            title="Form Auto-fill from Documents (SSOT)",
            description=(
                "CANONICAL auto-fill via GET /api/court-forms/autofill/{form_type}. "
                "Extracts data from uploaded documents to pre-fill court forms. "
                "Returns field mappings for form pre-population."
            ),
            inputs=("form_type", "user_id"),
            outputs=("form_autofills", "case_data"),
            dependencies=(
                "app.modules.court_forms.router",
                "app.services.document_intake",
            ),
            deterministic=True,
        )
    )

except Exception as exc:
    import logging

    logging.getLogger(__name__).warning("court_forms contract registration failed: %s", exc)
