"""
Document Hub - Central Access Point for All Semptify Modules

This module provides a unified interface for ALL Semptify modules to access
processed document data. It integrates with the DocumentDistributor and provides
helper functions for common use cases.

USAGE:
    from app.core.document_hub import get_document_hub, DocumentHub

    hub = get_document_hub()

    # Get all data for a user
    case_data = await hub.get_case_data(user_id)

    # Get specific data types
    dates = await hub.get_key_dates(user_id)
    parties = await hub.get_parties(user_id)
    amounts = await hub.get_amounts(user_id)

    # Auto-fill forms
    form_data = await hub.get_form_autofill(user_id, "HOU301")

    # Get timeline events for display
    timeline = await hub.get_timeline_events(user_id)

    # Get urgent action items
    actions = await hub.get_action_items(user_id, urgent_only=True)
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.log_redaction import safe_exception_log_details
from app.core.module_contracts import FunctionGroupContract, register_function_group
from app.core.utc import utc_now

logger = logging.getLogger(__name__)


@dataclass
class CaseData:
    """Aggregated case data from all documents"""

    user_id: str

    # Case identification
    case_numbers: list[str] = field(default_factory=list)
    primary_case_number: str | None = None

    # Parties
    tenant_name: str | None = None
    tenant_address: str | None = None
    landlord_name: str | None = None
    landlord_address: str | None = None
    all_parties: list[dict[str, Any]] = field(default_factory=list)

    # Key dates
    hearing_date: str | None = None
    hearing_time: str | None = None
    notice_date: str | None = None
    answer_deadline: str | None = None
    lease_start: str | None = None
    lease_end: str | None = None
    all_dates: list[dict[str, Any]] = field(default_factory=list)

    # Amounts
    rent_amount: float | None = None
    rent_claimed: float | None = None
    deposit_amount: float | None = None
    late_fees: float | None = None
    damages_claimed: float | None = None
    total_claimed: float | None = None
    all_amounts: list[dict[str, Any]] = field(default_factory=list)

    # Property
    property_address: str | None = None
    unit_number: str | None = None

    # Legal references
    law_references: list[dict[str, Any]] = field(default_factory=list)
    matched_statutes: list[str] = field(default_factory=list)

    # Timeline & Actions
    timeline_events: list[dict[str, Any]] = field(default_factory=list)
    action_items: list[dict[str, Any]] = field(default_factory=list)
    urgent_actions: list[dict[str, Any]] = field(default_factory=list)

    # Documents summary
    document_count: int = 0
    documents_by_type: dict[str, int] = field(default_factory=dict)
    urgency_level: str | None = None

    # Metadata
    last_updated: datetime | None = None
    confidence_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "case_numbers": self.case_numbers,
            "primary_case_number": self.primary_case_number,
            "tenant": {
                "name": self.tenant_name,
                "address": self.tenant_address,
            },
            "landlord": {
                "name": self.landlord_name,
                "address": self.landlord_address,
            },
            "all_parties": self.all_parties,
            "key_dates": {
                "hearing_date": self.hearing_date,
                "hearing_time": self.hearing_time,
                "notice_date": self.notice_date,
                "answer_deadline": self.answer_deadline,
                "lease_start": self.lease_start,
                "lease_end": self.lease_end,
            },
            "all_dates": self.all_dates,
            "amounts": {
                "rent": self.rent_amount,
                "rent_claimed": self.rent_claimed,
                "deposit": self.deposit_amount,
                "late_fees": self.late_fees,
                "damages_claimed": self.damages_claimed,
                "total_claimed": self.total_claimed,
            },
            "all_amounts": self.all_amounts,
            "property": {
                "address": self.property_address,
                "unit": self.unit_number,
            },
            "law_references": self.law_references,
            "matched_statutes": self.matched_statutes,
            "timeline_events": self.timeline_events,
            "action_items": self.action_items,
            "urgent_actions": self.urgent_actions,
            "document_count": self.document_count,
            "documents_by_type": self.documents_by_type,
            "urgency_level": self.urgency_level,
            "last_updated": self.last_updated.isoformat() if self.last_updated else None,
            "confidence_score": self.confidence_score,
        }


class DocumentHub:
    """
    Central hub for accessing document data across all Semptify modules.

    This provides a consistent interface that any module can use to get
    processed document data without needing to know about the underlying
    document pipeline, registry, or distributor services.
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

        self._initialized = True
        logger.info("DocumentHub initialized")

    def _get_distributor(self):
        """Lazy load the document distributor"""
        try:
            from app.services.document_distributor import get_document_distributor

            return get_document_distributor()
        except ImportError:
            logger.warning("DocumentDistributor not available")
            return None

    async def get_case_data(self, user_id: str, force_refresh: bool = False) -> CaseData:
        """
        Get aggregated case data for a user from all their documents.

        This is the main entry point for modules that need document data.
        Returns a CaseData object with all extracted information. Every call
        rehydrates transiently; derived tenant content is never cached here.
        ``force_refresh`` is accepted for compatibility and is always true in
        effect because there is no cache.
        """
        _ = force_refresh

        # Build case data from distributor
        case_data = CaseData(user_id=user_id)

        distributor = self._get_distributor()
        if distributor:
            try:
                docs = await distributor.get_user_documents(user_id)
                extracted = await distributor.get_extracted_case_info(user_id, documents=docs)

                # Aggregate data
                case_data.document_count = len(docs)
                case_data.all_dates = extracted.get("dates", [])
                case_data.all_parties = extracted.get("parties", [])
                case_data.all_amounts = extracted.get("amounts", [])
                case_data.case_numbers = extracted.get("case_numbers", [])
                case_data.action_items = extracted.get("action_items", [])
                case_data.timeline_events = extracted.get("timeline_events", [])

                # Extract primary case number
                if case_data.case_numbers:
                    case_data.primary_case_number = case_data.case_numbers[0]

                # Extract structured data from parties
                for party in case_data.all_parties:
                    party_type = str(party.get("type") or "").lower()
                    if "tenant" in party_type or "defendant" in party_type:
                        if not case_data.tenant_name:
                            case_data.tenant_name = party.get("name")
                            case_data.tenant_address = party.get("address")
                    elif "landlord" in party_type or "plaintiff" in party_type:
                        if not case_data.landlord_name:
                            case_data.landlord_name = party.get("name")
                            case_data.landlord_address = party.get("address")

                # Extract key dates
                for date_info in case_data.all_dates:
                    date_type = str(date_info.get("type") or "").lower()
                    date_value = date_info.get("date") or date_info.get("value")

                    if "hearing" in date_type:
                        case_data.hearing_date = date_value
                        case_data.hearing_time = date_info.get("time")
                    elif "notice" in date_type:
                        case_data.notice_date = date_value
                    elif "answer" in date_type or "deadline" in date_type:
                        case_data.answer_deadline = date_value
                    elif "lease" in date_type:
                        if "start" in date_type or "begin" in date_type:
                            case_data.lease_start = date_value
                        elif "end" in date_type:
                            case_data.lease_end = date_value

                # Extract amounts
                for amount_info in case_data.all_amounts:
                    amount_type = str(amount_info.get("type") or "").lower()
                    value = amount_info.get("amount") or amount_info.get("value")

                    if value:
                        try:
                            value = float(str(value).replace("$", "").replace(",", ""))
                        except (ValueError, TypeError):
                            continue

                        if "rent" in amount_type and "claim" in amount_type:
                            case_data.rent_claimed = value
                        elif "rent" in amount_type:
                            case_data.rent_amount = value
                        elif "deposit" in amount_type:
                            case_data.deposit_amount = value
                        elif "late" in amount_type or "fee" in amount_type:
                            case_data.late_fees = value
                        elif "damage" in amount_type:
                            case_data.damages_claimed = value
                        elif "total" in amount_type:
                            case_data.total_claimed = value

                # Get law references from documents
                for doc in docs:
                    law_refs = doc.law_references if hasattr(doc, "law_references") else []
                    if law_refs:
                        case_data.law_references.extend(law_refs)

                    statutes = doc.matched_statutes if hasattr(doc, "matched_statutes") else []
                    case_data.matched_statutes.extend(statutes)

                    # Track document types
                    doc_type = doc.doc_type if hasattr(doc, "doc_type") and doc.doc_type else "unknown"
                    case_data.documents_by_type[doc_type] = case_data.documents_by_type.get(doc_type, 0) + 1

                # Get urgent documents
                urgent_docs = await distributor.get_urgent_documents(user_id, documents=docs)
                if urgent_docs:
                    case_data.urgency_level = (
                        urgent_docs[0].urgency_level if hasattr(urgent_docs[0], "urgency_level") else "high"
                    )

                # Filter urgent action items
                case_data.urgent_actions = [
                    a for a in case_data.action_items if a.get("priority", 0) <= 2 or a.get("urgent")
                ]

                # Deduplicate
                case_data.matched_statutes = list(dict.fromkeys(case_data.matched_statutes))

            except Exception as e:
                logger.warning("Error building case data from distributor: %s", safe_exception_log_details(e))

        case_data.last_updated = utc_now()

        return case_data

    # =========================================================================
    # Convenience methods for specific data types
    # =========================================================================

    async def get_key_dates(self, user_id: str, *, case_data: CaseData | None = None) -> list[dict[str, Any]]:
        """Get all extracted dates for a user"""
        case_data = case_data or await self.get_case_data(user_id)
        return case_data.all_dates

    async def get_parties(self, user_id: str, *, case_data: CaseData | None = None) -> dict[str, Any]:
        """Get party information (tenant, landlord)"""
        case_data = case_data or await self.get_case_data(user_id)
        return {
            "tenant": {
                "name": case_data.tenant_name,
                "address": case_data.tenant_address,
            },
            "landlord": {
                "name": case_data.landlord_name,
                "address": case_data.landlord_address,
            },
            "all_parties": case_data.all_parties,
        }

    async def get_amounts(self, user_id: str, *, case_data: CaseData | None = None) -> dict[str, Any]:
        """Get all extracted monetary amounts"""
        case_data = case_data or await self.get_case_data(user_id)
        return {
            "rent": case_data.rent_amount,
            "rent_claimed": case_data.rent_claimed,
            "deposit": case_data.deposit_amount,
            "late_fees": case_data.late_fees,
            "damages_claimed": case_data.damages_claimed,
            "total_claimed": case_data.total_claimed,
            "all_amounts": case_data.all_amounts,
        }

    async def get_case_numbers(self, user_id: str, *, case_data: CaseData | None = None) -> list[str]:
        """Get all case numbers found in documents"""
        case_data = case_data or await self.get_case_data(user_id)
        return case_data.case_numbers

    async def get_primary_case_number(self, user_id: str, *, case_data: CaseData | None = None) -> str | None:
        """Get the primary (first found) case number"""
        case_data = case_data or await self.get_case_data(user_id)
        return case_data.primary_case_number

    async def get_timeline_events(self, user_id: str, *, case_data: CaseData | None = None) -> list[dict[str, Any]]:
        """Get all timeline events extracted from documents"""
        case_data = case_data or await self.get_case_data(user_id)
        return sorted(case_data.timeline_events, key=lambda x: x.get("date", ""))

    async def get_action_items(self, user_id: str, urgent_only: bool = False, *, case_data: CaseData | None = None) -> list[dict[str, Any]]:
        """Get action items from documents"""
        case_data = case_data or await self.get_case_data(user_id)
        if urgent_only:
            return case_data.urgent_actions
        return case_data.action_items

    async def get_law_references(self, user_id: str, *, case_data: CaseData | None = None) -> list[dict[str, Any]]:
        """Get all law references matched to documents"""
        case_data = case_data or await self.get_case_data(user_id)
        return case_data.law_references

    async def get_matched_statutes(self, user_id: str, *, case_data: CaseData | None = None) -> list[str]:
        """Get list of matched statute codes"""
        case_data = case_data or await self.get_case_data(user_id)
        return case_data.matched_statutes

    async def get_urgency_level(self, user_id: str, *, case_data: CaseData | None = None) -> str | None:
        """Get overall urgency level based on documents"""
        case_data = case_data or await self.get_case_data(user_id)
        return case_data.urgency_level

    async def get_hearing_info(self, user_id: str, *, case_data: CaseData | None = None) -> dict[str, Any]:
        """Get hearing date/time information"""
        case_data = case_data or await self.get_case_data(user_id)
        return {
            "date": case_data.hearing_date,
            "time": case_data.hearing_time,
            "has_hearing": bool(case_data.hearing_date),
        }

    async def get_deadline_info(self, user_id: str, *, case_data: CaseData | None = None) -> dict[str, Any]:
        """Get answer deadline information"""
        case_data = case_data or await self.get_case_data(user_id)

        days_until = None
        is_past = False

        if case_data.answer_deadline:
            try:
                deadline = datetime.fromisoformat(case_data.answer_deadline.replace("Z", "+00:00"))
                now = utc_now()
                delta = deadline - now
                days_until = delta.days
                is_past = days_until < 0
            except (ValueError, TypeError):
                pass

        return {
            "answer_deadline": case_data.answer_deadline,
            "days_until": days_until,
            "is_past": is_past,
            "is_urgent": days_until is not None and 0 <= days_until <= 3,
        }

    # =========================================================================
    # Form auto-fill helpers
    # =========================================================================

    async def get_form_autofill(self, user_id: str, form_id: str, *, case_data: CaseData | None = None) -> dict[str, Any]:
        """
        Get pre-filled form data based on extracted document data.

        Supported form_ids:
        - HOU301: Answer to Eviction Complaint
        - HOU302: Motion to Dismiss
        - HOU303: Motion for Continuance
        - HOU304: Counterclaim
        - GENERAL: Generic form fields
        """
        case_data = case_data or await self.get_case_data(user_id)

        # Base fields for all forms
        base_fields = {
            "case_number": case_data.primary_case_number,
            "plaintiff_name": case_data.landlord_name,
            "plaintiff_address": case_data.landlord_address,
            "defendant_name": case_data.tenant_name,
            "defendant_address": case_data.tenant_address,
            "property_address": case_data.property_address,
            "hearing_date": case_data.hearing_date,
            "hearing_time": case_data.hearing_time,
        }

        if form_id == "HOU301":
            # Answer to Eviction Complaint
            return {
                **base_fields,
                "rent_amount": case_data.rent_amount,
                "rent_claimed": case_data.rent_claimed,
                "deposit_amount": case_data.deposit_amount,
                "notice_date": case_data.notice_date,
                "lease_start_date": case_data.lease_start,
                "lease_end_date": case_data.lease_end,
                "late_fees_claimed": case_data.late_fees,
                "total_claimed": case_data.total_claimed,
                "suggested_defenses": self._suggest_defenses(case_data),
            }

        elif form_id == "HOU302":
            # Motion to Dismiss
            return {
                **base_fields,
                "grounds": self._suggest_dismissal_grounds(case_data),
                "supporting_statutes": case_data.matched_statutes[:5],
            }

        elif form_id == "HOU303":
            # Motion for Continuance
            return {
                **base_fields,
                "current_hearing_date": case_data.hearing_date,
                "reason": "",  # User must provide
            }

        elif form_id == "HOU304":
            # Counterclaim
            return {
                **base_fields,
                "damages_claimed": case_data.damages_claimed,
                "suggested_claims": self._suggest_counterclaims(case_data),
            }

        return base_fields

    def _suggest_defenses(self, case_data: CaseData) -> list[str]:
        """Suggest defenses based on document data"""
        defenses = []

        # Check for improper notice
        if case_data.notice_date and case_data.hearing_date:
            defenses.append("IMPROPER_NOTICE")

        # Check for habitability issues (if repair documents found)
        if "repair_request" in case_data.documents_by_type or "inspection_report" in case_data.documents_by_type:
            defenses.append("HABITABILITY")
            defenses.append("RENT_ESCROW")

        # Check for retaliation (if complaints found)
        if case_data.documents_by_type.get("letter") or case_data.documents_by_type.get("email_communication"):
            defenses.append("RETALIATION")

        # Check for payment issues
        if case_data.documents_by_type.get("receipt") or case_data.documents_by_type.get("payment_record"):
            defenses.append("PAYMENT_MADE")

        return defenses

    def _suggest_dismissal_grounds(self, case_data: CaseData) -> list[str]:
        """Suggest grounds for dismissal"""
        grounds = []

        if not case_data.case_numbers:
            grounds.append("IMPROPER_SERVICE")

        if case_data.documents_by_type.get("receipt"):
            grounds.append("PAYMENT_RENDERED_MOOT")

        return grounds

    def _suggest_counterclaims(self, case_data: CaseData) -> list[str]:
        """Suggest counterclaims based on document data"""
        claims = []

        if case_data.deposit_amount:
            claims.append("SECURITY_DEPOSIT_VIOLATION")

        if "repair_request" in case_data.documents_by_type:
            claims.append("BREACH_OF_WARRANTY_HABITABILITY")

        if "photo_evidence" in case_data.documents_by_type:
            claims.append("PROPERTY_DAMAGE")

        return claims

    # =========================================================================
    # Calendar/Deadline helpers
    # =========================================================================

    async def get_calendar_events(self, user_id: str, *, case_data: CaseData | None = None) -> list[dict[str, Any]]:
        """
        Get calendar events derived from documents.

        Returns events in a format suitable for calendar display.
        """
        case_data = case_data or await self.get_case_data(user_id)
        events = []

        # Add hearing as event
        if case_data.hearing_date:
            events.append(
                {
                    "id": f"hearing_{user_id}",
                    "title": "Court Hearing",
                    "date": case_data.hearing_date,
                    "time": case_data.hearing_time,
                    "type": "hearing",
                    "critical": True,
                    "source": "document_extraction",
                }
            )

        # Add answer deadline
        if case_data.answer_deadline:
            events.append(
                {
                    "id": f"deadline_{user_id}",
                    "title": "Answer Deadline",
                    "date": case_data.answer_deadline,
                    "type": "deadline",
                    "critical": True,
                    "source": "document_extraction",
                }
            )

        # Add action items with deadlines
        for i, action in enumerate(case_data.action_items):
            if action.get("deadline"):
                events.append(
                    {
                        "id": f"action_{user_id}_{i}",
                        "title": action.get("title", "Action Required"),
                        "date": action["deadline"],
                        "type": "action_item",
                        "critical": action.get("priority", 5) <= 2,
                        "source": "document_extraction",
                        "description": action.get("description"),
                    }
                )

        # Add timeline events that have future dates
        for i, event in enumerate(case_data.timeline_events):
            event_date = event.get("date")
            if event_date:
                try:
                    dt = datetime.fromisoformat(event_date.replace("Z", "+00:00"))
                    if dt > utc_now():
                        events.append(
                            {
                                "id": f"timeline_{user_id}_{i}",
                                "title": event.get("title", "Event"),
                                "date": event_date,
                                "type": "timeline",
                                "critical": event.get("is_critical", False),
                                "source": "document_extraction",
                            }
                        )
                except (ValueError, TypeError):
                    pass

        # Sort by date
        events.sort(key=lambda x: x.get("date", "9999"))

        return events

    # =========================================================================
    # AI/Copilot context helpers
    # =========================================================================

    async def get_ai_context(self, user_id: str, *, case_data: CaseData | None = None) -> str:
        """
        Get a text summary of case data for AI context injection.

        This provides the AI copilot with relevant case information.
        """
        case_data = case_data or await self.get_case_data(user_id)

        context_parts = []

        # Case identification
        if case_data.primary_case_number:
            context_parts.append(f"Case Number: {case_data.primary_case_number}")

        # Parties
        if case_data.tenant_name:
            context_parts.append(f"Tenant: {case_data.tenant_name}")
        if case_data.landlord_name:
            context_parts.append(f"Landlord: {case_data.landlord_name}")

        # Key dates
        if case_data.hearing_date:
            context_parts.append(f"Hearing Date: {case_data.hearing_date}")
        if case_data.answer_deadline:
            deadline_info = await self.get_deadline_info(user_id, case_data=case_data)
            if deadline_info.get("days_until") is not None:
                context_parts.append(
                    f"Answer Deadline: {case_data.answer_deadline} ({deadline_info['days_until']} days)"
                )

        # Amounts
        if case_data.rent_claimed:
            context_parts.append(f"Rent Claimed: ${case_data.rent_claimed:,.2f}")
        if case_data.total_claimed:
            context_parts.append(f"Total Claimed: ${case_data.total_claimed:,.2f}")

        # Documents
        context_parts.append(f"Documents Analyzed: {case_data.document_count}")

        # Urgency
        if case_data.urgency_level:
            context_parts.append(f"Urgency Level: {case_data.urgency_level.upper()}")

        # Urgent actions
        if case_data.urgent_actions:
            context_parts.append(f"Urgent Actions: {len(case_data.urgent_actions)} pending")

        # Legal references
        if case_data.matched_statutes:
            context_parts.append(f"Applicable Statutes: {', '.join(case_data.matched_statutes[:3])}")

        return "\n".join(context_parts)

    async def get_ai_context_dict(self, user_id: str, *, case_data: CaseData | None = None) -> dict[str, Any]:
        """Get case data as a dictionary for AI context"""
        case_data = case_data or await self.get_case_data(user_id)
        return case_data.to_dict()

# =============================================================================
# Module contract registration
# =============================================================================

register_function_group(
    FunctionGroupContract(
        module="documents",
        group_name="document_case_data",
        title="Document Case Data Projections",
        description=(
            "Aggregates transient DocumentDistributor reads into CaseData and derives calendar, "
            "deadline, form-autofill, and AI-context projections. Every async read rehydrates from "
            "tenant-owned vault data; DocumentHub keeps no process-lifetime cache of tenant content. "
            "Projection helpers accept an optional request-scoped case_data object to avoid repeated "
            "overlay reads within one request."
        ),
        inputs=("user_id", "case_data?"),
        outputs=("case_data", "calendar_events", "deadline_info", "form_autofill", "ai_context"),
        dependencies=("app.services.document_distributor.DocumentDistributor",),
        deterministic=True,
    )
)


# =============================================================================
# Singleton accessor
# =============================================================================

_hub: DocumentHub | None = None


def get_document_hub() -> DocumentHub:
    """Get or create the document hub singleton"""
    global _hub
    if _hub is None:
        _hub = DocumentHub()
    return _hub
