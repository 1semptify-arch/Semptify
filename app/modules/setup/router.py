"""
Setup Wizard Router
Guides users through initial system configuration.
Ensures all data is properly collected and integrated before use.
"""

import logging
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from app.core.security import StorageUser, yellow_access
from app.core.utc import utc_now

logger = logging.getLogger(__name__)


router = APIRouter()


# =============================================================================
# Data Models
# =============================================================================


class UserProfile(BaseModel):
    """User's personal information"""

    full_name: str = Field(..., min_length=2, max_length=100)
    email: str | None = None
    phone: str | None = None
    address: str = Field(..., min_length=5)
    city: str = Field(..., min_length=2)
    state: str = Field(default="MN", max_length=2)
    zip_code: str = Field(..., min_length=5, max_length=10)


class PartyInfo(BaseModel):
    """Information about a party (landlord/property manager)"""

    name: str = Field(..., min_length=2)
    address: str | None = None
    city: str | None = None
    state: str | None = "MN"
    zip_code: str | None = None
    phone: str | None = None
    email: str | None = None
    attorney_name: str | None = None
    attorney_bar_number: str | None = None


class CaseInfo(BaseModel):
    """Case information from summons/complaint"""

    case_number: str = Field(..., min_length=5, description="Court case number")
    court_name: str = Field(default="Dakota County District Court")
    court_county: str = Field(default="Dakota")
    judicial_district: str = Field(default="First Judicial District")

    # Property info
    property_address: str = Field(..., min_length=5)
    property_city: str = Field(..., min_length=2)
    property_state: str = Field(default="MN")
    property_zip: str = Field(..., min_length=5)
    unit_number: str | None = None

    # Landlord/Plaintiff
    landlord: PartyInfo

    # Key dates
    notice_date: str | None = None
    notice_type: str | None = None  # 14-day, 30-day, etc.
    summons_date: str | None = None
    hearing_date: str | None = None
    hearing_time: str | None = None

    # Amounts
    rent_claimed: float | None = None
    late_fees_claimed: float | None = None
    other_fees_claimed: float | None = None

    # Lease info
    monthly_rent: float | None = None
    security_deposit: float | None = None
    lease_start_date: str | None = None
    lease_end_date: str | None = None
    lease_type: str | None = "month-to-month"


class StorageConfig(BaseModel):
    """Cloud storage configuration"""

    provider: str = Field(..., description="google_drive, onedrive, dropbox, or local")
    connected: bool = False
    folder_path: str | None = None


class SetupProgress(BaseModel):
    """Track setup wizard progress"""

    current_step: int = 1
    total_steps: int = 7
    steps_completed: list[int] = []
    profile_complete: bool = False
    case_info_complete: bool = False
    storage_complete: bool = False
    documents_uploaded: bool = False
    documents_processed: bool = False
    review_complete: bool = False


class SetupStatus(BaseModel):
    """Overall setup status"""

    is_complete: bool = False
    progress: SetupProgress
    profile: dict | None = None
    case_info: dict | None = None
    storage: dict | None = None
    documents_count: int = 0
    timeline_events_count: int = 0


# =============================================================================
# In-Memory Storage (will persist to DB)
# =============================================================================

# Temporary storage for setup data (per user)
_setup_data: dict = {}


def get_user_setup(user_id: str) -> dict:
    """Get or create setup data for user"""
    if user_id not in _setup_data:
        _setup_data[user_id] = {
            "progress": {
                "current_step": 1,
                "total_steps": 7,
                "steps_completed": [],
                "profile_complete": False,
                "case_info_complete": False,
                "storage_complete": False,
                "documents_uploaded": False,
                "documents_processed": False,
                "review_complete": False,
            },
            "profile": None,
            "case_info": None,
            "storage": {"provider": "local", "connected": True},
            "documents": [],
        }
    return _setup_data[user_id]


# =============================================================================
# Endpoints
# =============================================================================


