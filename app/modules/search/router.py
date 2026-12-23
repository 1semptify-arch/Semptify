"""
Global Search API - metadata-only zero-possession search
========================================================

Searches across all Semptify data sources without server-side document-content
possession:
- Documents (metadata-only, read on demand from the tenant's own vault manifest)
- Timeline events
- Contacts
- Law library

Document bytes, extracted text, and summaries are never copied into a server-side
search index. Document matches are limited to tenant-owned metadata fields.
"""
# Migrated from app/routers/search.py into the search SDK module.
# All imports remain absolute since search is a CORE module.

import logging
import time
from datetime import UTC, datetime, time as datetime_time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.capabilities import require_capability
from app.core.database import get_db_session
from app.core.log_redaction import safe_exception_log_details
from app.core.security import StorageUser, green_access
from app.core.utc import to_utc

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_capability("app.modules.search.router"))])


# =============================================================================
# Schemas
# =============================================================================


class SearchResult(BaseModel):
    """A single search result."""

    id: str
    type: str  # document, timeline, contact, law
    title: str
    snippet: str
    url: str
    score: float = 1.0
    metadata: dict[str, Any] = Field(default_factory=dict)


class SearchResponse(BaseModel):
    """Search response with results grouped by type."""

    query: str
    total_results: int
    documents: list[SearchResult] = Field(default_factory=list)
    timeline: list[SearchResult] = Field(default_factory=list)
    contacts: list[SearchResult] = Field(default_factory=list)
    law_library: list[SearchResult] = Field(default_factory=list)


# =============================================================================
# Minnesota Tenant Law Quick Reference
# =============================================================================

MINNESOTA_LAW_ENTRIES = [
    {
        "id": "504b-161",
        "title": "Minnesota Statute 504B.161 - Covenants of Landlord",
        "content": "Landlord must keep premises fit for use, make repairs, keep in reasonable repair, comply with health codes. Implied warranty of habitability.",
        "url": "/law-library",
        "keywords": ["habitability", "repair", "health", "safety", "warranty", "fit", "condition"],
    },
    {
        "id": "504b-178",
        "title": "Minnesota Statute 504B.178 - Security Deposits",
        "content": "Security deposit return within 21 days. Interest required after 6 months. Itemized list of deductions. Maximum one month rent.",
        "url": "/law-library",
        "keywords": ["security deposit", "deposit", "return", "21 days", "deductions", "interest"],
    },
    {
        "id": "504b-285",
        "title": "Minnesota Statute 504B.285 - Eviction Actions",
        "content": "Eviction procedures, notice requirements, court process. Must file unlawful detainer action. Tenant has right to answer.",
        "url": "/law-library",
        "keywords": ["eviction", "unlawful detainer", "notice", "court", "answer", "hearing"],
    },
    {
        "id": "504b-321",
        "title": "Minnesota Statute 504B.321 - Notice to Quit",
        "content": "Proper notice requirements for termination. 14-day notice for nonpayment. Written notice required.",
        "url": "/law-library",
        "keywords": ["notice", "quit", "14 days", "termination", "nonpayment", "written"],
    },
    {
        "id": "504b-211",
        "title": "Minnesota Statute 504B.211 - Retaliation",
        "content": "Landlord cannot retaliate against tenant for exercising rights. Presumption of retaliation within 90 days.",
        "url": "/law-library",
        "keywords": ["retaliation", "rights", "complaint", "90 days", "protected"],
    },
    {
        "id": "504b-181",
        "title": "Minnesota Statute 504B.181 - Landlord Access",
        "content": "Landlord must give reasonable notice before entry. Emergency exceptions. Tenant right to privacy.",
        "url": "/law-library",
        "keywords": ["access", "entry", "notice", "privacy", "reasonable"],
    },
    {
        "id": "504b-155",
        "title": "Minnesota Statute 504B.155 - Tenant Remedies",
        "content": "Rent escrow and lease termination for habitability issues. Relief through housing court.",
        "url": "/law-library",
        "keywords": ["remedies", "escrow", "repair", "termination", "relief"],
    },
    {
        "id": "minn-ag-rights",
        "title": "Minnesota Tenant Rights - Attorney General Guide",
        "content": "Comprehensive tenant rights guide. Lease requirements, discrimination, repairs, eviction process, resources.",
        "url": "/law-library",
        "keywords": ["rights", "guide", "tenant", "lease", "discrimination", "resources"],
    },
]


# =============================================================================
# Helper Functions
# =============================================================================


