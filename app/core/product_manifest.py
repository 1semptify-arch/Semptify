"""
Semptify Product Manifest — Single Source of Truth for Module Registration
==========================================================================

Purpose:
- Declare which routers belong to which product tier (CORE, EXTENDED, etc.)
- Eliminate the 200-line commented router-import blocks in main.py
- Make product boundaries explicit, testable, and enforceable
- Enable/disable entire product tiers with one line

Usage (in main.py):
    from app.core.product_manifest import ProductTier, register_tiers

    # Register only the core tenant-rights platform
    register_tiers(fastapi_app, ProductTier.CORE, ProductTier.DEV)

    # Future: enable extended legal tools
    # register_tiers(fastapi_app, ProductTier.CORE, ProductTier.EXTENDED)

Design Rules:
1. Every router entry knows its tier, module path, and import strategy.
2. Optional routers fail silently (ImportError/AttributeError logged as warning).
3. Required routers raise on import failure — the app should not start without them.
4. No business logic here. This is a declaration layer, not an execution layer.

==========================================================================
CAPABILITY SYSTEM CONTRACT — READ BEFORE ADDING ANY MODULE
==========================================================================

Every NEW Feature Module must do THREE things in this file:

  1. Add its module_path to CAPABILITY_DEFAULTS for every role that gets it
     by default. Admin is automatic — do NOT add to admin list.

  2. Call _register() in the correct tier block below (CORE / EXTENDED /
     ADVOCATE / ADMIN / RESEARCH / DEV). The module_path in _register()
     MUST be identical to the string used in CAPABILITY_DEFAULTS and in
     the require_capability() call inside the router itself.

  3. In the router file, add require_capability() as a router-level
     dependency so the gate is enforced on every endpoint automatically:

        from app.core.capabilities import require_capability
        router = APIRouter(
            dependencies=[Depends(require_capability("app.modules.X.router"))]
        )

Pipeline modules (context_loop, positronic_brain, vault services) are
EXEMPT from the capability system. They are always-on, never added to
CAPABILITY_DEFAULTS, and never gated with require_capability().

The string "app.modules.your_module.router" is the capability key.
It must be IDENTICAL in all three locations or the gate will not work.
==========================================================================
"""

from __future__ import annotations

import importlib
import logging
import os
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.core.upl_guardrails import UPLRiskTier

if TYPE_CHECKING:
    from fastapi import FastAPI

logger = logging.getLogger(__name__)


# =============================================================================
# Product Tiers
# =============================================================================


class ProductTier(str, Enum):
    """Semptify product tiers. Each tier is a bounded context."""

    CORE = "core"
    """Tenant-rights essentials. Always enabled."""

    EXTENDED = "extended"
    """Legal tools: eviction defense, court forms, case builder."""

    ADVOCATE = "advocate"
    """Advocate network: document delivery, collaboration, invite codes."""

    ADMIN = "admin"
    """Dashboards, analytics, batch ops, registry."""

    RESEARCH = "research"
    """AI intelligence: recognition, extraction, crawlers, dossiers."""

    DEV = "dev"
    """Internal: setup wizard, page editor, development tools."""

    @classmethod
    def all(cls) -> list[ProductTier]:
        return [cls.CORE, cls.EXTENDED, cls.ADVOCATE, cls.ADMIN, cls.RESEARCH, cls.DEV]


class FeesPolicy(str, Enum):
    """Semantic classification for how the word "fee" may be used in a module.

    - tenant_no_fees: the module is tenant-facing or public-facing and must not
      imply Semptify charges fees. Landlord-charged "fee" language is only
      allowed when it clearly refers to third-party charges, not Semptify.
    - exempt_advanced: the module is advanced/admin/research-only and uses
      "fee" as a domain term describing landlord conduct found in tenant
      evidence (e.g. `detect_repeated_fees`). The exemption is conditional on
      the module remaining unreachable by the tenant role.
    """

    TENANT_NO_FEES = "tenant_no_fees"
    EXEMPT_ADVANCED = "exempt_advanced"


# =============================================================================
# Module Entry
# =============================================================================


@dataclass(frozen=True)
class ModuleEntry:
    """Immutable declaration of a FastAPI router module.

    Attributes:
        module_path: Dotted Python path, e.g. "app.routers.documents"
        router_attr: Attribute holding the APIRouter on the module (default "router")
        tags: OpenAPI tag(s) for docs organization
        prefix: URL prefix, e.g. "/api/vault"
        optional: If True, import failure is logged and skipped. If False, app startup fails.
        tier: Which product tier this module belongs to
        log_message: Optional message logged on successful registration

        --- Module Flag Overlay (Phase 2.1) ---
        lifecycle: Maturity stage. One of:
            "stable"        — production-ready, all roles per requires_role
            "beta"          — admin + users with beta_dashboard flag
            "experimental"  — admin + users with experimental_ui flag
            "dev_only"      — admin only, in active development
            "preview"       — admin only, not for active use (demo/placeholder)
            "internal"      — first-party, trusted (alias for stable + origin=internal)
        origin: "internal" (first-party) or "external" (third-party, sandboxed)
        requires_role: Tuple of roles allowed to use this module (empty = all roles)
        requires_jurisdiction: Tuple of jurisdictions (e.g. ("MN",)) (empty = all)
        requires_gate: Gate that must be set before module is usable (e.g. "vault_initialized")
        feature_flag: Optional Feature enum value that gates this module at runtime
        dev_notes: Developer notes for unfinished work, stubs, or pending decisions

        --- UPL Risk Tier ---
        upl_risk_tier: Unauthorized Practice of Law risk classification for this
            module's output. Defaults to LOW (safest). Every module MUST declare
            its tier — see app/core/upl_guardrails.py for the enum and enforcement
            rules. Modules at MEDIUM_HIGH+ must display the canonical disclaimer
            and referral block on output surfaces.

        --- Fees Terminology Policy ---
        fees_policy: Whether this module is allowed to use "fee" as a domain term
            describing landlord conduct (exempt_advanced) or must avoid any
            implication that Semptify charges fees (tenant_no_fees). The
            exemption is conditional on the module remaining unreachable by the
            tenant role. Defaults to tenant_no_fees. Advanced/admin/research
            tiers default to exempt_advanced when no explicit value is supplied.

        --- External Module Fields (ignored for internal modules) ---
        external_repo: Git URL for external module source
        external_version: Pinned version string
        external_signature: Content hash (sha256:...) for integrity verification
        external_sandbox: If True, run in isolated sandbox with restricted permissions
    """

    module_path: str
    router_attr: str = "router"
    tags: tuple[str, ...] = ()
    prefix: str = ""
    optional: bool = True
    tier: ProductTier = ProductTier.CORE
    log_message: str = ""

    # Module Flag Overlay (Phase 2.1)
    lifecycle: str = "stable"
    origin: str = "internal"
    requires_role: tuple[str, ...] = ()
    requires_jurisdiction: tuple[str, ...] = ()
    requires_gate: str = ""
    feature_flag: str = ""
    dev_notes: str = ""

    # UPL risk tier — Unauthorized Practice of Law classification
    # Defaults to LOW (safest). Legal-adjacent modules MUST override.
    # See app/core/upl_guardrails.py for tier definitions and enforcement rules.
    upl_risk_tier: UPLRiskTier = UPLRiskTier.LOW

    # Fees terminology policy — tenant_no_fees by default. Advanced/admin/research
    # modules default to exempt_advanced in _register() when no value is supplied.
    fees_policy: FeesPolicy = FeesPolicy.TENANT_NO_FEES

    # External module fields (ignored for internal)
    external_repo: str = ""
    external_version: str = ""
    external_signature: str = ""
    external_sandbox: bool = True

    def __post_init__(self) -> None:
        # Tags must be non-empty for OpenAPI discoverability
        if not self.tags:
            object.__setattr__(self, "tags", (self._default_tag(),))
        # Validate lifecycle against allowed values
        allowed_lifecycles = ("stable", "beta", "experimental", "dev_only", "preview", "internal", "deprecated")
        if self.lifecycle not in allowed_lifecycles:
            raise ValueError(
                f"ModuleEntry {self.module_path}: lifecycle '{self.lifecycle}' "
                f"is invalid. Must be one of {allowed_lifecycles}"
            )
        # Validate origin
        if self.origin not in ("internal", "external"):
            raise ValueError(
                f"ModuleEntry {self.module_path}: origin '{self.origin}' is invalid. Must be 'internal' or 'external'"
            )
        # External modules must have external_repo
        if self.origin == "external" and not self.external_repo:
            raise ValueError(f"ModuleEntry {self.module_path}: origin='external' requires external_repo to be set")

    def _default_tag(self) -> str:
        """Derive a tag from the module name if none provided."""
        parts = self.module_path.split(".")
        name = parts[-1] if parts else "unknown"
        return name.replace("_", " ").title()

    @property
    def qualified_name(self) -> str:
        """Fully-qualified reference for debugging."""
        return f"{self.module_path}:{self.router_attr}"

    @property
    def is_external(self) -> bool:
        """True if this is a third-party module requiring sandboxed execution."""
        return self.origin == "external"

    @property
    def is_dev_only(self) -> bool:
        """True if this module is in active development and admin-only."""
        return self.lifecycle == "dev_only"

    @property
    def is_preview(self) -> bool:
        """True if this module is a placeholder/demo not for active use."""
        return self.lifecycle == "preview"

    @property
    def visibility_label(self) -> str:
        """Human-readable visibility for admin UI."""
        if self.lifecycle == "dev_only":
            return "Admin only (in development)"
        if self.lifecycle == "preview":
            return "Admin only (preview/placeholder)"
        if self.lifecycle == "experimental":
            return "Admin + experimental_ui flag"
        if self.lifecycle == "beta":
            return "Admin + beta_dashboard flag"
        if self.lifecycle in ("stable", "internal"):
            return "All roles per requires_role"
        return self.lifecycle