@router.get("/check")
async def check_setup_needed():
    """
    Public endpoint - no auth required.
    Used by launcher to determine if setup wizard should be shown.
    Returns simple boolean for first-run detection.
    """
    # Check if any user has completed setup (simple file-based check)
    setup_marker = Path(__file__).resolve().parents[2] / "data" / ".setup_complete"

    return {
        "setup_complete": setup_marker.exists(),
        "redirect": "/command-center" if setup_marker.exists() else "/setup",
    }


@router.post("/skip")
async def skip_setup():
    """
    Skip setup wizard (for development/demo mode).
    Creates the setup_complete marker without going through the wizard.
    """
    marker_path = Path(__file__).resolve().parents[2] / "data" / ".setup_complete"
    marker_path.parent.mkdir(parents=True, exist_ok=True)

    with marker_path.open("w") as f:
        f.write(f"Setup skipped at {utc_now().isoformat()}")

    return {
        "status": "skipped",
        "message": "Setup wizard skipped. You can configure later via settings.",
        "redirect": "/command-center",
    }


@router.post("/reset")
async def reset_setup(
    user: StorageUser = Depends(yellow_access),
):
    """
    Reset setup wizard (for development/testing).
    Removes the setup_complete marker to re-trigger the wizard.
    Requires authentication.
    """
    marker_path = Path(__file__).resolve().parents[2] / "data" / ".setup_complete"

    if marker_path.exists():
        marker_path.unlink()
        return {
            "status": "reset",
            "message": "Setup wizard will show again on next visit.",
            "redirect": "/setup",
        }

    return {"status": "already_reset", "message": "Setup was not completed.", "redirect": "/setup"}


@router.get("/status")
async def get_setup_status(
    user: StorageUser = Depends(yellow_access),
) -> SetupStatus:
    """
    Get current setup wizard status.

    Returns progress through the wizard and what's been completed.
    """
    setup = get_user_setup(user.user_id)

    # Count documents — the tenant's vault.db is the only manifest.
    from app.services.vault_upload_service import get_vault_service

    try:
        docs = await get_vault_service().get_user_documents(user.user_id)
    except Exception:
        docs = []

    return SetupStatus(
        is_complete=setup["progress"]["review_complete"],
        progress=SetupProgress(**setup["progress"]),
        profile=setup["profile"],
        case_info=setup["case_info"],
        storage=setup["storage"],
        documents_count=len(docs),
        timeline_events_count=0,  # Will count from DB
    )


@router.post("/profile")
async def save_profile(
    profile: UserProfile,
    user: StorageUser = Depends(yellow_access),
):
    """
    Step 2: Save user profile information.

    This is the tenant's personal information that will appear on court forms.
    """
    setup = get_user_setup(user.user_id)
    setup["profile"] = profile.model_dump()
    setup["progress"]["profile_complete"] = True

    if 2 not in setup["progress"]["steps_completed"]:
        setup["progress"]["steps_completed"].append(2)

    # Update Form Data Hub
    from app.services.form_data import get_form_data_service

    service = get_form_data_service(user.user_id)
    await service.load()
    service.update_case_info(
        {
            "tenant": {
                "name": profile.full_name,
                "address": profile.address,
                "city": profile.city,
                "state": profile.state,
                "zip_code": profile.zip_code,
                "phone": profile.phone or "",
                "email": profile.email or "",
            }
        }
    )

    return {
        "status": "saved",
        "message": "Profile saved successfully",
        "next_step": 3,
    }


@router.get("/profile")
async def get_profile(
    user: StorageUser = Depends(yellow_access),
):
    """Get saved profile information."""
    setup = get_user_setup(user.user_id)
    return {
        "profile": setup["profile"],
        "complete": setup["progress"]["profile_complete"],
    }


