"""Portal service — builds the services catalog for the guest portal.

Reads from the PortalRegistry (SSOT) and returns the data needed to render
the portal page. No hallucination — all services are defined in the registry.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from app.modules.portal.pages import PortalPage, portal_pages
from app.modules.portal.registry import PortalService, portal

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PortalAccessState:
    """The visitor-facing storage/role state used to project portal CTAs."""

    storage_connected: bool = False
    role: str = "anonymous"
    user_id: str = ""


_ROLE_GATE_LABELS = {
    "advocate": "Advocate",
    "multi_client_advocate": "Advocate",
    "legal": "Legal",
    "judge": "Legal",
    "researcher": "Researcher",
    "research": "Researcher",
}


async def resolve_portal_access(request) -> PortalAccessState:
    """Resolve whether this visitor has a storage-connected member identity.

    The canonical signal is the onboarding START gate. A valid legacy session
    is accepted as a compatibility fallback for users whose gate row predates
    the gate system. Failure never blocks the public portal: it renders as an
    anonymous Public visitor instead.
    """
    try:
        from app.core.cookie_auth import extract_user_id
        from app.core.user_id import get_role_from_user_id

        user_id = extract_user_id(request) or ""
    except Exception as exc:
        logger.warning("Portal access cookie resolution failed: %s", type(exc).__name__)
        return PortalAccessState()

    if not user_id:
        return PortalAccessState()

    try:
        role = get_role_from_user_id(user_id) or "unknown"
    except Exception:
        role = "unknown"

    storage_connected = False
    try:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from app.core.database import get_engine
        from app.core.onboarding_state import get_onboarding_state

        engine = get_engine()
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            onboarding = await get_onboarding_state(user_id, db)
            storage_connected = onboarding.storage_connected
            if not storage_connected:
                try:
                    from app.modules.storage.router import get_valid_session

                    storage_connected = await get_valid_session(db, user_id, auto_refresh=False) is not None
                except Exception as exc:
                    logger.warning(
                        "Portal legacy session check failed for user %s: %s",
                        user_id[:4] + "***",
                        type(exc).__name__,
                    )
    except Exception as exc:
        logger.warning(
            "Portal access state resolution failed for user %s: %s",
            user_id[:4] + "***",
            type(exc).__name__,
        )

    return PortalAccessState(storage_connected=storage_connected, role=role, user_id=user_id)


def _role_gate_label(service: PortalService) -> str:
    """Human label for the first distinct role family allowed through a gate."""
    if not service.role_gate:
        return ""
    labels = []
    for role in service.role_gate:
        label = _ROLE_GATE_LABELS.get(role, role.replace("_", " ").title())
        if label not in labels:
            labels.append(label)
    return " or ".join(labels)


def project_portal_service(service: PortalService, access: PortalAccessState) -> dict[str, Any]:
    """Project one registry service into the truthful CTA for this visitor.

    Registry rows remain static SSOT. This projection is the one place where
    connection state and decoded storage role decide whether a CTA opens the
    real workspace, starts the matching storage-connect path, or honestly
    links to the Toolbox status page.
    """
    from app.core.navigation import navigation

    cta_label = service.cta_label
    cta_path = service.cta_path
    access_state = "public"
    is_available = True

    if service.access_group == "members":
        if not access.storage_connected:
            access_state = "connect_storage"
            is_available = False
            if service.connect_role:
                if service.connect_role in {"tenant", "user"}:
                    cta_path = navigation.get_onboarding_start()
                else:
                    cta_path = navigation.get_storage_connect_path(service.connect_role)
                cta_label = service.connect_cta_label or service.cta_label
        elif service.role_gate and access.role not in service.role_gate:
            access_state = "role_gated"
            is_available = False
        elif service.active_roles and access.role not in service.active_roles:
            access_state = "role_gated"
            is_available = False
        elif service.active_stage:
            stage = navigation.get_stage(service.active_stage)
            if stage:
                cta_path = stage.path
                cta_label = service.active_cta_label or service.cta_label
                access_state = "available"
            else:
                access_state = "unavailable"
                is_available = False
        else:
            access_state = "available"

    return {
        "id": service.id,
        "name": service.name,
        "short_description": service.short_description,
        "cta_label": cta_label,
        "cta_path": cta_path,
        "icon": service.icon,
        "category": service.category,
        "pillar": service.pillar,
        "order": service.order,
        "requires_auth": service.requires_auth,
        "description_long": service.description_long,
        "audiences": list(service.audiences),
        "access_group": service.access_group,
        "role_gate": list(service.role_gate),
        "active_roles": list(service.active_roles),
        "role_gate_label": _role_gate_label(service),
        "access_state": access_state,
        "is_available": is_available,
    }


def build_portal_access_groups(access: PortalAccessState) -> list[dict[str, Any]]:
    """Build the exact two portal groups in Brad-approved order."""
    groups: list[dict[str, Any]] = []
    for meta in portal.ACCESS_GROUPS:
        services = [
            project_portal_service(service, access)
            for service in portal.get_services_by_access_group(meta["id"])
        ]
        groups.append({**meta, "services": services})
    return groups


def get_portal_catalog(access: PortalAccessState | None = None) -> dict:
    """Build the complete portal catalog for rendering.

    Returns a dict with:
    - services: flat list of visible services in Public/Members group order
    - service_groups: exactly the Public and Members groups for /portal
    - categories: active categories with metadata for /services
    - total_services: count of visible services
    """
    access = access or PortalAccessState()
    data = portal.to_dict()
    service_groups = build_portal_access_groups(access)
    data["service_groups"] = service_groups
    data["services"] = [service for group in service_groups for service in group["services"]]
    data["portal_access"] = {
        "storage_connected": access.storage_connected,
    }
    logger.debug("Portal catalog built: %s services", data["total_services"])
    return data


def get_services_for_category(category: str) -> list[PortalService]:
    """Get visible services for a specific category."""
    return portal.get_services_by_category(category)


def get_service(service_id: str) -> PortalService | None:
    """Get a single service by ID."""
    return portal.get_service(service_id)


def get_footer_pages() -> list[PortalPage]:
    """Return pages that should appear in the footer."""
    return portal_pages.get_footer_pages()


def get_sitemap_pages() -> list[PortalPage]:
    """Return pages that should appear in the sitemap."""
    return portal_pages.get_sitemap_pages()


def get_page(page_id: str) -> PortalPage | None:
    """Get a single portal page by ID."""
    return portal_pages.get_page(page_id)


def get_page_by_path(path: str) -> PortalPage | None:
    """Get a single portal page by URL path."""
    return portal_pages.get_page_by_path(path)


def get_sitemap_entries() -> list[dict[str, str]]:
    """Return sitemap entries for SEO.

    Combines the root page, all registered portal pages, and the service
    detail pages. Each entry is a URL + priority + changefreq.
    """
    entries: list[dict[str, str]] = [
        {"path": "/", "priority": "1.0", "changefreq": "weekly"},
    ]
    # Add all registered portal pages
    for page in portal_pages.get_sitemap_pages():
        entries.append(
            {
                "path": page.path,
                "priority": "0.8" if page.id == "services" else "0.6",
                "changefreq": "weekly" if page.id in ("services", "tools") else "monthly",
            }
        )
    return entries