def _snippet(text: str, query: str, max_length: int = 150) -> str:
    """Create a snippet highlighting the query match."""
    if not text:
        return ""

    text = text.strip()
    query_lower = query.lower()
    text_lower = text.lower()

    # Find query position
    pos = text_lower.find(query_lower)

    if pos >= 0:
        # Show context around match
        start = max(0, pos - 50)
        end = min(len(text), pos + len(query) + 100)
        snippet = text[start:end]
        if start > 0:
            snippet = "..." + snippet
        if end < len(text):
            snippet = snippet + "..."
        return snippet

    # No match, just truncate
    return text[:max_length] + ("..." if len(text) > max_length else "")


def _score_match(text: str, query: str) -> float:
    """Calculate relevance score for a match."""
    if not text:
        return 0.0

    text_lower = text.lower()
    query_lower = query.lower()
    query_words = query_lower.split()

    score = 0.0

    # Exact match bonus
    if query_lower in text_lower:
        score += 1.0

    # Word match scoring
    for word in query_words:
        if word in text_lower:
            score += 0.5
            # Title/start bonus
            if text_lower.startswith(word):
                score += 0.3

    return min(score, 2.0)  # Cap at 2.0


def _search_law_library(query: str) -> list[SearchResult]:
    """Search Minnesota law entries."""
    results = []
    query_lower = query.lower()
    query_words = query_lower.split()

    for entry in MINNESOTA_LAW_ENTRIES:
        # Check title, content, and keywords
        searchable = f"{entry['title']} {entry['content']} {' '.join(entry['keywords'])}".lower()

        # Score based on matches
        score = 0.0

        if query_lower in searchable:
            score += 1.5

        for word in query_words:
            if word in searchable:
                score += 0.5
            if word in entry["keywords"]:
                score += 0.3  # Keyword bonus

        if score > 0:
            results.append(
                SearchResult(
                    id=entry["id"],
                    type="law",
                    title=entry["title"],
                    snippet=_snippet(entry["content"], query),
                    url=entry["url"],
                    score=score,
                    metadata={"keywords": entry["keywords"]},
                )
            )

    # Sort by score
    results.sort(key=lambda r: r.score, reverse=True)
    return results[:5]  # Top 5


# =============================================================================
# Tenant-owned document metadata search
# =============================================================================


def _storage_access_token(user: StorageUser) -> str | None:
    """Return a usable storage token without treating placeholder strings as credentials."""
    token = getattr(user, "access_token", None)
    if token in (None, "", "auto", "no-token"):
        return None
    return token


def _document_metadata_fields(doc: Any) -> dict[str, str]:
    """Metadata fields that may be searched without reading document content."""
    return {
        "description": doc.description or "",
        "tags": " ".join(doc.tags or []),
        "document_type": doc.document_type or "",
        "mime_type": doc.mime_type or "",
        "registry_id": doc.registry_id or "",
        "vault_id": doc.vault_id or "",
        "filename": doc.filename or "",
    }


def _document_metadata_text(doc: Any) -> str:
    """Build the searchable metadata text for one vault manifest row."""
    return " ".join(value for value in _document_metadata_fields(doc).values() if value)


def _best_metadata_snippet(doc: Any, query: str) -> str:
    """Return a snippet from the metadata field that matched, never document text."""
    phrase = query.lower().strip()
    terms = [term for term in phrase.split() if term]
    for value in _document_metadata_fields(doc).values():
        value_lower = value.lower()
        if phrase and phrase in value_lower:
            return _snippet(value, query)
        for term in terms:
            if term in value_lower:
                return _snippet(value, term)
    return _snippet(doc.description or doc.filename or "", query)


def _document_file_type_values(doc: Any) -> set[str]:
    """Normalized type values exposed by the vault manifest."""
    values = set()
    if doc.document_type:
        values.add(doc.document_type.lower())
    if doc.mime_type:
        mime = doc.mime_type.lower()
        values.add(mime)
        if "/" in mime:
            values.add(mime.rsplit("/", 1)[-1])
    if doc.filename and "." in doc.filename:
        values.add(doc.filename.rsplit(".", 1)[-1].lower())
    return values


def _parse_advanced_date_range(date_from: str | None, date_to: str | None) -> tuple[datetime, datetime] | None:
    """Parse date-only filters as inclusive UTC day bounds."""
    if not (date_from and date_to):
        return None

    try:
        start_day = datetime.strptime(date_from, "%Y-%m-%d").date()
        end_day = datetime.strptime(date_to, "%Y-%m-%d").date()
    except ValueError:
        return None

    return (
        datetime.combine(start_day, datetime_time.min, tzinfo=UTC),
        datetime.combine(end_day, datetime_time.max, tzinfo=UTC),
    )