@router.post("/case")
async def save_case_info(
    case_info: CaseInfo,
    user: StorageUser = Depends(yellow_access),
):
    """
    Step 3: Save case information.

    Information from the summons and complaint documents.
    This data populates all court forms.
    """
    setup = get_user_setup(user.user_id)
    setup["case_info"] = case_info.model_dump()
    setup["progress"]["case_info_complete"] = True

    if 3 not in setup["progress"]["steps_completed"]:
        setup["progress"]["steps_completed"].append(3)

    # Calculate answer deadline (7 days from summons for eviction)
    answer_deadline = None
    if case_info.summons_date:
        try:
            summons = datetime.strptime(case_info.summons_date, "%Y-%m-%d")
            answer_deadline = (summons + timedelta(days=7)).strftime("%Y-%m-%d")
        except ValueError as e:
            logger.warning(f"Calendar/deadline query failed: {e}")

    # Update Form Data Hub
    from app.services.form_data import get_form_data_service

    service = get_form_data_service(user.user_id)
    await service.load()

    update_data = {
        "case_number": case_info.case_number,
        "court_name": case_info.court_name,
        "county": case_info.court_county,
        "judicial_district": case_info.judicial_district,
        "property_address": case_info.property_address,
        "property_city": case_info.property_city,
        "property_state": case_info.property_state,
        "property_zip": case_info.property_zip,
        "unit_number": case_info.unit_number or "",
        "notice_date": case_info.notice_date or "",
        "notice_type": case_info.notice_type or "",
        "summons_date": case_info.summons_date or "",
        "answer_deadline": answer_deadline or "",
        "hearing_date": case_info.hearing_date or "",
        "hearing_time": case_info.hearing_time or "",
        "rent_claimed": case_info.rent_claimed or 0,
        "late_fees_claimed": case_info.late_fees_claimed or 0,
        "other_fees_claimed": case_info.other_fees_claimed or 0,
        "monthly_rent": case_info.monthly_rent or 0,
        "security_deposit": case_info.security_deposit or 0,
        "lease_start_date": case_info.lease_start_date or "",
        "lease_end_date": case_info.lease_end_date or "",
        "lease_type": case_info.lease_type or "month-to-month",
        "landlord": case_info.landlord.model_dump() if case_info.landlord else {},
    }
    service.update_case_info(update_data)

    # Create calendar events for deadlines
    await _create_deadline_events(user.user_id, case_info, answer_deadline)

    return {
        "status": "saved",
        "message": "Case information saved successfully",
        "answer_deadline": answer_deadline,
        "next_step": 4,
    }


@router.get("/case")
async def get_case_info(
    user: StorageUser = Depends(yellow_access),
):
    """Get saved case information."""
    setup = get_user_setup(user.user_id)
    return {
        "case_info": setup["case_info"],
        "complete": setup["progress"]["case_info_complete"],
    }


@router.post("/storage")
async def configure_storage(
    config: StorageConfig,
    user: StorageUser = Depends(yellow_access),
):
    """
    Step 4: Configure document storage.

    Choose where to store your case documents:
    - local: Store on this server (default)
    - google_drive: Connect Google Drive
    - onedrive: Connect Microsoft OneDrive
    - dropbox: Connect Dropbox
    """
    setup = get_user_setup(user.user_id)
    setup["storage"] = config.model_dump()
    setup["progress"]["storage_complete"] = True

    if 4 not in setup["progress"]["steps_completed"]:
        setup["progress"]["steps_completed"].append(4)

    # If cloud provider, return OAuth URL
    oauth_url = None
    if config.provider != "local":
        oauth_url = f"/storage/auth/{config.provider}"

    return {
        "status": "configured",
        "provider": config.provider,
        "oauth_url": oauth_url,
        "next_step": 5,
    }


@router.get("/storage")
async def get_storage_config(
    user: StorageUser = Depends(yellow_access),
):
    """Get storage configuration."""
    setup = get_user_setup(user.user_id)
    return {
        "storage": setup["storage"],
        "complete": setup["progress"]["storage_complete"],
    }