# =============================================================================
# Manifest Registry
# =============================================================================


class _ManifestRegistry:
    """In-memory registry of all declared module entries."""

    def __init__(self) -> None:
        self._entries: list[ModuleEntry] = []

    def add(self, *entries: ModuleEntry) -> None:
        """Register one or more entries."""
        for entry in entries:
            if not isinstance(entry, ModuleEntry):
                raise TypeError(f"Expected ModuleEntry, got {type(entry).__name__}")
            self._entries.append(entry)

    def by_tier(self, *tiers: ProductTier) -> list[ModuleEntry]:
        """Return entries matching the requested tiers (ordered by registration)."""
        tier_set = set(tiers)
        return [e for e in self._entries if e.tier in tier_set]

    def by_lifecycle(self, *lifecycles: str) -> list[ModuleEntry]:
        """Return entries matching the requested lifecycle stages."""
        lc_set = set(lifecycles)
        return [e for e in self._entries if e.lifecycle in lc_set]

    def by_origin(self, origin: str) -> list[ModuleEntry]:
        """Return entries matching the requested origin ('internal' or 'external')."""
        return [e for e in self._entries if e.origin == origin]

    def external(self) -> list[ModuleEntry]:
        """Return all external (third-party) entries."""
        return [e for e in self._entries if e.origin == "external"]

    def dev_only(self) -> list[ModuleEntry]:
        """Return all dev_only entries (admin-only, in active development)."""
        return [e for e in self._entries if e.lifecycle == "dev_only"]

    def preview(self) -> list[ModuleEntry]:
        """Return all preview entries (admin-only, placeholder/demo)."""
        return [e for e in self._entries if e.lifecycle == "preview"]

    def find(self, module_path: str) -> ModuleEntry | None:
        """Find an entry by module_path. Returns None if not found."""
        for e in self._entries:
            if e.module_path == module_path:
                return e
        return None

    def all(self) -> list[ModuleEntry]:
        return list(self._entries)

    def validate(self) -> dict:
        """Check for duplicate module_path+router_attr combinations."""
        seen: set[str] = set()
        duplicates: list[str] = []
        for entry in self._entries:
            key = entry.qualified_name
            if key in seen:
                duplicates.append(key)
            seen.add(key)
        return {
            "total": len(self._entries),
            "duplicates": duplicates,
            "valid": len(duplicates) == 0,
        }

    def summary(self) -> dict:
        """Return a summary dict of the manifest for admin UI / diagnostics."""
        by_tier_count: dict[str, int] = {}
        by_lifecycle_count: dict[str, int] = {}
        by_origin_count: dict[str, int] = {}
        for e in self._entries:
            by_tier_count[e.tier.value] = by_tier_count.get(e.tier.value, 0) + 1
            by_lifecycle_count[e.lifecycle] = by_lifecycle_count.get(e.lifecycle, 0) + 1
            by_origin_count[e.origin] = by_origin_count.get(e.origin, 0) + 1
        return {
            "total": len(self._entries),
            "by_tier": by_tier_count,
            "by_lifecycle": by_lifecycle_count,
            "by_origin": by_origin_count,
        }


# =============================================================================
# Global Manifest Instance
# =============================================================================

MANIFEST = _ManifestRegistry()


def _register(
    module_path: str,
    router_attr: str = "router",
    tags: tuple[str, ...] = (),
    prefix: str = "",
    optional: bool = True,
    tier: ProductTier = ProductTier.CORE,
    log_message: str = "",
    # Module Flag Overlay (Phase 2.1)
    lifecycle: str = "stable",
    origin: str = "internal",
    requires_role: tuple[str, ...] = (),
    requires_jurisdiction: tuple[str, ...] = (),
    requires_gate: str = "",
    feature_flag: str = "",
    dev_notes: str = "",
    upl_risk_tier: UPLRiskTier = UPLRiskTier.LOW,
    fees_policy: FeesPolicy | None = None,
    # External module fields
    external_repo: str = "",
    external_version: str = "",
    external_signature: str = "",
    external_sandbox: bool = True,
) -> ModuleEntry:
    """Convenience helper to create and register a ModuleEntry in one call.

    Accepts all Module Flag Overlay fields (Phase 2.1) in addition to the
    original registration fields. Existing callers do not need to change —
    new fields default to safe values (lifecycle='stable', origin='internal').

    If fees_policy is not supplied, CORE and DEV modules default to
    tenant_no_fees; EXTENDED/ADVOCATE/ADMIN/RESEARCH modules default to
    exempt_advanced. This convention is enforced by the fees_policy guardrail,
    which fails the build if an exempt_advanced module becomes tenant-reachable.
    """
    if fees_policy is None:
        if tier in (ProductTier.EXTENDED, ProductTier.ADVOCATE, ProductTier.ADMIN, ProductTier.RESEARCH):
            fees_policy = FeesPolicy.EXEMPT_ADVANCED
        else:
            fees_policy = FeesPolicy.TENANT_NO_FEES

    entry = ModuleEntry(
        module_path=module_path,
        router_attr=router_attr,
        tags=tags,
        prefix=prefix,
        optional=optional,
        tier=tier,
        log_message=log_message,
        lifecycle=lifecycle,
        origin=origin,
        requires_role=requires_role,
        requires_jurisdiction=requires_jurisdiction,
        requires_gate=requires_gate,
        feature_flag=feature_flag,
        dev_notes=dev_notes,
        upl_risk_tier=upl_risk_tier,
        fees_policy=fees_policy,
        external_repo=external_repo,
        external_version=external_version,
        external_signature=external_signature,
        external_sandbox=external_sandbox,
    )
    MANIFEST.add(entry)
    return entry


# =============================================================================
# CORE TIER — Tenant-Rights Essentials (Always Active)
# =============================================================================

# Health & system
_register("app.modules.health.router", tags=("Health",), optional=False, tier=ProductTier.CORE)
_register("app.core.versioning", router_attr="version_router", tags=("System",), tier=ProductTier.CORE)

# Entry points & routing
_register("app.modules.preamble.router", tags=("Preamble",), tier=ProductTier.CORE)
_register("app.modules.risc.router", tags=("RISC",), tier=ProductTier.CORE)
_register("app.modules.role_ui.router", tags=("Role UI",), tier=ProductTier.CORE)

# Storage & identity
_register("app.modules.storage.router", tags=("Storage Auth",), tier=ProductTier.CORE)
_register(
    "app.modules.user.router",
    tags=("User",),
    tier=ProductTier.CORE,
    log_message="User router active — act-as impersonation endpoints enabled",
)
_register(
    "app.modules.rent.router",
    prefix="/api/rent",
    tags=("Rent Ledger",),
    tier=ProductTier.CORE,
    dev_notes=(
        "Full rent account ledger: payments, fees, deposits, credits, charges. "
        "Amounts stored in cents; running balance computed per user. Vault-persisted "
        "via RENT_LEDGER_ENTRY overlays (legacy rent_payments rows migrate on first read). "
        "Entries can be user-entered or OCR-extracted and linked to overlay highlights."
    ),
    log_message="Rent ledger router active — full account ledger endpoints enabled",
)
_register(
    "app.modules.auth.router",
    tags=("Authentication",),
    tier=ProductTier.CORE,
    log_message="Auth status router active at /api/auth/me",
)
_register(
    "app.modules.onboarding.reconnect",
    tags=("Onboarding", "Reconnect"),
    tier=ProductTier.CORE,
    log_message="Reconnect router active at /storage/reconnect (owned by onboarding module)",
)

