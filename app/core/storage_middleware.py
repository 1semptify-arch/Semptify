"""
Semptify 5.0 - Storage Requirement Middleware

SECURITY POLICY:
Every user MUST have their own cloud storage connected.
System users and demo users are NEVER allowed to access the application.

This middleware enforces storage connection for all protected pages.
"""

import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import Match

from app.core.navigation import navigation
from app.core.ssot_guard import ssot_redirect
from app.core.user_id import COOKIE_USER_ID, parse_user_id

logger = logging.getLogger("semptify.security")

# Redirect loop tracking cookie name
REDIRECT_LOOP_COOKIE = "semptify_redirect_loop_count"
MAX_REDIRECT_LOOPS = 3


# Pages that don't require storage (public/auth pages)
PUBLIC_PATHS: set[str] = {
    # Root and static assets
    "/",
    "/favicon.ico",
    # Health & monitoring
    "/health",
    "/healthz",
    "/livez",
    "/readyz",
    "/api/health",
    "/metrics",
    "/api/version",
    "/api/core/status",
    "/status",  # Independent status page (Master Handoff Task 4)
    "/risc/google/webhook",  # Google Cross-Account Protection — no cookie
    # Preamble — single entry point, must always be reachable (no storage required)
    "/preamble",
    # Onboarding & special pages — all sub-routes must be public
    # (user has no cookie yet during onboarding)
    "/onboarding",
    "/onboarding/",
    "/onboarding/start",  # Smart entry point — new users have no cookie yet
    "/onboarding/max-redirects",
    "/onboarding/max-redirects/",
    "/onboarding/select-role.html",
    "/onboarding/role-select",
    "/onboarding/providers",
    "/onboarding/connect",
    "/onboarding/activate",
    "/onboarding/verify-vault",
    "/onboarding/status",
    "/onboarding/ssot-navigation",  # SSOT API for static file navigation
    # Storage/Auth flow (must be public to connect)
    "/storage",
    "/storage/",
    "/storage/providers",
    "/storage/auth",
    "/storage/callback",
    "/storage/logout",
    "/storage/logout-reset",
    "/storage/rehome",
    # Public policy pages (privacy, terms, disclaimer, contact, feedback)
    "/public",
    "/public/",
    # Admin login (must be public to authenticate)
    "/admin/login",
    "/admin/logout",
    "/admin/api/login-step1",
    "/admin/api/login-step2",
    # Admin pages self-guard via elevation cookie — same pattern as /admin/api/
    "/admin/public-voice",
    "/admin/public-voice.html",
    # Welcome/setup pages
    "/welcome.html",
    "/storage_setup.html",
    "/setup_wizard.html",
    "/setup",
    "/index.html",
    "/index-simple.html",
    "/activate-vault",
    # API docs — Swagger UI, ReDoc, and the OpenAPI spec itself are public.
    # The schema is filtered to public endpoints only (see create_app()).
    "/docs",
    "/redoc",
    "/openapi.json",
    "/api/docs",
    "/api/redoc",
    "/api/openapi.json",
    "/api/docs/oauth2-redirect",
    # GUI Navigation Hub
    "/gui",
    # Auto Mode Features
    "/auto-mode",
    "/auto-analysis",
    # Core navigation pages (public landing pages)
    "/home",
    "/library",
    "/law-library",
    "/office",
    "/tools",
    "/help",
    # Public resource directory — crisis/legal-aid/community listings must stay
    # reachable before storage connection, matching the public /api/resources read API.
    "/tenant/resources",
    "/tenant/resources/",
    # Tenant portal hub pages — auth handled by _guard_role_page, not middleware
    # Middleware redirect here causes ERR_TOO_MANY_REDIRECTS loop
    "/tenant/home",
    "/tenant/home/",
    "/tenant/start",
    "/tenant/start/",
    "/tenant/get-help",
    "/tenant/get-help/",
    "/tenant/timeline",
    "/tenant/timeline/",
    "/tenant/library",
    "/tenant/library/",
    # Public website sub-pages (semptify.org guest portal)
    "/portal",
    "/about",
    "/services",
    "/advocacy",
    "/legal-research",
    "/complaints",
    "/donate",
    "/developers",
    "/contact",
    "/privacy",
    "/terms",
    # Situation guides — ungated "what happened?" entry pages
    "/guide",
    # Eviction defense — read-only reference toolkit (page + stateless lookups;
    # user-data endpoints under /from-documents/, /analyze, /quick-status stay gated)
    "/eviction-defense",
    "/api/eviction-defense/forms",
    "/api/eviction-defense/motions",
    "/api/eviction-defense/procedures",
    "/api/eviction-defense/counterclaims",
    "/api/eviction-defense/statistics",
    "/api/eviction-defense/defenses",
    "/api/eviction-defense/calculate-deadlines",
    # Public landing facts and cron endpoints
    "/api/landing/facts",
    "/api/data-freshness/cron/verify-landing-claims",
    "/api/data-freshness/cron/daily-refresh",
    "/api/data-freshness/cron/hourly-deadlines",
    # Public forms — anonymous submissions + public lists (public_forms router,
    # explicitly designed "public, no auth": voice board, tool requests,
    # contact, feedback, anonymous stories, tenant autofill)
    "/api/feedback",
    "/api/tool-request",
    "/api/tool-requests",
    "/api/voice-post",
    "/api/voice-posts",
    "/api/contact",
    "/api/tenant/autofill",
    "/api/story",
    "/api/stories",
    # Resource directory — public list endpoint (detail routes covered by prefix)
    "/api/resources",
    # SEO files
    "/robots.txt",
    "/sitemap.xml",
    # Static assets
    "/static",
    "/css",
    "/js",
    "/build",
}