@router.post("/documents/upload")
async def upload_document(
    file: UploadFile = File(...),
    document_type: str = Form(default="other"),
    description: str = Form(default=""),
    user: StorageUser = Depends(yellow_access),
):
    """
    Step 5: Upload a case document.

    Supported document types (canonical vault vocabulary —
    app/core/document_types.py):
    - court_summons: Court summons
    - eviction_notice: Eviction notice (14-day, 30-day, etc.)
    - notice_to_vacate: Notice to vacate/quit
    - lease: Rental agreement/lease
    - rent_receipt: Rent receipt
    - payment_record: Rent payment records
    - repair_request: Repair request to the landlord
    - inspection_report: Inspection or code-violation report
    - move_in_inspection: Move-in condition checklist
    - house_rules: Building/house rules
    - correspondence: Emails, letters, texts
    - other: Other evidence (incl. condition photos)

    Documents are automatically processed to extract:
    - Dates (for timeline)
    - Amounts (for forms)
    - Party names
    """
    import hashlib

    setup = get_user_setup(user.user_id)

    # Read file content
    content = await file.read()
    file_hash = hashlib.sha256(content).hexdigest()

    safe_filename = f"{file_hash[:8]}_{file.filename}"
    from app.services.vault_upload_service import get_vault_service

    vault_doc = await get_vault_service().upload(
        user_id=user.user_id,
        filename=safe_filename,
        content=content,
        mime_type=file.content_type or "application/octet-stream",
        document_type=document_type,
        description=description,
        source_module="setup",
        access_token=user.access_token,
        storage_provider=user.provider.value if user.provider else None,
    )

    # Zero-possession: the tenant's vault.db row written by upload() is the
    # ONLY manifest entry — there is no server-side documents table mirror.
    doc_id = vault_doc.vault_id

    # Update setup progress
    setup["progress"]["documents_uploaded"] = True
    if 5 not in setup["progress"]["steps_completed"]:
        setup["progress"]["steps_completed"].append(5)

    # Process document to extract data
    extracted = await _process_document(user.user_id, doc_id, document_type, content, file.filename)

    return {
        "status": "uploaded",
        "document_id": doc_id,
        "filename": file.filename,
        "document_type": document_type,
        "hash": file_hash,
        "extracted_data": extracted,
        "message": f"Document '{file.filename}' uploaded and processed",
    }


@router.get("/documents")
async def get_uploaded_documents(
    user: StorageUser = Depends(yellow_access),
):
    """Get list of uploaded documents from the tenant's own vault manifest."""
    from app.services.vault_upload_service import get_vault_service

    try:
        docs = await get_vault_service().get_user_documents(user.user_id)
    except Exception:
        docs = []

    return {
        "documents": [
            {
                "id": doc.vault_id,
                "filename": doc.filename or doc.safe_filename,
                "type": doc.document_type,
                "size": doc.file_size,
                "uploaded_at": doc.uploaded_at or None,
            }
            for doc in docs
        ],
        "count": len(docs),
    }


@router.post("/documents/process")
async def process_all_documents(
    user: StorageUser = Depends(yellow_access),
):
    """
    Step 6: Process all uploaded documents.

    Extracts data from all documents and updates:
    - Form Data Hub
    - Timeline
    - Calendar
    """
    setup = get_user_setup(user.user_id)

    from app.services.vault_upload_service import get_vault_service

    try:
        docs = await get_vault_service().get_user_documents(user.user_id)
    except Exception:
        docs = []

    processed = []
    for doc in docs:
        # Read file content from the tenant's vault and process
        try:
            content = await get_vault_service().get_document_content(
                user.user_id, doc.vault_id, access_token=user.access_token
            )
            if not content:
                raise ValueError("document content unavailable")
            filename = doc.filename or doc.safe_filename
            extracted = await _process_document(user.user_id, doc.vault_id, doc.document_type, content, filename)
            processed.append(
                {
                    "document_id": doc.vault_id,
                    "filename": filename,
                    "extracted": extracted,
                }
            )
        except Exception as e:
            processed.append(
                {
                    "document_id": doc.vault_id,
                    "filename": doc.filename or doc.safe_filename,
                    "error": str(e),
                }
            )

    setup["progress"]["documents_processed"] = True
    if 6 not in setup["progress"]["steps_completed"]:
        setup["progress"]["steps_completed"].append(6)

    return {
        "status": "processed",
        "documents_processed": len(processed),
        "results": processed,
        "next_step": 7,
    }


