"""
Form Data Router
API endpoints for the central form data hub.
Connects document processing, defense modules, and form generation.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.security import StorageUser, yellow_access
from app.services.form_data import get_form_data_service

logger = logging.getLogger(__name__)


router = APIRouter()


# =============================================================================
# Request/Response Models
# =============================================================================


class PartyInfoUpdate(BaseModel):
    name: str | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None
    phone: str | None = None
    email: str | None = None


class CaseInfoUpdate(BaseModel):
    case_number: str | None = None
    property_address: str | None = None
    property_city: str | None = None
    property_state: str | None = None
    property_zip: str | None = None
    unit_number: str | None = None
    lease_start_date: str | None = None
    lease_end_date: str | None = None
    monthly_rent: float | None = None
    security_deposit: float | None = None
    notice_date: str | None = None
    notice_type: str | None = None
    summons_date: str | None = None
    hearing_date: str | None = None
    hearing_time: str | None = None
    rent_claimed: float | None = None
    late_fees_claimed: float | None = None
    total_claimed: float | None = None
    tenant: PartyInfoUpdate | None = None
    landlord: PartyInfoUpdate | None = None
    notes: str | None = None


class DefenseAction(BaseModel):
    defense_code: str


class CounterclaimAction(BaseModel):
    claim_code: str


# =============================================================================
# Endpoints
# =============================================================================


@router.get("/")
async def get_form_data(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get all form data for the current user.

    This is the central data hub - returns:
    - Case information (parties, property, dates)
    - All documents and their extracted data (including unified upload)
    - Timeline events
    - Pre-filled form data for all court forms
    """
    service = get_form_data_service(user.user_id)
    await service.load()

    result = service.to_dict()

    # Enhance with processed documents from unified upload
    try:
        from app.services.document_distributor import get_document_distributor

        distributor = get_document_distributor()
        documents = await distributor.get_user_documents(user.user_id)
        processed_docs = await distributor.get_form_data_documents(user.user_id, documents=documents)
        extracted_info = await distributor.get_extracted_case_info(user.user_id, documents=documents)

        # Merge processed documents
        result["processed_documents"] = processed_docs
        result["extracted_case_info"] = extracted_info

        # Enhance with unified upload data
        if extracted_info.get("case_numbers") and not result.get("case", {}).get("case_number"):
            result["case"]["case_number"] = extracted_info["case_numbers"][0]

    except Exception:
        pass  # Distributor not available

    return result