def _parse_manifest_datetime(value: Any) -> datetime | None:
    """Parse a vault manifest datetime without assuming one exact serialization."""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


async def _search_vault_document_metadata(
    query: str,
    user: StorageUser,
    *,
    limit: int,
    offset: int = 0,
    file_types: list[str] | None = None,
    tags: list[str] | None = None,
    date_range: tuple[datetime, datetime] | None = None,
    operator: str = "and",
) -> tuple[list[tuple[Any, float]], int]:
    """Search tenant-owned vault manifest metadata on demand.

    This intentionally reads only the tenant's vault.db manifest. It does not
    read document bytes, extraction overlays, summaries, or any server-side
    content index.
    """
    from app.services.vault_upload_service import get_vault_service

    docs = await get_vault_service().get_user_documents(user.user_id, access_token=_storage_access_token(user))

    phrase = query.lower().strip()
    terms = [term for term in phrase.split() if term]
    file_type_filter = {value.strip().lower() for value in (file_types or []) if value and value.strip()}
    tag_filter = {value.strip().lower() for value in (tags or []) if value and value.strip()}

    matches: list[tuple[Any, float]] = []
    for doc in docs:
        if file_type_filter and not (file_type_filter & _document_file_type_values(doc)):
            continue

        doc_tags = {str(tag).lower() for tag in (doc.tags or [])}
        if tag_filter and not (tag_filter & doc_tags):
            continue

        if date_range:
            uploaded_at = _parse_manifest_datetime(doc.uploaded_at)
            if uploaded_at is None:
                continue
            uploaded_instant = to_utc(uploaded_at)
            if not (date_range[0] <= uploaded_instant <= date_range[1]):
                continue

        searchable = _document_metadata_text(doc)
        haystack = searchable.lower()
        if not phrase:
            continue

        exact_phrase = phrase in haystack
        if operator == "phrase":
            matched = exact_phrase
        elif operator == "or":
            matched = exact_phrase or any(term in haystack for term in terms)
        else:
            matched = exact_phrase or all(term in haystack for term in terms)
        if not matched:
            continue

        score = _score_match(searchable, query)
        filename_lower = (doc.filename or "").lower()
        if phrase in filename_lower:
            score += 0.75
        elif any(term in filename_lower for term in terms):
            score += 0.25
        if phrase in {str(tag).lower() for tag in (doc.tags or [])}:
            score += 0.5
        matches.append((doc, score))

    matches.sort(key=lambda item: (-item[1], (item[0].filename or "").lower()))
    total = len(matches)
    return matches[offset : offset + limit], total


# =============================================================================
# Search Endpoint
# =============================================================================


def _parse_advanced_date_range(date_from: str | None, date_to: str | None) -> tuple[datetime, datetime] | None:
    """Parse date-only filters as inclusive UTC day bounds."""
    if not (date_from and date_to):
        return None

    try:
        start_day = datetime.strptime(date_from, "%Y-%m-%d").date()
        end_day = datetime.strptime(date_to, "%Y-%m-%d").date()
    except ValueError:
        return None

    return (
        datetime.combine(start_day, datetime_time.min, tzinfo=UTC),
        datetime.combine(end_day, datetime_time.max, tzinfo=UTC),
    )