# Path prefixes that are always public
PUBLIC_PREFIXES = (
    "/storage/",
    "/static/",  # All static files are public (HTML, CSS, JS)
    "/public/",  # Policy pages: privacy, terms, disclaimer, contact, feedback
    "/gui/",  # GUI nav shell sub-paths (home, record, know, act) — public like /gui
    "/guide/",  # Situation guides — all slugs public
    "/api/eviction-defense/forms/",  # Reference-detail lookups (e.g. /forms/{id})
    "/api/eviction-defense/motions/",
    "/api/eviction-defense/procedures/",
    "/api/eviction-defense/counterclaims/",
    "/api/eviction-defense/case-checklist/",
    "/onboarding/",  # All onboarding sub-routes public — new users have no cookie yet
    "/onboarding-assets/",  # Onboarding static files
    "/api/law-library/",  # Law library — public education content (page is already public)
    "/api/portal/",  # Portal services catalog — public, no auth (semptify.org guest portal)
    "/toolbox/",  # Toolbox entry detail pages — same honest status data the public
    # list page and /api/portal/toolbox/{id} JSON already expose
    "/api/resources/",  # Resource directory — public read endpoints
    "/api/voice-posts/",  # Voice board — POST .../{id}/flag anonymous report control
    "/api/i18n/",  # i18n — public locale read/set endpoints
    "/admin/api/",  # Admin API endpoints — auth checked by route (elevation/capability)
    "/debug/",  # TEMPORARY: diagnostic endpoints (gated to SECURITY_MODE=open in routes)
    "/.well-known/",  # Domain verification files (Microsoft, Google, etc.)
    "/r/",  # Case-share reviewer pages — anonymous token-gated (the share token is the credential)
    "/api/legal-share/r/",  # Case-share reviewer API — token-gated, no Semptify identity
)


def is_public_path(path: str) -> bool:
    """Check if path is public (doesn't require storage)."""
    # Exact match
    if path in PUBLIC_PATHS:
        return True

    # Prefix match
    for prefix in PUBLIC_PREFIXES:
        if path.startswith(prefix):
            return True

    # Portal registry is the SSOT for public pages — registered pages
    # must never hit the storage gate.
    from app.core.checkpoint_middleware import _portal_public_paths

    if _portal_public_paths() and path.rstrip("/") in _portal_public_paths():
        return True

    # Static assets (by extension)
    if path.endswith((".css", ".js", ".png", ".jpg", ".ico", ".svg", ".woff", ".woff2")):
        return True

    # Root-level static HTML pages — auth is enforced client-side via JS.
    # These pages redirect to onboarding themselves when no valid cookie exists.
    return bool(path.endswith(".html"))