@router.get("/extracted")
async def get_extracted_data(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get all extracted data from processed documents.

    Aggregates extracted information from unified upload pipeline:
    - Dates (deadlines, hearing dates, notice dates)
    - Parties (landlord, tenant, attorneys)
    - Amounts (rent claimed, fees, deposits)
    - Case numbers
    - Action items
    - Timeline events
    """
    try:
        from app.services.document_distributor import get_document_distributor

        distributor = get_document_distributor()
        documents = await distributor.get_user_documents(user.user_id)

        return {
            "success": True,
            "extracted_info": await distributor.get_extracted_case_info(user.user_id, documents=documents),
            "documents": await distributor.get_form_data_documents(user.user_id, documents=documents),
        }
    except ImportError:
        return {
            "success": False,
            "message": "Document distributor not available",
            "extracted_info": {},
            "documents": [],
        }


@router.get("/summary")
async def get_case_summary(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get a summary of the current case status.

    Quick overview including:
    - Case number and stage
    - Days until hearing
    - Defense and counterclaim counts
    - Document counts (including processed)
    - Urgent action items
    """
    service = get_form_data_service(user.user_id)
    await service.load()

    summary = service.get_case_summary()

    # Enhance with processed documents info
    try:
        from app.services.document_distributor import get_document_distributor

        distributor = get_document_distributor()

        documents = await distributor.get_user_documents(user.user_id)
        extracted_info = await distributor.get_extracted_case_info(user.user_id, documents=documents)
        urgent_docs = await distributor.get_urgent_documents(user.user_id, documents=documents)

        summary["processed_documents_count"] = extracted_info.get("documents_count", 0)
        summary["urgent_documents_count"] = len(urgent_docs)
        summary["pending_action_items"] = len(extracted_info.get("action_items", []))
        summary["timeline_events_count"] = len(extracted_info.get("timeline_events", []))

    except Exception as e:
        logger.warning(f"Document query failed: {e}")

    return summary


@router.put("/case")
async def update_case_info(
    updates: CaseInfoUpdate,
    user: StorageUser = Depends(yellow_access),
):
    """
    Update case information.

    All fields are optional - only provided fields will be updated.
    This data flows to all form generation endpoints.
    """
    service = get_form_data_service(user.user_id)
    await service.load()

    update_dict = updates.model_dump(exclude_unset=True)

    # Convert nested models
    if updates.tenant:
        update_dict["tenant"] = updates.tenant.model_dump(exclude_unset=True)
    if updates.landlord:
        update_dict["landlord"] = updates.landlord.model_dump(exclude_unset=True)

    service.update_case_info(update_dict)
    return {"status": "updated", "case": service.get_case_summary()}


@router.get("/forms/answer")
async def get_answer_form_data(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get pre-filled data for the Answer to Eviction Complaint form.

    Returns all fields needed for HOU301 form, populated from:
    - Case information entered by user
    - Data extracted from uploaded documents (unified upload)
    - Timeline events
    """
    service = get_form_data_service(user.user_id)
    await service.load()

    form_data = service.get_answer_form_data()

    # Enhance with processed document data
    try:
        from app.services.document_distributor import get_document_distributor

        distributor = get_document_distributor()
        extracted_info = await distributor.get_extracted_case_info(user.user_id)

        # Auto-fill case number if available
        if not form_data.get("case_number") and extracted_info.get("case_numbers"):
            form_data["case_number"] = extracted_info["case_numbers"][0]

        # Add extracted parties
        form_data["extracted_parties"] = extracted_info.get("parties", [])
        form_data["extracted_dates"] = extracted_info.get("dates", [])
        form_data["extracted_amounts"] = extracted_info.get("amounts", [])
        form_data["action_items"] = extracted_info.get("action_items", [])

    except Exception as e:
        logger.warning(f"Form data lookup failed: {e}")

    return {
        "form_id": "HOU301",
        "form_name": "Answer to Eviction Complaint",
        "data": form_data,
        "instructions": [
            "Review all pre-filled information for accuracy",
            "Select your defenses from the list",
            "Add any counterclaims if applicable",
            "Sign and date the form",
            "File with the court before your deadline",
        ],
    }


@router.get("/forms/motion/{motion_type}")
async def get_motion_form_data(
    motion_type: str,
    user: StorageUser = Depends(yellow_access),
):
    """
    Get pre-filled data for motion forms.

    Supported motion types:
    - dismiss: Motion to Dismiss
    - continuance: Motion for Continuance
    - stay: Motion to Stay Eviction
    - fee_waiver: Fee Waiver Application
    """
    valid_types = ["dismiss", "continuance", "stay", "fee_waiver"]
    if motion_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"Invalid motion type. Must be one of: {valid_types}")

    service = get_form_data_service(user.user_id)
    await service.load()
    return {
        "motion_type": motion_type,
        "data": service.get_motion_form_data(motion_type),
    }


@router.get("/forms/counterclaim")
async def get_counterclaim_form_data(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get pre-filled data for counterclaim form.

    Returns data for filing counterclaims against the landlord.
    """
    service = get_form_data_service(user.user_id)
    await service.load()
    return {
        "form_name": "Counterclaim",
        "data": service.get_counterclaim_form_data(),
    }


@router.post("/defenses/add")
async def add_defense(
    action: DefenseAction,
    user: StorageUser = Depends(yellow_access),
):
    """
    Add a defense to the case.

    Defense codes come from /dakota/procedures/defenses endpoint.
    Selected defenses will be included in generated forms.
    """
    service = get_form_data_service(user.user_id)
    await service.load()
    defenses = service.add_defense(action.defense_code)
    return {"defenses": defenses, "count": len(defenses)}


@router.post("/defenses/remove")
async def remove_defense(
    action: DefenseAction,
    user: StorageUser = Depends(yellow_access),
):
    """Remove a defense from the case."""
    service = get_form_data_service(user.user_id)
    await service.load()
    defenses = service.remove_defense(action.defense_code)
    return {"defenses": defenses, "count": len(defenses)}


@router.get("/defenses")
async def get_selected_defenses(
    user: StorageUser = Depends(yellow_access),
):
    """Get all selected defenses for this case."""
    service = get_form_data_service(user.user_id)
    await service.load()
    return {
        "defenses": service.form_data.case.selected_defenses,
        "count": len(service.form_data.case.selected_defenses),
    }


@router.post("/counterclaims/add")
async def add_counterclaim(
    action: CounterclaimAction,
    user: StorageUser = Depends(yellow_access),
):
    """
    Add a counterclaim to the case.

    Counterclaim codes come from /dakota/procedures/counterclaims endpoint.
    """
    service = get_form_data_service(user.user_id)
    await service.load()
    claims = service.add_counterclaim(action.claim_code)
    return {"counterclaims": claims, "count": len(claims)}


@router.get("/counterclaims")
async def get_counterclaims(
    user: StorageUser = Depends(yellow_access),
):
    """Get all counterclaims for this case."""
    service = get_form_data_service(user.user_id)
    await service.load()
    return {
        "counterclaims": service.form_data.case.counterclaims,
        "count": len(service.form_data.case.counterclaims),
    }


@router.get("/documents")
async def get_case_documents(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get all documents associated with this case.

    Returns documents from the vault with extracted data.
    """
    service = get_form_data_service(user.user_id)
    await service.load()
    return {
        "documents": service.form_data.documents,
        "count": len(service.form_data.documents),
        "extracted_dates": service.form_data.extracted_dates,
        "extracted_amounts": service.form_data.extracted_amounts,
    }


@router.get("/timeline")
async def get_case_timeline(
    user: StorageUser = Depends(yellow_access),
):
    """
    Get timeline events for this case.

    Events are derived from uploaded documents and manual entries.
    """
    service = get_form_data_service(user.user_id)
    await service.load()
    return {
        "events": service.form_data.timeline_events,
        "count": len(service.form_data.timeline_events),
    }


@router.post("/refresh")
async def refresh_form_data(
    user: StorageUser = Depends(yellow_access),
):
    """
    Refresh form data by re-processing all documents.

    Call this after uploading new documents to update extracted data.
    """
    # Clear cached service to force reload
    from app.services.form_data import _form_data_services

    if user.user_id in _form_data_services:
        del _form_data_services[user.user_id]

    service = get_form_data_service(user.user_id)
    await service.load()
    return {
        "status": "refreshed",
        "summary": service.get_case_summary(),
    }