@router.get("/", response_model=SearchResponse)
async def global_search(
    q: str = Query(..., min_length=1, description="Search query"),
    limit: int = Query(10, ge=1, le=50, description="Max results per category"),
    user: StorageUser = Depends(green_access),
):
    """
    Search across all Semptify data sources.

    Returns results grouped by type:
    - documents: tenant-owned vault metadata only (never extracted content)
    - timeline: Timeline events
    - contacts: Contact entries
    - law_library: Minnesota tenant law references
    """
    response = SearchResponse(query=q, total_results=0)

    # =========================================================================
    # SEARCH DOCUMENTS (metadata-only, zero-possession)
    # =========================================================================
    try:
        document_matches, total_document_matches = await _search_vault_document_metadata(q, user, limit=limit)

        for doc, score in document_matches:
            snippet = _best_metadata_snippet(doc, q)
            response.documents.append(
                SearchResult(
                    id=doc.vault_id,
                    type="document",
                    title=doc.filename or "Untitled Document",
                    snippet=snippet,
                    url=f"/documents?id={doc.vault_id}",
                    score=score,
                    metadata={
                        "document_type": doc.document_type,
                        "file_type": doc.mime_type,
                        "tags": doc.tags or [],
                        "created_at": doc.uploaded_at,
                        "highlights": [snippet] if snippet else [],
                        "metadata_only": True,
                    },
                )
            )

        logger.info(
            "Metadata-only document search returned %s of %s manifest matches",
            len(document_matches),
            total_document_matches,
        )

    except Exception as e:
        logger.warning("Metadata document search error: %s", safe_exception_log_details(e))

    # =========================================================================
    # SEARCH TIMELINE (SQL fallback for events)
    # =========================================================================
    async with get_db_session():
        try:
            from app.services.timeline_store import list_events_for_user_id

            q_lower = q.lower()
            events = [
                e
                for e in await list_events_for_user_id(user.user_id)
                if q_lower in (e.title or "").lower() or q_lower in (e.description or "").lower()
            ][:limit]

            for event in events:
                searchable = f"{event.title or ''} {event.description or ''}"
                score = _score_match(searchable, q)

                response.timeline.append(
                    SearchResult(
                        id=event.id,
                        type="timeline",
                        title=event.title or "Timeline Event",
                        snippet=_snippet(event.description or "", q),
                        url=f"/timeline?event={event.id}",
                        score=score,
                        metadata={
                            "event_type": event.event_type,
                            "event_date": event.event_date.isoformat() if event.event_date else None,
                            "is_evidence": event.is_evidence,
                        },
                    )
                )
        except Exception as e:
            logger.warning("Timeline search error: %s", safe_exception_log_details(e))

        # Search Contacts (vault overlays)
        try:
            from app.modules.contacts.service import list_contacts_for_user_id

            contact_overlays, _total = await list_contacts_for_user_id(user.user_id)

            needle = q.lower()
            for contact in contact_overlays[:limit]:
                p = contact.payload
                if not any(
                    needle in (p.get(field) or "").lower()
                    for field in ("name", "role", "organization", "notes")
                ):
                    continue
                searchable = f"{p.get('name') or ''} {p.get('role') or ''} {p.get('organization') or ''}"
                score = _score_match(searchable, q)

                response.contacts.append(
                    SearchResult(
                        id=contact.overlay_id,
                        type="contact",
                        title=p.get("name") or "Contact",
                        snippet=f"{p.get('role') or ''} - {p.get('organization') or ''}".strip(" -"),
                        url="/help",
                        score=score,
                        metadata={
                            "role": p.get("role"),
                            "phone": p.get("phone"),
                            "email": p.get("email"),
                        },
                    )
                )
        except Exception as e:
            logger.warning("Contact search error: %s", safe_exception_log_details(e))

    # Search Law Library (no DB, just local data)
    response.law_library = _search_law_library(q)

    # Sort each category by score
    response.documents.sort(key=lambda r: r.score, reverse=True)
    response.timeline.sort(key=lambda r: r.score, reverse=True)
    response.contacts.sort(key=lambda r: r.score, reverse=True)

    # Calculate total
    response.total_results = (
        len(response.documents) + len(response.timeline) + len(response.contacts) + len(response.law_library)
    )

    return response