# Document & vault system
_register("app.modules.documents.router", tags=("Documents",), tier=ProductTier.CORE)
_register(
    "app.modules.vault.router",
    prefix="/api/vault",
    tags=("Document Vault",),
    tier=ProductTier.CORE,
    dev_notes="Canonical document storage vault. Upload, certify, and serve documents from the user's cloud provider. UI uploads go through /api/dc/intake/upload/auto. Incident endpoints migrated from retired app.modules.vault_all_in_one.router; that module is removed. vault_engine.router is the separate access-control layer and is NOT a duplicate.",
)
_register(
    "app.modules.vault_engine.router",
    prefix="/api/vault-engine",
    tags=("Vault Engine", "Access Control"),
    tier=ProductTier.CORE,
    lifecycle="dev_only",
    requires_role=("admin",),
    dev_notes="Access-control engine for vault resources (permissions, sharing, audit). Distinct from document-storage vault. Not yet user-facing.",
)
_register(
    "app.modules.timeline.router",
    prefix="/api/timeline",
    tags=("Unified Timeline",),
    tier=ProductTier.CORE,
    dev_notes="Canonical timeline API (DB-backed TimelineEvent model). Briefcase router's in-memory timeline-event CRUD removed 2026-07-15 as duplicate. Workflow router is NOT a duplicate — it only reads timeline counts for routing decisions.",
)
_register(
    "app.modules.eviction_timeline.router",
    prefix="/api/eviction-timeline",
    tags=("Eviction Timeline",),
    tier=ProductTier.CORE,
    dev_notes="Tenant-facing eviction case timeline. T2 data. subject_id is a placeholder with no FK — accountability_ledger boundary is deferred.",
)
_register(
    "app.modules.briefcase.router",
    tags=("Briefcase",),
    tier=ProductTier.CORE,
    dev_notes="Annotation + document-briefcase API. Timeline-event CRUD removed 2026-07-15 (was duplicate of app.modules.timeline.router). Annotations still store linked_event_id for cross-reference to canonical timeline events.",
)
_register(
    "app.modules.packet_builder.router",
    tags=("Packet Builder",),
    tier=ProductTier.CORE,
    dev_notes="Unified curated-export builder for case packets and evidence bundles. Supports overlay and clean modes with zip/pdf output.",
)
_register(
    "app.modules.workflow.router",
    tags=("Workflow",),
    tier=ProductTier.CORE,
    dev_notes="Deterministic routing engine. Reads timeline_events count as a routing signal — NOT a timeline implementation. Distinct from app.modules.timeline.router.",
)
_register("app.modules.workflow_validator.router", tags=("Admin",), tier=ProductTier.CORE)

# Rights & education
_register(
    "app.modules.state_laws.router",
    tags=("State Laws",),
    tier=ProductTier.CORE,
    lifecycle="beta",
    upl_risk_tier=UPLRiskTier.LOW,
    dev_notes="11 states complete (CA, FL, GA, IL, MI, MN, NC, NY, OH, PA, TX). 38 states remain stubs with external resource links only.",
)
_register("app.modules.law_library.router", tags=("Law Library",), tier=ProductTier.CORE, upl_risk_tier=UPLRiskTier.LOW)
_register(
    "app.modules.law_library.router",
    router_attr="page_router",
    tags=("Law Library",),
    tier=ProductTier.CORE,
    log_message="Law Library page route active at /law-library",
    upl_risk_tier=UPLRiskTier.LOW,
)

# Core tools
_register("app.modules.contacts.router", tags=("Contact Manager",), tier=ProductTier.CORE)