@router.post("/complete")
async def complete_setup(
    user: StorageUser = Depends(yellow_access),
):
    """
    Step 7: Complete setup wizard.

    Marks setup as complete and redirects to command center.
    """
    setup = get_user_setup(user.user_id)

    # Verify all required steps
    required = ["profile_complete", "case_info_complete"]
    missing = [step for step in required if not setup["progress"].get(step)]

    if missing:
        raise HTTPException(status_code=400, detail=f"Cannot complete setup. Missing: {missing}")

    setup["progress"]["review_complete"] = True
    if 7 not in setup["progress"]["steps_completed"]:
        setup["progress"]["steps_completed"].append(7)

    # Get summary
    from app.services.form_data import get_form_data_service

    service = get_form_data_service(user.user_id)
    await service.load()
    summary = service.get_case_summary()

    # Create setup complete marker file
    marker_path = Path(__file__).resolve().parents[2] / "data" / ".setup_complete"
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    with marker_path.open("w") as f:
        f.write(f"Setup completed by user {user.user_id} at {utc_now().isoformat()}")

    return {
        "status": "complete",
        "message": "Setup complete! Your case is ready.",
        "redirect": "/command-center",
        "case_summary": summary,
    }


@router.get("/summary")
async def get_setup_summary(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get complete summary of all setup data.

    Used by Step 7 (Review) to show everything before completion.
    """
    setup = get_user_setup(user.user_id)

    # Get documents from the tenant's own vault manifest.
    from app.services.vault_upload_service import get_vault_service

    try:
        docs = await get_vault_service().get_user_documents(user.user_id)
    except Exception:
        docs = []

    # Get form data
    from app.services.form_data import get_form_data_service

    service = get_form_data_service(user.user_id)
    await service.load()

    return {
        "profile": setup["profile"],
        "case_info": setup["case_info"],
        "storage": setup["storage"],
        "documents": [
            {
                "id": doc.vault_id,
                "filename": doc.filename or doc.safe_filename,
                "type": doc.document_type,
            }
            for doc in docs
        ],
        "form_data_summary": service.get_case_summary(),
        "progress": setup["progress"],
    }


# =============================================================================
# Helper Functions
# =============================================================================


async def _process_document(
    user_id: str,
    doc_id: int,
    doc_type: str,
    content: bytes,
    filename: str,
) -> dict:
    """
    Process a document to extract data.

    Returns extracted dates, amounts, and other relevant information.
    """
    import re

    extracted = {
        "dates": [],
        "amounts": [],
        "parties": [],
        "case_numbers": [],
    }

    # Try to extract text (for PDFs, we'd need OCR)
    try:
        text = content.decode("utf-8", errors="ignore")
    except UnicodeDecodeError:
        text = ""

    # Extract dates (various formats)
    date_patterns = [
        r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b",  # MM/DD/YYYY or MM-DD-YYYY
        r"\b(\w+)\s+(\d{1,2}),?\s+(\d{4})\b",  # Month DD, YYYY
        r"\b(\d{4})[/-](\d{1,2})[/-](\d{1,2})\b",  # YYYY-MM-DD
    ]

    for pattern in date_patterns:
        matches = re.findall(pattern, text, re.IGNORECASE)
        for match in matches:
            extracted["dates"].append("".join(match))

    # Extract amounts (money)
    amount_pattern = r"\$[\d,]+\.?\d*"
    amounts = re.findall(amount_pattern, text)
    extracted["amounts"] = amounts[:10]  # Limit to 10

    # Extract case numbers
    case_pattern = r"\b\d{2}[A-Z]{2}-[A-Z]{2}-\d{2}-\d+\b"
    cases = re.findall(case_pattern, text)
    extracted["case_numbers"] = cases

    # Create timeline event based on document type
    from app.core.user_context import build_context_for_user_id
    from app.services.timeline_store import create_event

    event_title = {
        "court_summons": "Summons Received",
        "eviction_notice": "Notice Received",
        "notice_to_vacate": "Notice to Vacate",
        "lease": "Lease Document",
        "rent_receipt": "Rent Receipt",
        "payment_record": "Payment Record",
        "repair_request": "Repair Request",
        "inspection_report": "Inspection Report",
        "move_in_inspection": "Move-in Inspection",
        "correspondence": "Communication",
    }.get(doc_type, f"Document: {filename}")

    user = await build_context_for_user_id(user_id)
    await create_event(
        user,
        event_type="document",
        title=event_title,
        description=f"Uploaded: {filename}",
        document_id=doc_id,
        is_evidence=doc_type in ["court_summons", "eviction_notice", "notice_to_vacate", "lease", "payment_record", "rent_receipt", "inspection_report", "move_in_inspection"],
    )

    # Update Form Data Hub with extracted data
    from app.services.form_data import get_form_data_service

    service = get_form_data_service(user_id)
    await service.load()

    # Add extracted dates
    for date in extracted["dates"][:5]:
        service.form_data.extracted_dates.append(
            {
                "date": date,
                "source": filename,
                "type": doc_type,
            }
        )

    # Add extracted amounts
    for amount in extracted["amounts"][:5]:
        service.form_data.extracted_amounts.append(
            {
                "amount": amount,
                "source": filename,
                "type": doc_type,
            }
        )

    return extracted


async def _create_deadline_events(
    user_id: str,
    case_info: CaseInfo,
    answer_deadline: str | None,
):
    """Create calendar events for case deadlines (tenant's vault overlays)."""
    from app.modules.calendar.service import create_event_for_user_id, list_events_for_user_id
    from app.services.calendar_sync import _parse_datetime as _parse_cal_dt

    events_to_create = []

    # Answer deadline
    if answer_deadline:
        events_to_create.append(
            {
                "title": "⚠️ ANSWER DEADLINE",
                "description": f"File your Answer to Eviction Complaint by end of day. Case: {case_info.case_number}",
                "event_date": answer_deadline,
                "event_type": "deadline",
                "is_critical": True,
            }
        )

    # Hearing date
    if case_info.hearing_date:
        time_str = case_info.hearing_time or "TBD"
        events_to_create.append(
            {
                "title": "🏛️ COURT HEARING",
                "description": f"Eviction hearing at {case_info.court_name}. Time: {time_str}. Case: {case_info.case_number}",
                "event_date": case_info.hearing_date,
                "event_type": "hearing",
                "is_critical": True,
            }
        )

    # Create events in the tenant's vault, skipping titles already present
    existing_overlays, _total = await list_events_for_user_id(user_id)
    existing_titles = {o.payload.get("title") for o in existing_overlays}

    for event_data in events_to_create:
        if event_data["title"] in existing_titles:
            continue
        start_dt = _parse_cal_dt(event_data["event_date"])
        if start_dt is None:
            continue
        await create_event_for_user_id(
            user_id,
            title=event_data["title"],
            description=event_data["description"],
            start_datetime=start_dt,
            all_day=True,
            event_type=event_data["event_type"],
            is_critical=event_data["is_critical"],
            reminder_days=1,
            source="manual",
        )