def is_valid_storage_user(user_id: str) -> bool:
    """
    Validate user ID represents a real user with storage connected.

    SECURITY: First verifies the HMAC signature to reject tampered cookies.
    Then validates the raw user_id format (provider + role + unique).

    Valid format (before signing): <provider><role><8-char-random>
    Example: GU7x9kM2pQ = Google + User + 7x9kM2pQ
    """
    if not user_id:
        return False

    # Verify HMAC signature — strips it and returns raw user_id, or None if tampered
    from app.core.cookie_auth import verify_user_id

    raw = verify_user_id(user_id)
    if raw is None:
        return False
    user_id = raw

    # Block known system/demo patterns
    invalid_patterns = [
        "open-mode",
        "system",
        "test",
        "demo",
        "guest",
        "admin-",
        "su_",
        "SU_",
    ]

    user_lower = user_id.lower()
    for pattern in invalid_patterns:
        if pattern.lower() in user_lower:
            return False

    # Must be at least 10 chars
    if len(str(user_id)) < 10:
        return False

    # Validate structure using parser
    provider, role, unique = parse_user_id(user_id)

    # Must have valid provider and role
    if not provider or not role or not unique:
        return False

    # Unique part must be at least 6 chars
    return not len(str(unique)) < 6


def _dependant_uses_require_admin(dependant, require_admin_dependency) -> bool:
    """Return True when a FastAPI dependant tree contains the canonical admin dependency.

    Router-level dependencies, decorator dependencies, and parameter dependencies are
    all represented in the dependant tree. The walk is exact-object matching: role-based
    admin helpers with the same name elsewhere in the codebase do not qualify.
    """
    pending = [dependant]
    seen: set[int] = set()

    while pending:
        current = pending.pop()
        if current is None:
            continue
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)

        if getattr(current, "call", None) is require_admin_dependency:
            return True
        pending.extend(getattr(current, "dependencies", ()) or ())

    return False


def _iter_route_candidates(routes):
    """Yield concrete route candidates, seeing through FastAPI >=0.141 lazy routers."""
    for route in routes:
        effective_contexts = getattr(route, "effective_route_contexts", None)
        if effective_contexts is not None:
            yield from effective_contexts()
        else:
            yield route


def _is_admin_ops_route_request(request: Request) -> bool:
    """Whether this request carries an admin credential for a route that declares require_admin.

    Middleware runs before routing and therefore before route dependencies. Admin ops
    endpoints are deliberately outside the storage-account identity system, but mixed
    routers (for example /api/registry) must never be exempted by prefix. The safe
    boundary is the route's own declared dependency graph: step aside only when an
    admin credential is present AND the fully matched route positively declares
    app.core.security.require_admin. Any resolution failure returns False (fail closed),
    leaving the normal storage gate in force; require_admin still performs the actual
    authentication and authorization inside the route.
    """
    try:
        from app.core.security import get_admin_token_from_request, require_admin
    except Exception:
        logger.warning("Unable to resolve canonical admin auth dependency", exc_info=True)
        return False

    if not get_admin_token_from_request(request):
        return False

    app = request.scope.get("app")
    routes = getattr(app, "routes", ())
    try:
        for candidate in _iter_route_candidates(routes):
            matches = getattr(candidate, "matches", None)
            if matches is None:
                continue
            match, _child_scope = matches(request.scope)
            if match == Match.FULL:
                return _dependant_uses_require_admin(
                    getattr(candidate, "dependant", None),
                    require_admin,
                )
    except Exception:
        logger.warning("Admin ops route resolution failed; keeping storage gate closed", exc_info=True)

    return False