# Call Manager — ACT!-style outreach desk: contact queue, interactive call
# scripts, tap-outcome logging, auto fan-out to journal/timeline/calendar.
_register(
    "app.modules.call_manager.router",
    tags=("Call Manager",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    dev_notes="Personal call desk. Pairs with contacts (read) + calendar/journal/timeline (write fan-out). DEV-tier: local god-mode tooling.",
    log_message="Call Manager router connected",
)
_register(
    "app.modules.journal.router",
    prefix="/api/journal",
    tags=("Journal",),
    tier=ProductTier.CORE,
    lifecycle="beta",
    dev_notes="Free-form tenant journal — contemporaneous notes, conversations, incidents, repair requests. Vault-persisted via JOURNAL_ENTRY overlays (legacy journal_entries rows migrate on first read). Surfaces in tenant briefcase.",
    log_message="Journal router connected at /api/journal",
)
_register("app.modules.public_forms.router", tags=("Public Forms",), tier=ProductTier.CORE)
_register(
    "app.modules.voice.router",
    prefix="/api/voice",
    tags=("Voice",),
    tier=ProductTier.CORE,
    lifecycle="beta",
    dev_notes="Voice-to-text fallback. Web Speech API is the default; this router is the server fallback.",
    log_message="Voice router connected at /api/voice",
)
_register(
    "app.modules.resource_directory.router",
    tags=("Resource Directory",),
    tier=ProductTier.CORE,
    lifecycle="beta",
    dev_notes="Community resource directory for tenant housing-rights support. Public list/read endpoints plus Tailscale-gated admin CRUD and CSV import. last_verified staleness tracking is a safety requirement.",
    log_message="Resource Directory router connected at /api/resources and /admin/resources",
)
_register(
    "app.modules.search.router",
    prefix="/api/search",
    tags=("Global Search",),
    tier=ProductTier.CORE,
    dev_notes="Canonical metadata-only global search API. Document results read tenant-owned vault manifest metadata on demand; no server-side document-content index. Distinct from app.services.vault_search and the legacy/unused app.core.postgres_fts utility.",
)
_register("app.modules.pdf_tools.router", tags=("PDF Tools",), tier=ProductTier.CORE)
_register(
    "app.modules.preview.router",
    prefix="/api/preview",
    tags=("Document Preview",),
    tier=ProductTier.CORE,
    log_message="Document Preview router connected - Multi-format preview generation active",
)
_register(
    "app.modules.document_converter.router",
    tags=("Document Converter",),
    tier=ProductTier.CORE,
    dev_notes="Canonical document converter module. Legacy app/modules/document_converter.py standalone file removed — it was shadowed by this package.",
)
_register(
    "app.modules.legal_analysis.router",
    tags=("Legal Analysis",),
    tier=ProductTier.CORE,
    upl_risk_tier=UPLRiskTier.LOW_MEDIUM,
)
_register(
    "app.modules.context_engine.router",
    tags=("Context Engine", "Facts", "Stories"),
    tier=ProductTier.CORE,
    dev_notes="Verified-facts + tenant-stories engine. Distinct from context_loop (runtime state/event loop).",
    log_message="Context Engine router connected — verified facts + tenant stories active",
)
_register(
    "app.modules.page_composer.router",
    tags=("Page Composer", "Facts", "Stories", "Case"),
    tier=ProductTier.CORE,
    log_message="Page Composer router connected — unified page view (facts + stories + case)",
)
_register(
    "app.modules.page_router",
    router_attr="router",
    tags=("Pages", "Manifest"),
    tier=ProductTier.CORE,
    log_message="Unified page router connected — manifest-driven template routes",
    dev_notes="Dynamically serves all PAGE_MANIFEST template routes that are not in _SKIP_ROUTES. Adds 44 routes; 15 routes with dedicated handlers are skipped.",
)

# Public portal — guest portal + services catalog for semptify.org
_register(
    "app.modules.portal.router",
    tags=("Portal", "Public", "Services"),
    tier=ProductTier.CORE,
    log_message="Portal router connected — guest portal + services catalog active at /api/portal",
)
_register(
    "app.modules.portal.router",
    router_attr="seo_router",
    tags=("Portal", "SEO"),
    tier=ProductTier.CORE,
    log_message="Portal SEO router connected — sitemap.xml + robots.txt active",
)

# Public surface — stateless landing + i18n endpoints
_register(
    "app.modules.public_surface.router",
    tags=("Public", "Landing", "i18n"),
    tier=ProductTier.CORE,
    log_message="Public surface router connected — /api/landing/facts and /api/i18n/* active",
)

# Debug surface — development-only maintenance endpoints
_register(
    "app.modules.debug.router",
    tags=("Debug",),
    tier=ProductTier.CORE,
    log_message="Debug router connected — /debug/* maintenance endpoints active (gated by SECURITY_MODE)",
)

# UI Composer — self-assembling tenant GUI (Phase 1A)
_register(
    "app.modules.ui_composer.router",
    tags=("UI Composer", "GUI"),
    tier=ProductTier.CORE,
    log_message="UI Composer router connected — /api/ui/page, /api/ui/fragment, /api/ui/process active",
)

# Tenant Feed Aggregator — RECORD pillar data source (Phase 1B)
_register(
    "app.modules.tenant_feed.router",
    tags=("Tenant Feed", "RECORD"),
    tier=ProductTier.CORE,
    log_message="Tenant Feed router connected — /api/tenant/feed active (aggregated timeline)",
)

# Real-time
_register("app.modules.websocket.router", prefix="/ws", tags=("WebSocket Events",), tier=ProductTier.CORE)

# Free APIs
_register(
    "app.modules.free_api.router",
    tags=("Free APIs",),
    tier=ProductTier.CORE,
    dev_notes="Canonical free API router at /freeapi/*. Backed by app/modules/free_api_pack.py utility library (PropertyLookup, LandlordLookup, CourtScraper, Violations, Inspections, Statutes). free_api_pack is a shared library, not a separate module — no longer registered independently.",
)

# Plugins
# _register("app.modules.plugins.router", tags=("Plugin System",), tier=ProductTier.CORE)  # INACTIVE: Marketplace not built

# Modular components & core infrastructure
# _register("app.modules.components.router", tags=("Modular Components",), tier=ProductTier.CORE,
#           log_message="Modular Components router connected - Component system integration active")  # INACTIVE: Dev scaffolding
_register("app.modules.core_system.router", router_attr="core_router", tags=("Core System",), tier=ProductTier.CORE)
_register(
    "app.modules.security.router",
    prefix="/api/security",
    tags=("Advanced Security",),
    tier=ProductTier.CORE,
    log_message="Advanced Security router connected - 2FA and session management active",
)

# MNDES — Court Exhibit System (MN Supreme Court Order ADM09-8010 compliance)
_register(
    "app.modules.mndes.router",
    tags=("MNDES",),
    optional=False,
    tier=ProductTier.CORE,
    lifecycle="beta",
    dev_notes="3 NotImplementedError pending external MN Supreme Court API. Contact EAST team.",
    log_message="MNDES router loaded — Court Exhibit System active",
)

# Info Donation — post-resolution opt-in info donation ("help the next tenant")
_register(
    "app.modules.info_donation.router",
    prefix="/api/info-donation",
    tags=("Info Donation",),
    tier=ProductTier.CORE,
    lifecycle="beta",
    fees_policy=FeesPolicy.TENANT_NO_FEES,
    dev_notes="Opt-in anonymized donation gated on issue-resolved (POST /resolved or ISSUE_RESOLVED event). Versioned informed consent, per-item opt-in, aggregate-only, withdrawable. T2. Spec: handoffs/info-donation-possibilities-2026-09-19.md.",
)


# =============================================================================
# EXTENDED TIER — Legal Tools & Advanced Features (Disabled by Default)
# =============================================================================

# FEMS — Forensic Evidence Management System
_register(
    "app.modules.fems.router",
    tags=("FEMS",),
    prefix="",
    optional=True,
    tier=ProductTier.EXTENDED,
    log_message="FEMS router loaded — Forensic Evidence Management active at /api/fems",
)

_register(
    "app.modules.eviction_defense.router",
    tags=("Eviction Defense Toolkit",),
    tier=ProductTier.EXTENDED,
    upl_risk_tier=UPLRiskTier.HIGH,
    dev_notes="Canonical eviction-defense toolkit. Legacy app/modules/tenant_defense.py standalone file removed — it was shadowed by this router.",
)
_register("app.modules.zoom_court.router", tags=("Zoom Courtroom",), tier=ProductTier.EXTENDED)
_register("app.modules.zoom_court_prep.router", tags=("Zoom Court Prep",), tier=ProductTier.EXTENDED)
_register(
    "app.modules.court_forms.router", tags=("Court Forms",), tier=ProductTier.EXTENDED, upl_risk_tier=UPLRiskTier.HIGH
)
_register(
    "app.modules.court_packet.router",
    tags=("Court Packet",),
    tier=ProductTier.EXTENDED,
    upl_risk_tier=UPLRiskTier.MEDIUM,
)
# _register("app.modules.legal_filing.router", tags=("Legal Filing",), tier=ProductTier.EXTENDED)  # INACTIVE: Not integrated with mesh/network
_register(
    "app.modules.legal_trails.router",
    tags=("Legal Trails",),
    tier=ProductTier.EXTENDED,
    dev_notes=(
        "Tenant-facing accountability tracker. Records persist per-user as "
        "LEGAL_TRAIL_RECORD overlays in VAULT_RECORDS_FILE (was: global "
        "in-memory dicts, unauthenticated — replaced 2026-11-06, legal-ui "
        "slice 3). Every endpoint requires a session (require_tier T2). "
        "Page served at GET /legal-trails/; JSON overview moved to /overview."
    ),
)
_register(
    "app.modules.legal.router",
    tags=("Legal", "Court Filing", "Discovery", "Exhibits", "Workspace"),
    tier=ProductTier.EXTENDED,
    upl_risk_tier=UPLRiskTier.MEDIUM_HIGH,
    log_message="Legal workspace router connected — matters, filings, discovery, exhibits active",
)
_register(
    "app.modules.coview.router",
    tags=("Co-View", "Shared Viewing"),
    tier=ProductTier.EXTENDED,
    upl_risk_tier=UPLRiskTier.MEDIUM,
    log_message="Co-view router connected — eyes-only shared document sessions active",
)

# Case management
_register("app.modules.intake.router", tags=("Document Intake",), tier=ProductTier.EXTENDED)
_register("app.modules.guided_intake.router", tags=("Guided Intake",), tier=ProductTier.EXTENDED)
_register(
    "app.modules.case_builder.router",
    tags=("Case Builder",),
    tier=ProductTier.EXTENDED,
    upl_risk_tier=UPLRiskTier.MEDIUM,
    dev_notes="Canonical case-builder module. Legacy app/modules/case_builder.py standalone file removed — it was shadowed by this package. Case/incident records vault-persisted as INCIDENT overlays (integer incident_id preserved in payload; legacy rows migrate on first read).",
)
_register(
    "app.modules.case_review.router",
    prefix="/api/case-review",
    tags=("Case Review", "Evidence Index"),
    tier=ProductTier.EXTENDED,
    upl_risk_tier=UPLRiskTier.MEDIUM,
    dev_notes=(
        "Case File Review & Evidence Index — locked spec 2026-09-27. Per-case legend, "
        "evidence notes with multi-document links, and category/evidence_type document tags "
        "persisted as EVIDENCE_INDEX overlays in the tenant's vault (zero server persistence, "
        "originals immutable, nothing certified). NOT in CAPABILITY_DEFAULTS — unlocks on the "
        "legal_share_initialized flag: tenant self-marks that they've shared their case file "
        "with a legal reviewer (sharing itself happens outside Semptify per Decision 1)."
    ),
)
# Legal Share — tenant-granted, token-gated case file review share
# (supersedes Case Review spec §8 "sharing happens outside Semptify").
_register(
    "app.modules.legal_share.router",
    prefix="/api/legal-share",
    tags=("Legal Share", "Case Share"),
    tier=ProductTier.EXTENDED,
    lifecycle="beta",  # tenant-visible since lane-one PR-D (2026-12-10):
    # document-first shares are the one way to share; reviewer writes stay
    # off behind LEGAL_SHARE_REVIEWER_WRITES (MD2)
    upl_risk_tier=UPLRiskTier.MEDIUM,
    dev_notes=(
        "Tenant creates an expiring, revocable /r/{token} link into a selected slice of a case "
        "(documents, notes, deadlines, summary) for an outside reviewer. Reviewer is anonymous — "
        "the owner-scoped token is the entire credential. CASE_SHARE overlays at VAULT_RECORDS_FILE; "
        "REVIEW_THREAD Q&A overlays at VAULT_CASE_REVIEW_FILE. Creating a share sets "
        "legal_share_initialized via the existing case_review path."
    ),
    log_message="Legal Share router connected",
)
_register(
    "app.modules.legal_share.router",
    router_attr="pages_router",
    tags=("Legal Share Pages",),
    tier=ProductTier.EXTENDED,
    lifecycle="beta",
    upl_risk_tier=UPLRiskTier.MEDIUM,
    dev_notes="Page routes: /legal-share (tenant management UI, cookie-gated) and /r/{token} (anonymous reviewer portal, token-gated).",
)
_register("app.modules.progress.router", tags=("Progress Tracker",), tier=ProductTier.EXTENDED)
_register("app.modules.actions.router", tags=("Smart Actions",), tier=ProductTier.EXTENDED)
_register("app.modules.plan_maker.router", tags=("Plan Maker",), tier=ProductTier.EXTENDED)
_register("app.modules.tools_api.router", tags=("Tools",), tier=ProductTier.EXTENDED)

# Complaints / accountability
_register(
    "app.modules.complaints.router",
    tags=("Complaint Wizard",),
    tier=ProductTier.EXTENDED,
    log_message="Complaint Filing Wizard loaded - Regulatory accountability tools active",
    dev_notes="Canonical complaint-filing wizard. Legacy app/modules/complaint_wizard_module.py standalone (Mesh SDK, DISABLED in main.py) removed — shadowed by this router. Drafts/filings vault-persisted as COMPLAINT overlays (legacy complaints rows migrate on first read).",
)
_register(
    "app.modules.housing_accountability.router",
    router_attr="accountability_router",
    tags=("Housing Accountability",),
    tier=ProductTier.EXTENDED,
    lifecycle="beta",
    fees_policy=FeesPolicy.EXEMPT_ADVANCED,
    dev_notes="detect_repeated_fees() fully implemented — groups by fee type, jurisdiction-aware legal basis, safe date parsing.",
)
_register(
    "app.modules.housing_accountability.pattern_history",
    router_attr="pattern_history_router",
    tags=("Pattern History",),
    tier=ProductTier.EXTENDED,
    lifecycle="beta",
    fees_policy=FeesPolicy.EXEMPT_ADVANCED,
    dev_notes="Depends on housing_accountability pattern matching.",
)

# Accountability Ledger — subject registry, documented patterns, political alignments
# Foundation data model for the accountability platform (design: handoffs/accountability-platform-design-2026-09-14.md)
_register(
    "app.modules.accountability_ledger.router",
    router_attr="accountability_ledger_router",
    tags=("Accountability Ledger", "Political Tracker", "Research"),
    tier=ProductTier.RESEARCH,
    lifecycle="beta",
    fees_policy=FeesPolicy.EXEMPT_ADVANCED,
    dev_notes="Subject registry + documented patterns + political alignments. Resolves EvictionTimelineEvent.subject_id FK placeholder.",
)

# Legal Intel — entity/attorney/shell-LLC lookups + cross-entity court patterns
# Ported from app-legal-intel (models + intel + pattern engine; crawlers not ported).
_register(
    "app.modules.legal_intel.router",
    router_attr="legal_intel_router",
    tags=("Legal Intel", "Accountability", "Research"),
    tier=ProductTier.RESEARCH,
    lifecycle="beta",
    fees_policy=FeesPolicy.EXEMPT_ADVANCED,
    dev_notes="'Who owns this LLC' intel: entities, attorneys, cases, dockets, shell-LLC clusters. Complements accountability_ledger.",
)

# External system mappings (court cases, properties, agencies)
_register(
    "app.modules.external_mappings.router",
    router_attr="mappings_router",
    tags=("External Mappings", "Court Cases", "Properties", "Agencies"),
    tier=ProductTier.EXTENDED,
    lifecycle="beta",
    dev_notes="Bridge between Semptify and external systems. CRUD for cross-system ID mappings.",
)

# Dispute Tracker — property management dispute resolution + comparison tracking
_register(
    "app.modules.dispute_tracker.router",
    prefix="/api/dispute-tracker",
    tags=("Dispute Tracker",),
    tier=ProductTier.EXTENDED,
    lifecycle="beta",
    fees_policy=FeesPolicy.TENANT_NO_FEES,
    dev_notes="Greenfield tenant-facing module for property-management disputes and fee/term comparison tracking. T2 data sensitivity (descriptions, parties, dates). Records vault-persisted as DISPUTE_RECORD/COMPARISON_ENTRY overlays (legacy rows migrate on first read).",
    log_message="Dispute Tracker router connected at /api/dispute-tracker",
)

# Role management
_register("app.modules.role_upgrade.router", tags=("Role Management",), tier=ProductTier.EXTENDED)


# =============================================================================
# ADVOCATE TIER — Collaboration & Document Delivery (Disabled by Default)
# =============================================================================

_register("app.modules.document_delivery.router", tags=("Document Delivery",), tier=ProductTier.ADVOCATE)
_register("app.modules.communication.router", tags=("Communications",), tier=ProductTier.ADVOCATE)
_register("app.modules.invite_codes.router", tags=("Invite Codes",), tier=ProductTier.ADVOCATE)
_register("app.modules.advocate.router", tags=("Advocate", "Clients", "Case Management"), tier=ProductTier.ADVOCATE)


# =============================================================================
# ADMIN TIER — Dashboards, Analytics, Batch Ops (Disabled by Default)
# =============================================================================

_register(
    "app.modules.system_health.router",
    prefix="/api/admin/system",
    tags=("System Health",),
    tier=ProductTier.ADMIN,
    requires_role=("admin",),
    log_message="System Health router connected — admin status and registry summary",
)
_register(
    "app.modules.run_modules.router",
    prefix="/api/admin/run",
    tags=("Run Modules",),
    tier=ProductTier.ADMIN,
    requires_role=("admin",),
    log_message="Run Modules router connected — admin-only execution surface",
)
_register(
    "app.modules.correspondence.router",
    prefix="/api/admin/correspondence",
    tags=("Correspondence",),
    tier=ProductTier.ADMIN,
    requires_role=("admin",),
    dev_notes="Wiring-only pass. Templates/log endpoints return no PII; /send returns 501 until data model and T2 handling are designed.",
    log_message="Correspondence router connected — admin-only (PII-free wiring pass)",
)
_register(
    "app.modules.user_concerns.router",
    prefix="/api/admin/user-concerns",
    tags=("User Concerns",),
    tier=ProductTier.ADMIN,
    requires_role=("admin",),
    dev_notes="Wiring-only pass. List/summary endpoints return no PII; write endpoints return 501 until T2 data model and retention policy are designed.",
    log_message="User Concerns router connected — admin-only (PII-free wiring pass)",
)
_register(
    "app.modules.advanced.router",
    prefix="/api/admin/advanced",
    tags=("Advanced / Dev Tools",),
    tier=ProductTier.ADMIN,
    requires_role=("admin",),
    dev_notes="Admin-only dev tools. Non-cost-guard endpoints (guardrail, sync, build status) come first. Cost-guard detect_repeated_fees is a PII-free fee-metadata wrapper.",
    log_message="Advanced router connected — admin-only build/guardrail/sync/cost-guard tools",
)
_register(
    "app.modules.admin_console.router",
    prefix="/admin-console",
    tags=("Admin Console",),
    tier=ProductTier.ADMIN,
    log_message="Admin Console router connected - System maintenance and diagnostics active",
)
_register(
    "app.modules.admin_console.module_flags",
    tier=ProductTier.ADMIN,
    lifecycle="internal",
    requires_role=("admin",),
    dev_notes="Phase 2.4 — Module Flag Overlay admin UI. Provides /admin/api/module-flags endpoints for runtime lifecycle/feature_flag overrides.",
    log_message="Module Flag Overlay admin router active — /admin/api/module-flags",
)
_register(
    "app.modules.analytics.router",
    prefix="/api/analytics",
    tags=("Analytics",),
    tier=ProductTier.ADMIN,
    log_message="Analytics router connected - Usage and performance tracking active",
)
_register("app.modules.dashboard.router", tags=("Unified Dashboard",), tier=ProductTier.ADMIN)
_register("app.modules.enterprise_dashboard.router", tags=("Enterprise Dashboard",), tier=ProductTier.ADMIN)
_register(
    "app.modules.admin_auth.router",
    tags=("Admin Auth", "Public"),
    tier=ProductTier.ADMIN,
    log_message="Admin auth router connected — /admin/api/login-step1 and /admin/api/login-step2 active",
)
_register(
    "app.modules.admin_api.router",
    tags=("Admin", "Maintenance"),
    tier=ProductTier.ADMIN,
    log_message="Admin API router connected — /admin/api/logs/level and /admin/api/verify active",
)
_register(
    "app.modules.batch.router",
    prefix="/api/batch",
    tags=("Batch Operations",),
    tier=ProductTier.ADMIN,
    log_message="Batch Operations router connected - orchestration shell active (no handlers registered)",
)
_register("app.modules.registry.router", tags=("Document Registry",), tier=ProductTier.ADMIN)
_register("app.modules.tenancy_hub.router", tags=("Tenancy Hub",), tier=ProductTier.ADMIN)
_register(
    "app.modules.capabilities.router",
    prefix="",
    tags=("Capabilities",),
    tier=ProductTier.ADMIN,
    log_message="Capabilities router active — user capability and overlay management enabled",
)
_register(
    "app.modules.manager.router",
    tags=("Manager", "Case Assignment", "Reporting", "Bulk Ops"),
    tier=ProductTier.ADMIN,
    log_message="Manager router connected — case assignment, reporting, bulk ops active",
)
_register(
    "app.modules.funding_mgmt.router",
    tags=("Funding Management",),
    tier=ProductTier.ADMIN,
    lifecycle="beta",
    dev_notes="Admin-only funding dashboard and prospectus. Requires require_admin dependency.",
)


# =============================================================================
# RESEARCH TIER — AI Intelligence (Disabled by Default)
# =============================================================================

_register("app.modules.recognition.router", tags=("Document Recognition",), tier=ProductTier.RESEARCH)
_register("app.modules.extraction.router", tags=("Form Field Extraction",), tier=ProductTier.RESEARCH)
_register("app.modules.crawler.router", tags=("Crawler",), tier=ProductTier.RESEARCH)
_register(
    "app.modules.research.router",
    tags=("Research Module",),
    tier=ProductTier.RESEARCH,
    dev_notes="Canonical landlord/property research router. Legacy app/modules/research_module.py standalone file removed — it was shadowed by this package.",
)
_register("app.modules.form_data.router", prefix="/api/form-data", tags=("Form Data Hub",), tier=ProductTier.RESEARCH)
# Old app.modules.overlays.router retired 2026-06-18 — superseded by unified_overlays.router (SSOT).
# 943-line legacy router removed from registration; no callers used /api/overlays/ paths.
_register(
    "app.modules.unified_overlays.router",
    tags=("Unified Overlays",),
    tier=ProductTier.RESEARCH,
    log_message="Unified Overlays router connected - Non-destructive annotation system active",
)
_register(
    "app.modules.cloud_sync.router",
    tags=("Cloud Sync",),
    tier=ProductTier.RESEARCH,
    log_message="Cloud Sync router connected - User-controlled data persistence active",
    dev_notes="Canonical cloud-sync module. Legacy app/services/user_cloud_sync.py duplicate removed — identical to cloud_sync/service.py. Single caller (public_forms/router.py) repointed to canonical path.",
)

# AI infrastructure — brain/mesh subsystem (3 distinct layers, NOT duplicates):
#   - app.services.positronic_brain  : brain service (imported by calendar, documents, location, recognition, workflow, case_auto_creation)
#   - app.core.positronic_mesh       : mesh core utility (imported by vault, module_hub, module_sdk, ui_composer, location_service)
#   - app.core.mesh_network          : network layer (imported by mesh_handlers)
# All three module routers below are intentionally DISABLED (experimental, guarded by ENABLE_HEAVY_SERVICES).
# _register("app.modules.brain.router", prefix="/brain", tags=("Positronic Brain",), tier=ProductTier.RESEARCH,
#           lifecycle="experimental", feature_flag="experimental_ai_model",
#           dev_notes="Heavy service. Memory-optimized load. Guarded by ENABLE_HEAVY_SERVICES.",
#           log_message="Positronic Brain connected - Central intelligence hub active")
# _register("app.modules.auto_mode.router", tags=("Auto Mode",), tier=ProductTier.RESEARCH)  # INACTIVE: Not production-ready
# Tagged as preview in roadmap — not registered until production-ready
_register("app.modules.emotion.router", tags=("Emotion Engine",), tier=ProductTier.RESEARCH, lifecycle="experimental")
# _register("app.modules.positronic_mesh.router", prefix="/api", tags=("Positronic Mesh",), tier=ProductTier.RESEARCH,
#           lifecycle="experimental", feature_flag="experimental_ai_model",
#           dev_notes="Heavy service. Guarded by ENABLE_HEAVY_SERVICES.")
# _register("app.modules.mesh_network.router", prefix="/api", tags=("Mesh Network",), tier=ProductTier.RESEARCH,
#           lifecycle="experimental", feature_flag="beta_mesh_network")
_register(
    "app.modules.module_hub.router",
    prefix="/api",
    tags=("Module Hub",),
    tier=ProductTier.RESEARCH,
    lifecycle="experimental",
    feature_flag="experimental_ui",
    dev_notes="Heavy service. Memory-optimized load.",
)
_register(
    "app.modules.functionx.router",
    tags=("FunctionX",),
    tier=ProductTier.RESEARCH,
    lifecycle="dev_only",
    dev_notes="FunctionX concept — not yet defined.",
)

# Funding / location
_register("app.modules.funding_search.router", tags=("Funding & Tax Credit Search",), tier=ProductTier.RESEARCH)
_register("app.modules.hud_funding.router", tags=("HUD Funding Guide",), tier=ProductTier.RESEARCH)
_register("app.modules.location.router", tags=("Location",), tier=ProductTier.RESEARCH)

# Campaign / public / fraud
_register("app.modules.campaign.router", tags=("Campaign Orchestration",), tier=ProductTier.RESEARCH)
_register("app.modules.public_exposure.router", tags=("Public Exposure",), tier=ProductTier.RESEARCH)
_register("app.modules.fraud_exposure.router", tags=("Fraud Exposure",), tier=ProductTier.RESEARCH)

# Litigation intelligence
_register(
    "app.modules.litigation_intelligence.router",
    router_attr="lis_router",
    tags=("Litigation Intelligence",),
    tier=ProductTier.RESEARCH,
    dev_notes="17 live endpoints in lis_router. module_routes_list.txt route-count discrepancy resolved.",
    log_message="Litigation Intelligence System router connected - Justice-grade legal intelligence active",
)


# =============================================================================
# DEV TIER — Internal Tools (Enabled in Development)
# =============================================================================

_register("app.modules.setup.router", prefix="/api/setup", tags=("Setup Wizard",), tier=ProductTier.DEV)
_register("app.modules.page_index.router", tags=("Page Index",), tier=ProductTier.DEV)
_register(
    "app.modules.page_editor.router",
    tags=("Page Editor",),
    tier=ProductTier.DEV,
    log_message="Page Editor router connected - Interactive editor for static & Jinja2 templates",
)
_register("app.modules.development.router", tags=("Development Tools",), tier=ProductTier.DEV)
_register(
    "app.modules.dev_lab.router",
    prefix="/dev/lab",
    tags=("Dev Lab",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    requires_role=("admin",),
    dev_notes="Phase 3.1a — Incubator hub for dev modules. Lists dev_only modules, runs tests, promotes lifecycle stages.",
    log_message="Dev Lab router active — /dev/lab (admin-only)",
)
_register(
    "app.modules.agent_orchestrator.router",
    prefix="/api/agent-orchestrator",
    tags=("Agent Orchestrator",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    requires_role=("admin",),
    dev_notes="Forge task queue for parallel agent work. v1 in-memory. Generates copy-paste prompts for the unlimited model fleet (GLM-5.2, SWE-1.6, SWE-1.7, Kimi 2.7) from workbook stub/duplicate rows.",
    log_message="Agent Orchestrator router active — /api/agent-orchestrator (admin-only)",
)
_register(
    "app.modules.local_ai.router",
    tags=("Local AI",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    dev_notes="Generic local-AI backend bridge (Ollama/LM Studio/etc.). Router is factory-built via create_router(LocalAIConfig); products opt in by calling register_local_ai. Manifest entry exists so the FunctionGroupContracts in register.py satisfy contract_route_check; _load_router skips cleanly until a module-level router is provided.",
)
_register(
    "app.modules.dev_lab.ideas",
    prefix="/dev/lab/ideas",
    tags=("Dev Ideas",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    requires_role=("admin",),
    dev_notes="Phase 3.1b/3.6 — Idea submission pipeline. Submit/list/promote ideas to dev modules.",
    log_message="Dev Ideas router active — /dev/lab/ideas (admin-only)",
)
_register(
    "app.modules.filedored.router",
    tags=("Filedored",),
    tier=ProductTier.DEV,
    log_message="Filedored router connected - Virtual document organization active",
)
_register(
    "app.modules.data_freshness.router",
    tags=("Data Freshness",),
    tier=ProductTier.CORE,
    log_message="Data Freshness router connected - Automated data staleness prevention active",
)
_register(
    "app.modules.inventory.router",
    tags=("Inventory Management",),
    tier=ProductTier.DEV,
    log_message="Inventory Management router connected - File rotation and dating system active",
)
_register(
    "app.modules.judge.router",
    tags=("Judge", "Deprecated", "Merged Into Legal"),
    tier=ProductTier.DEV,
    lifecycle="deprecated",
    requires_role=("admin",),
    dev_notes="Judge role DEPRECATED 2026-06-23. Merged into Legal as sub_role='judge'. Stub for backward compat.",
    log_message="Judge module registered as deprecated (merged into Legal sub-role)",
)

# Calendar — Total Recollection Viewer (per user vision 2026-06-28)
_register(
    "app.modules.calendar.router",
    prefix="/api/calendar",
    tags=("Calendar",),
    tier=ProductTier.DEV,
    lifecycle="beta",
    dev_notes="Total Recollection Viewer — appointments, ledger, court dates, contacts, communications, journal. Yearly→monthly→weekly→daily→hourly drill-down. Events vault-persisted as CALENDAR_EVENT overlays (legacy calendar_events rows migrate on first read).",
)

# Sticky Notes — per-user scratch-pad (overlay-based, no certified document)
_register(
    "app.modules.sticky_notes.router",
    tags=("Sticky Notes", "Record"),
    tier=ProductTier.CORE,
    lifecycle="beta",
    dev_notes="Tenant scratch-pad: copy text from any page, paste into a private notepad stored as STICKY_NOTE overlays in the user's cloud. Page route /record/notes. API /api/sticky-notes.",
)

# Law Linker v2 — official-source pop-out for citations
_register(
    "app.modules.law_linker.router",
    tags=("Law Linker", "KNOW"),
    tier=ProductTier.CORE,
    lifecycle="beta",
    dev_notes="Citation pop-out: click a marked citation to open a window with word-for-word official text and a Save to Scratch Pad button. API /api/law-linker/citation. Page /law-linker/pop-out.",
)

# Settlement Awareness — verified public housing outcomes beside citations
_register(
    "app.modules.settlement_awareness.router",
    tags=("Settlement Awareness", "KNOW"),
    tier=ProductTier.DEV,
    lifecycle="experimental",
    dev_notes="Verified pool of real housing settlements/judgments/enforcement actions surfaced in the Law Linker pop-out. Every record passes the Part 3B gate (source, fabrication check, human attestation, <90-day freshness); stale records auto-hide. API /api/settlement-awareness/related + operator intake/resolve/recheck.",
)

# Tactics — Legal tactics development tools
_register(
    "app.modules.tactics.router",
    tags=("Tactics",),
    tier=ProductTier.DEV,
    lifecycle="beta",
    dev_notes="Legal tactics recommendations, evidence checklist, pre-hearing timeline, retaliation/habitability checks.",
)

# Page Shell is a CORE rendering dependency of Page Composer. The /api/page-shell
# introspection/demo routes remain admin-gated, but the renderer itself is used by
# production tenant routes (/gui/page/{subject}, /gui/dashboard, /api/page/{subject}/render).
_register(
    "app.modules.page_shell.router",
    prefix="/api/page-shell",
    tags=("Page Shell", "Pillar Mixer"),
    tier=ProductTier.CORE,
    lifecycle="stable",
    dev_notes="Core shell + rendering engine for the pillar-mixer backbone. Renders four skeletons (RECORD/KNOW/ACT/GOVERN) from a validated page config. Used directly by Page Composer's tenant-facing routes; the /api/page-shell debug endpoints stay admin-only. Does not pick blends or compute intensity. Spec: temp/semptify_pillar_mixer_backbone.md",
    log_message="Page Shell router active — core production renderer",
)
_register(
    "app.modules.example_payment_tracking",
    tags=("Payment Tracking",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    dev_notes="Standalone payment tracking module with /payments router. Mesh SDK pattern.",
)
_register(
    "app.modules.legal_filing_module",
    router_attr="legal_filing_router",
    tags=("Legal Filing",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    dev_notes="Thin wrapper that mounts the legal_filing router from app.modules.legal_filing. 5 endpoints under /api/legal-filing.",
)

# Executive Administration — the org's own nonprofit back office (Brad,
# 2026-11-08): MN+federal 501(c)(3) formation roadmap, compliance calendar,
# board/meetings/minutes, policies, books of record (990 classes, restricted
# funds, donor receipts), grant readiness. Admin-elevation gated at
# /admin/executive; also allow-listed for DEPLOY_TARGET=render_mvp so it
# lives privately on semptify.org behind login + the /admin/* identity wall.
_register(
    "app.modules.executive_admin.router",
    prefix="/admin/executive",
    tags=("Executive Admin",),
    tier=ProductTier.DEV,
    lifecycle="dev_only",
    requires_role=("admin",),
    dev_notes="Org-level records only (exec_ledger_entries, exec_records) — never tenant data. Page GET / redirects to /admin/login when not elevated; every /api/* route answers 404 without elevation cookie or admin token.",
    log_message="Executive Admin router connected — /admin/executive (elevation-gated)",
)
# =============================================================================
# UPL Matrix — Conceptual module registrations
# =============================================================================
# These modules are declared in the UPL risk matrix but do not yet have code.
# When a module is built, update its entry with the real module_path and
# move it to the appropriate tier block above.

# Modules wired via main.py direct import (tracked here for manifest visibility)
_register(
    "app.modules.context_loop.router",
    tags=("Context Loop",),
    tier=ProductTier.DEV,
    lifecycle="stable",
    optional=True,
    dev_notes="Runtime state/event loop (nervous system). Distinct from context_engine (verified-facts + tenant-stories engine). Wired via main.py subscribe_context_loop_events().",
)

# Phase 2 / internal utilities
_register(
    "app.modules.export_import.router",
    prefix="/api/export-import",
    tags=("Legacy Export/Import",),
    tier=ProductTier.DEV,
    lifecycle="deprecated",
    dev_notes=(
        "Zero-possession containment: legacy export/import job endpoints return HTTP 410 before reading request data; "
        "no server-side artifacts or import storage. Canonical tenant-owned document export is /api/vault/export. "
        "Final removal/replacement remains a product decision."
    ),
    log_message="Legacy Export/Import router connected - quarantined; canonical document export is /api/vault/export",
)
_register(
    "app.modules.testing.router",
    prefix="/api/testing",
    tags=("Automated Testing",),
    tier=ProductTier.DEV,
    log_message="Automated Testing router connected - Comprehensive testing framework active",
)
_register(
    "app.modules.documentation.router",
    prefix="/api/docs",
    tags=("API Documentation",),
    tier=ProductTier.DEV,
    log_message="API Documentation router connected - Developer portal active",
)
_register(
    "app.modules.document_center.router",
    prefix="/api/dc",
    tags=("Document Center",),
    tier=ProductTier.CORE,
    lifecycle="stable",
    requires_role=(),
    dev_notes=(
        "Document Center — 3-pane GUI (left: vault list, center: viewer, right: overlays). "
        "✅ Slice 1: HTML shell. "
        "✅ Slice 2: real vault list from DB. "
        "✅ Slice 3: iframe/img/download viewer states + /view endpoint. "
        "✅ Slice 4: /overlays endpoint — synthesizes 6 progress items from VaultDocument metadata. "
        "✅ Slice 5: /type endpoint — DB persistence + DOCUMENT_CLASSIFICATION overlay + one-trip right-panel refresh. "
        "✅ Slice 6b: GET /api/dc/unlocks; renderUnlocks() async+cache; CSS extracted. "
        "✅ Slice 7: openOverlay() drill-down (items field + DOM toggle); "
        "_overlayDataByDoc cache; unlock invalidation on type save. "
        "✅ Slice 8: _formatExpandItems per-type formatting (pill, code, icons); "
        "OCR excerpt cap 200ch; items list cap 10. "
        "Forge: 28/28 smoke tests. 5 contracts. Promoted beta → stable 2026-06-28."
    ),
    log_message="Document Center router connected at /api/dc (stable — tenant workhorse)",
)
_register(
    "app.modules.document_center.router",
    router_attr="pages_router",
    tags=("Document Center Pages",),
    tier=ProductTier.CORE,
    lifecycle="stable",
    requires_role=(),
    dev_notes=(
        "Page routes: /dc/read/{vault_id} — the lane-one focused quick-read page "
        "(2026-12-10). Cookie-gated inside the handler. Same module_path as the "
        "DC API entry, so it mounts wherever the API mounts, incl. render_mvp."
    ),
)
_register(
    "app.modules.document_center.intake_router",
    prefix="/api/dc/intake",
    tags=("Document Center Intake",),
    tier=ProductTier.CORE,
    lifecycle="stable",
    requires_role=(),
    dev_notes=(
        "Vault-first production intake API — second router inside the document_center "
        "module. Browser upload/process entry points are POST /upload/auto and "
        "POST /process/vault/{vault_id}; they analyze bytes in memory and write only "
        "vault state/overlays. The OCR-first confirm-loop API also lives here "
        "(POST /start, GET /{session_id}, POST /{session_id}/answer, "
        "POST /{session_id}/finalize). Cookie/session ownership enforced inside "
        "each handler; sessions are ephemeral in-memory per ADR-0007. "
        "Manifest registration is what mounts it: previously it was only mounted "
        "by an explicit create_app block gated on non-MVP + non-lazy, so the whole "
        "/api/dc/intake tree 404'd under DEPLOY_TARGET=render_mvp and "
        "SEMPTIFY_LAZY_ROUTERS=1 (task-5f475242, 2026-11-19)."
    ),
    log_message="Document Center intake router connected at /api/dc/intake",
)


# =============================================================================
# Capability Defaults — Role-based Default Feature Module Sets
# =============================================================================
#
# These are the Feature Modules seeded into user_capabilities on first login.
# Keys match UserRole values: "tenant", "advocate", "manager", "admin".
# Values are module_path strings matching ModuleEntry.module_path.
#
# Rules:
# - Only Feature Modules go here. Pipeline modules are always-on, never listed.
# - Keep tenant defaults small — stressed users need clarity, not noise.
# - Advocate gets everything tenant gets plus collaboration tools.
# - Admin gets all tiers.
# - Adding a module here does NOT enable it for existing users — only new logins.
#   Use a migration or admin grant to backfill existing users.
# =============================================================================

CAPABILITY_DEFAULTS: dict[str, list[str]] = {
    "tenant": [
        "app.modules.vault.router",
        "app.modules.timeline.router",
        "app.modules.eviction_timeline.router",
        "app.modules.documents.router",
        "app.modules.journal.router",
        "app.modules.voice.router",
        "app.modules.rent.router",
        "app.modules.state_laws.router",
        "app.modules.law_library.router",
        "app.modules.contacts.router",
        "app.modules.search.router",
        "app.modules.packet_builder.router",
        "app.modules.dispute_tracker.router",
        "app.modules.sticky_notes.router",
        "app.modules.law_linker.router",
        "app.modules.document_center.router",
        "app.modules.info_donation.router",
    ],
    "advocate": [
        # Everything tenant gets
        "app.modules.vault.router",
        "app.modules.timeline.router",
        "app.modules.eviction_timeline.router",
        "app.modules.documents.router",
        "app.modules.journal.router",
        "app.modules.rent.router",
        "app.modules.state_laws.router",
        "app.modules.law_library.router",
        "app.modules.contacts.router",
        "app.modules.search.router",
        # Plus extended legal tools
        "app.modules.case_builder.router",
        "app.modules.packet_builder.router",
        "app.modules.eviction_defense.router",
        "app.modules.court_forms.router",
        "app.modules.legal_trails.router",
        "app.modules.legal.router",
        "app.modules.intake.router",
        "app.modules.guided_intake.router",
        "app.modules.plan_maker.router",
        "app.modules.dispute_tracker.router",
        "app.modules.sticky_notes.router",
        "app.modules.law_linker.router",
        # Plus collaboration
        "app.modules.document_delivery.router",
        "app.modules.communication.router",
        "app.modules.invite_codes.router",
        "app.modules.advocate.router",
        "app.modules.document_center.router",
    ],
    "manager": [
        "app.modules.documents.router",
        "app.modules.timeline.router",
        "app.modules.eviction_timeline.router",
        "app.modules.contacts.router",
        "app.modules.state_laws.router",
        "app.modules.search.router",
        "app.modules.manager.router",
    ],
    "admin": [
        # Admin gets all tiers — resolved at runtime from MANIFEST
        # This sentinel value triggers full-grant in seed_capability_defaults()
        "__all__",
    ],
}


# =============================================================================
# FUTURE: Role + Jurisdiction + Device Module Activation (NOT BUILT YET)
# =============================================================================
#
# ONRAMP PLAN — when ready to build:
#
# 1. Add optional fields to ModuleEntry:
#       requires_role: tuple[str, ...] = ()        # e.g. ("tenant", "advocate")
#       requires_jurisdiction: tuple[str, ...] = () # e.g. ("MN", "CA")
#       requires_gate: str = ""                     # e.g. "vault_initialized"
#
# 2. Build resolve_modules(role, jurisdiction, gates, device) → set[str]
#       Returns the set of module_paths the current user is allowed to use.
#       Lives in app/core/module_resolver.py
#
# 3. Add ModuleGateMiddleware — on each request check if the module is
#       in the user's resolved set. Return 403 if not.
#       No changes to startup — all routers stay mounted.
#       Enforcement is per-request, not per-startup.
#
# 4. True lazy loading (later, for mobile/low-resource devices):
#       Mount routers dynamically per session instead of at startup.
#
# DO NOT BUILD until basic system (CORE + EXTENDED) is stable and tested.
#
# =============================================================================

# =============================================================================
# Special / Dynamic Registrations (handled inline in main.py, not in manifest)
# =============================================================================
# These are imported dynamically inside create_app() and are NOT in the manifest
# because they require conditional logic beyond tier membership:
#
# - Dakota County eviction defense (conditional DAKOTA_AVAILABLE flag)
# - Any future feature-flagged modules that need runtime env checks
#
# Everything else is declared above and activated by tier membership.


# =============================================================================
# Deploy Target Gating (MVP / Render)
# =============================================================================

_MVP_ALLOWED_MODULES: frozenset[str] | None = None


def get_deploy_target() -> str | None:
    """Return the active DEPLOY_TARGET env value, if any."""
    return os.getenv("DEPLOY_TARGET") or None


def is_mvp_deploy() -> bool:
    """True when DEPLOY_TARGET=render_mvp (minimal Render free-tier build)."""
    return get_deploy_target() == "render_mvp"


def get_mvp_allowed_modules() -> frozenset[str]:
    """Return the explicit allow-list of module paths for the MVP Render build.

    Current policy:
    - All ProductTier.CORE router modules are included (tenant-rights essentials).
    - app.modules.intake.router is NOT included in MVP. It is the legacy
      disk-backed intake surface; production Pass 1 document intake lives in the
      CORE document_center module at /api/dc/intake/upload/auto and writes only
      vault state/overlays.
    - app.modules.executive_admin.router is included even though it is DEV,
      because Executive Administration lives privately on semptify.org
      (Brad, 2026-11-08 — supersedes "keep admin off render_mvp" for this
      module only; gated by elevation cookie/admin token + the /admin/*
      identity wall).
    - app.modules.admin_auth.router and app.modules.admin_api.router are
      included even though they are ADMIN tier, because the public-voice
      moderation lane (/admin/public-voice + /admin/api/public-forms/*)
      needs working login-step1/step2 and review endpoints in production
      (Brad, 2026-11-11). Access remains gated by AdminNetworkMiddleware
      (ADMIN_IP_RANGES) + password/TOTP elevation.
    - This set is a starting point; the exact MVP feature set should be
      reviewed and tightened as the Render MVP stabilizes.
    """
    global _MVP_ALLOWED_MODULES
    if _MVP_ALLOWED_MODULES is None:
        core_paths = {e.module_path for e in MANIFEST.all() if e.tier == ProductTier.CORE}
        _MVP_ALLOWED_MODULES = frozenset(
            core_paths
            | {
                # lane-one PR-D (2026-12-10): document-first anonymous share
                # links are part of the MVP lane. One entry mounts both the
                # API router (/api/legal-share) and the pages router
                # (/r/{token}) — the allow-list matches on module_path.
                "app.modules.legal_share.router",
                "app.modules.executive_admin.router",
                "app.modules.admin_auth.router",
                "app.modules.admin_api.router",
            }
        )
    return _MVP_ALLOWED_MODULES


# =============================================================================
# Registration API
# =============================================================================


def _load_router(entry: ModuleEntry):
    """Import a module and extract its router attribute.

    Returns the router object on success, None on failure (if optional).
    Raises ImportError/AttributeError if optional=False.
    """
    try:
        module = importlib.import_module(entry.module_path)
        return getattr(module, entry.router_attr)
    except (ImportError, AttributeError, SystemError) as exc:
        if entry.optional:
            logger.warning(
                "Router import skipped (%s:%s): %s",
                entry.module_path,
                entry.router_attr,
                exc,
            )
            return None
        raise RuntimeError(f"Required router failed to load: {entry.qualified_name}") from exc


def register_tiers(app: FastAPI, *tiers: ProductTier) -> dict:
    """Register all module routers for the given product tiers.

    Args:
        app: The FastAPI application instance
        *tiers: One or more ProductTier values to enable

    Returns:
        Registration report: {"registered": int, "skipped": int, "errors": int}
    """
    if not tiers:
        raise ValueError("At least one ProductTier must be specified")

    if is_mvp_deploy():
        allowed_modules = get_mvp_allowed_modules()
        entries = [e for e in MANIFEST.all() if e.module_path in allowed_modules]
        logger.info("DEPLOY_TARGET=render_mvp: loading %d MVP core modules", len(entries))
    else:
        entries = MANIFEST.by_tier(*tiers)
    registered = 0
    skipped = 0
    errors = 0

    logger.info("=" * 60)
    logger.info("Loading product tiers: %s", ", ".join(t.value for t in tiers))
    logger.info("=" * 60)

    for entry in entries:
        router = _load_router(entry)
        if router is None:
            skipped += 1
            continue

        kwargs: dict[str, object] = {"tags": list(entry.tags)}
        if entry.prefix:
            kwargs["prefix"] = entry.prefix

        try:
            app.include_router(router, **kwargs)
            registered += 1
            if entry.log_message:
                logger.info("   %s", entry.log_message)
        except Exception as exc:
            logger.error("Failed to include_router %s: %s", entry.qualified_name, exc)
            errors += 1

    logger.info("Modules: %d registered, %d skipped, %d errors", registered, skipped, errors)
    return {"registered": registered, "skipped": skipped, "errors": errors}


def register_all_tiers(app: FastAPI) -> dict:
    """Register every module in the manifest (all tiers). Useful for testing."""
    return register_tiers(app, *ProductTier.all())