@router.get("/advanced")
async def advanced_search(
    q: str = Query(..., min_length=1, description="Search query"),
    search_type: str = Query("metadata", description="Search type: metadata (document content search is disabled)"),
    operator: str = Query("and", description="Search operator: and, or, phrase"),
    file_types: str | None = Query(None, description="Comma-separated file types to filter"),
    tags: str | None = Query(None, description="Comma-separated tags to filter"),
    date_from: str | None = Query(None, description="Start date (YYYY-MM-DD)"),
    date_to: str | None = Query(None, description="End date (YYYY-MM-DD)"),
    limit: int = Query(20, ge=1, le=100, description="Max results"),
    offset: int = Query(0, ge=0, description="Results offset"),
    user: StorageUser = Depends(green_access),
):
    """
    Advanced metadata-only document search.

    Document content search is disabled under the zero-possession boundary.
    Only tenant-owned vault manifest metadata is searched: filename, document
    type, description, tags, MIME type, and manifest identifiers.
    """
    start_time = time.perf_counter()
    normalized_search_type = search_type.lower().strip()
    if normalized_search_type != "metadata":
        raise HTTPException(
            status_code=422,
            detail={
                "error": "content_search_disabled",
                "message": (
                    "Document content search is disabled under zero-possession. "
                    "Use search_type=metadata; only vault manifest metadata is searched."
                ),
            },
        )

    normalized_operator = operator.lower().strip()
    if normalized_operator not in {"and", "or", "phrase"}:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "unsupported_operator",
                "message": "Metadata search supports the operators: and, or, phrase.",
            },
        )

    if bool(date_from) != bool(date_to):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "incomplete_date_range",
                "message": "Provide both date_from and date_to in YYYY-MM-DD format.",
            },
        )

    date_range = None
    if date_from and date_to:
        date_range = _parse_advanced_date_range(date_from, date_to)
        if date_range is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "invalid_date_range",
                    "message": "Dates must use YYYY-MM-DD format.",
                },
            )
        if date_range[0] > date_range[1]:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "invalid_date_range",
                    "message": "date_from must be on or before date_to.",
                },
            )

    try:
        file_type_list = file_types.split(",") if file_types else None
        tag_list = tags.split(",") if tags else None
        document_matches, total = await _search_vault_document_metadata(
            q,
            user,
            limit=limit,
            offset=offset,
            file_types=file_type_list,
            tags=tag_list,
            date_range=date_range,
            operator=normalized_operator,
        )

        results = []
        for doc, score in document_matches:
            snippet = _best_metadata_snippet(doc, q)
            results.append(
                {
                    "document": {
                        "document_id": doc.vault_id,
                        "user_id": doc.user_id,
                        "title": doc.filename or "Untitled Document",
                        "metadata": {
                            "filename": doc.filename,
                            "document_type": doc.document_type,
                            "description": doc.description,
                            "mime_type": doc.mime_type,
                            "registry_id": doc.registry_id,
                            "vault_id": doc.vault_id,
                            "uploaded_at": doc.uploaded_at,
                            "processed": doc.processed,
                        },
                        "created_at": doc.uploaded_at,
                        "updated_at": doc.uploaded_at,
                        "file_type": doc.document_type or doc.mime_type or "unknown",
                        "tags": doc.tags or [],
                    },
                    "score": score,
                    "highlights": [snippet] if snippet else [],
                    "match_type": "metadata",
                }
            )

        return {
            "results": results,
            "total": total,
            "query": {
                "query": q,
                "search_type": "metadata",
                "operator": normalized_operator,
                "file_types": file_type_list,
                "tags": tag_list,
                "date_range": [date_range[0].isoformat(), date_range[1].isoformat()] if date_range else None,
                "limit": limit,
                "offset": offset,
            },
            "search_time": time.perf_counter() - start_time,
            "metadata_only": True,
            "content_search": "disabled_zero_possession",
        }

    except Exception as e:
        logger.error("Advanced metadata search error: %s", safe_exception_log_details(e))
        return {"error": "Search failed", "results": [], "total": 0, "metadata_only": True}


@router.get("/suggestions")
async def search_suggestions(
    q: str = Query(..., min_length=1, description="Partial query for suggestions"),
    limit: int = Query(10, ge=1, le=20, description="Max suggestions"),
    user: StorageUser = Depends(green_access),
):
    """
    Get metadata-derived search suggestions.

    Suggestions come from the tenant's current filenames, document types, and
    tags. Previous tenant queries are not stored server-side.
    """
    try:
        from app.services.vault_upload_service import get_vault_service

        docs = await get_vault_service().get_user_documents(user.user_id, access_token=_storage_access_token(user))
        needle = q.lower().strip()
        candidates: dict[str, str] = {}

        for doc in docs:
            values = [doc.filename, doc.document_type, *(doc.tags or [])]
            for value in values:
                if not value:
                    continue
                text = str(value).strip()
                if text and needle in text.lower():
                    candidates.setdefault(text.lower(), text)

        suggestions = sorted(
            candidates.values(),
            key=lambda value: (not value.lower().startswith(needle), value.lower()),
        )[:limit]

        return {"query": q, "suggestions": suggestions, "total": len(suggestions), "metadata_only": True}

    except Exception as e:
        logger.error("Search suggestions error: %s", safe_exception_log_details(e))
        return {"query": q, "suggestions": [], "total": 0, "metadata_only": True}


@router.get("/quick")
async def quick_search(
    q: str = Query(..., min_length=1),
    user: StorageUser = Depends(green_access),
):
    """
    Quick search for autocomplete/suggestions.
    Returns top 5 results across all categories.
    """
    full_results = await global_search(q=q, limit=3, user=user)

    # Combine and sort all results
    all_results = full_results.documents + full_results.timeline + full_results.contacts + full_results.law_library

    all_results.sort(key=lambda r: r.score, reverse=True)

    return {
        "query": q,
        "results": [r.dict() for r in all_results[:5]],
        "total": full_results.total_results,
    }