class StorageRequirementMiddleware(BaseHTTPMiddleware):
    """
    Middleware that enforces storage connection requirement.

    SECURITY POLICY:
    - All protected pages require a valid user with storage
    - System/demo users are blocked
    - Unauthenticated users are redirected to storage providers

    This ensures nobody can use the app without their own cloud storage.
    """

    def __init__(self, app, enforce: bool = True):
        """
        Initialize middleware.

        Args:
            app: FastAPI application
            enforce: If False, only logs warnings (for debugging)
        """
        super().__init__(app)
        self.enforce = enforce

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Public paths don't need storage
        if is_public_path(path):
            return await call_next(request)

        # Independently authenticated admin ops routes don't need tenant storage.
        # This is route-metadata exact, not a prefix exemption: mixed routers stay gated.
        if _is_admin_ops_route_request(request):
            return await call_next(request)

        # Get user ID from cookie — pass the signed cookie directly.
        # is_valid_storage_user() calls verify_user_id() internally.
        # NOTE: request.cookies may return Cookie objects, convert to string
        _raw_cookie = request.cookies.get(COOKIE_USER_ID)
        user_id = str(_raw_cookie) if _raw_cookie is not None else None

        # Check if valid storage user format
        if not is_valid_storage_user(user_id):
            # Log the issue
            if user_id:
                logger.warning(
                    "🚫 Invalid/system user blocked: user_id=%s path=%s",
                    user_id[:4] + "***" if user_id else "None",
                    path,
                )
            else:
                logger.debug("No user cookie, redirecting to storage: path=%s", path)

            if not self.enforce:
                # Debug mode - just log and continue
                return await call_next(request)

            # For API calls, return JSON error
            if path.startswith("/api/"):
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": "storage_required",
                        "message": "We're setting up your storage. You'll be ready to continue in just a moment.",
                        "action": "redirect",
                        "redirect_url": navigation.get_onboarding_start(),
                    },
                )

            # For HTML pages, route through onboarding (role selection first) - SSOT
            return ssot_redirect(navigation.get_onboarding_start(), context="storage_middleware no cookie")

        # Extract raw user_id for database operations
        from app.core.cookie_auth import verify_user_id

        raw_user_id = verify_user_id(user_id)
        if not raw_user_id:
            raw_user_id = user_id  # fallback

        # ── Ice-cube token model (implemented) ───────────────────────────────
        # Flow (delegated to app.core.auto_refresh):
        #   1. Have token in memory (ice cube)? Use it — no DB, no provider call.
        #   2. No token / melted? Load refresh_token from DB (our freezer) and
        #      knock on provider door directly (their freezer) to get a new token.
        #   3. Provider says 401? THEN and ONLY THEN redirect to reconnect.
        #
        # The provider (Google/Dropbox/OneDrive) is the real bouncer — we let
        # them decide, not our own stale DB copy. The DB only stores the
        # refresh_token so we can ask the provider for a new access_token.
        #
        # See: app.core.auto_refresh.ensure_valid_token()
        # Tracking: ICE-CUBE-TOKEN-001 (resolved)
        # ─────────────────────────────────────────────────────────────────────
        if self.enforce:
            from app.core.auto_refresh import get_valid_token_or_redirect
            from app.core.database import get_session_factory

            factory = get_session_factory()
            async with factory() as refresh_db:
                token, reconnect_url, status = await get_valid_token_or_redirect(raw_user_id, return_to=path, db=refresh_db)

                if reconnect_url:
                    if path.startswith("/api/"):
                        # Calm, plain language — the user's stored connection is
                        # no longer usable (expired, corrupt, or missing). Route
                        # them to reconnect instead of a dead-end 401.
                        if status == "token_corrupt":
                            message = (
                                "Your stored storage connection can't be read. "
                                "Reconnecting will restore access. Your documents are safe."
                            )
                            error_code = "reconnect_required"
                        else:
                            message = (
                                "Your storage connection needs to be refreshed. "
                                "Reconnecting will restore access. Your documents are safe."
                            )
                            error_code = "reconnect_required"
                        return JSONResponse(
                            status_code=401,
                            content={
                                "error": error_code,
                                "message": message,
                                "action": "redirect",
                                "redirect_url": reconnect_url,
                            },
                        )
                    return ssot_redirect(reconnect_url, context="storage_middleware reconnect")

                logger.debug("ICE-CUBE-TOKEN-001: token valid for user %s***", raw_user_id[:6])
        # ── END ice-cube token model ─────────────────────────────────────────

        # Valid user — check onboarding gate state via the canonical single reader.
        # All gate decisions flow through get_onboarding_state(); nothing else reads
        # User.completed_groups directly for enforcement in this middleware.
        if self.enforce:
            try:
                from app.core.database import get_session_factory
                from app.core.onboarding_state import get_onboarding_state

                _factory = get_session_factory()
                async with _factory() as _db:
                    ob_state = await get_onboarding_state(raw_user_id, _db)

                # ── Stale cookie: valid format but no DB row ──────────────────
                # get_onboarding_state returns all-False when user not found.
                # Distinguish "not found" from "found but incomplete" by checking
                # whether the storage gate was set — if everything is False AND
                # the user ID looks valid, treat as stale.
                if not ob_state.storage_connected and not ob_state.vault_initialized:
                    # Re-query just to detect "no row" vs "row exists, gates empty"
                    from sqlalchemy import select as _select

                    from app.models.models import User as _User

                    _stale_factory = get_session_factory()
                    async with _stale_factory() as _check_db:
                        _exists = await _check_db.execute(_select(_User.id).where(_User.id == raw_user_id))
                        _row = _exists.scalar_one_or_none()

                    if _row is None:
                        logger.warning(
                            "User ID %s valid format but no DB record — clearing stale cookie",
                            raw_user_id[:4] + "***",
                        )
                        if path.startswith("/api/"):
                            return JSONResponse(
                                status_code=401,
                                content={
                                    "error": "storage_required",
                                    "message": "Session expired. Please reconnect your storage.",
                                    "action": "redirect",
                                    "redirect_url": "/storage/logout-reset",
                                },
                            )
                        logout_reset_stage = navigation.get_stage("logout_reset")
                        logout_reset_path = logout_reset_stage.path if logout_reset_stage else "/storage/logout-reset"
                        return ssot_redirect(logout_reset_path, context="storage_middleware session expired")

                # ── Onboarding incomplete ─────────────────────────────────────
                if not ob_state.is_fully_onboarded:
                    # Role-home pass-through: the user's own home page hosts
                    # the setup flow (install → verify → test upload). It must
                    # stay reachable between START and FINALE or the user can
                    # never finish setup. Cookie + token checks already ran
                    # above, so the page is still auth-protected — it is just
                    # not FINALE-gated. Compare on normalized paths so a
                    # trailing slash doesn't reintroduce a redirect loop.
                    _home = ob_state.home_path
                    if path.rstrip("/") == _home.rstrip("/"):
                        return await call_next(request)

                    _loop_raw = request.cookies.get(REDIRECT_LOOP_COOKIE, "0")
                    loop_count_str = str(_loop_raw) if _loop_raw is not None else "0"
                    try:
                        loop_count = int(loop_count_str)
                    except ValueError:
                        loop_count = 0

                    if loop_count >= MAX_REDIRECT_LOOPS:
                        if path.startswith("/api/"):
                            return JSONResponse(
                                status_code=401,
                                content={
                                    "error": "redirect_loop_max",
                                    "message": "Too many redirect attempts. Please review setup instructions.",
                                    "action": "redirect",
                                    "redirect_url": "/onboarding/max-redirects",
                                },
                            )
                        max_redirects_stage = navigation.get_stage("max_redirects")
                        max_redirects_path = (
                            max_redirects_stage.path if max_redirects_stage else "/onboarding/max-redirects"
                        )
                        response = ssot_redirect(max_redirects_path, context="storage_middleware redirect loop max")
                        response.delete_cookie(REDIRECT_LOOP_COOKIE)
                        return response

                    loop_count += 1

                    # Send user to the exact next required step — no START
                    # gate → provider selection; anything else incomplete →
                    # their role home, where the setup flow now lives.
                    next_path = ob_state.next_required_path
                    if next_path is None:
                        onboarding_start_stage = navigation.get_stage("onboarding_start")
                        next_path = onboarding_start_stage.path if onboarding_start_stage else "/onboarding/start"

                    if path.startswith("/api/"):
                        return JSONResponse(
                            status_code=401,
                            content={
                                "error": "onboarding_incomplete",
                                "message": "Please complete onboarding to continue",
                                "action": "redirect",
                                "redirect_url": next_path,
                            },
                        )

                    response = ssot_redirect(next_path, context="storage_middleware incomplete onboarding")
                    response.set_cookie(
                        key=REDIRECT_LOOP_COOKIE,
                        value=str(loop_count),
                        max_age=3600,
                        httponly=True,
                        samesite="lax",
                    )
                    return response

            except Exception:
                # DB unavailable — degrade gracefully, format validation passed above.
                logger.warning("DB unavailable during redirect loop check", exc_info=True)

        return await call_next(request)
