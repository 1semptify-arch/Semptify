"""Degraded-mode operation: boot and serve when the database is unreachable.

Rationale (task-88719b3f): Neon free-tier quota exhaustion, scale-to-zero
glitches, and network partitions previously killed the app in lifespan
Stage 3 — uvicorn never bound the port, so even the DB-free /healthz
endpoint timed out and Render treated the whole service as dead. Now an
unreachable DB sets ``app.state.db_degraded``, the DB-bound setup stages
are skipped, the port still binds, and this middleware serves an honest
503 page for DB-bound paths while health probes, static assets, the
bill-platform proxy, and the stateless landing page keep working.

A throttled background re-probe clears ``app.state.db_degraded`` when the
database comes back, so the app self-heals without a redeploy.
"""

import asyncio
import logging
import time

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text

logger = logging.getLogger(__name__)

# How often, at most, the middleware re-probes the database while degraded.
PROBE_INTERVAL_SECONDS = 60.0

# Paths that need zero database access and keep working in degraded mode.
_EXACT_ALLOW = {
    "/",            # landing page wraps its facts lookup in try/except
    "/health",      # Render health check
    "/healthz",
    "/livez",
    "/api/health",
    "/readyz",      # reports "degraded" itself — that is its job
}
_PREFIX_ALLOW = (
    "/static",      # CSS/JS for the degraded page itself
    "/.well-known",
    "/favicon",
    "/robots.txt",
    "/sitemap",
    "/metrics",
    "/bill",        # reverse-proxied to BILL_UPSTREAM — pure httpx, no DB
    "/your-voice",
    "/what-the-bill-changes",
)

_next_probe_at = 0.0
_probe_in_flight = False


async def probe_database(timeout: float = 8.0) -> bool:
    """Return True when a trivial query succeeds against the app engine.

    Uses the app's own async engine (NullPool on Render — no held
    connection kept open by probing). ``wait_for`` bounds the call so a
    suspended/unreachable Postgres cannot stall boot past ``timeout``.
    """
    try:
        from app.core.database import get_engine

        async def _check() -> bool:
            async with get_engine().connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True

        return await asyncio.wait_for(_check(), timeout=timeout)
    except Exception as e:  # noqa: BLE001 — any failure means unreachable
        logger.warning("Database probe failed: %s", e)
        return False


async def _reprobe(app) -> None:
    global _probe_in_flight
    try:
        if await probe_database():
            app.state.db_degraded = False
            logger.info("Database reachable again — degraded mode cleared")
    finally:
        _probe_in_flight = False


_DEGRADED_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Semptify — temporarily limited</title>
<style>
  body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;
       background:#faf9f6;color:#222;display:flex;min-height:100vh;
       align-items:center;justify-content:center;padding:1.5rem}
  main{max-width:34rem;line-height:1.55}
  h1{font-size:1.35rem;margin:0 0 .75rem}
  a{color:#1a56db}
  .note{color:#555;font-size:.95rem;margin-top:1.25rem}
</style>
</head>
<body><main>
  <h1>Semptify is temporarily limited</h1>
  <p>Semptify is running, but its database is unreachable right now, so
     most features are paused. Nothing you stored is lost — the app picks
     back up on its own as soon as the database answers.</p>
  <p>This page refreshes itself every minute. You can also
     <a href="/">go to the home page</a>, which still works.</p>
  <p class="note">If you need help right now and can't wait, your local
     tenant hotline or legal aid office is the fastest path.</p>
</main></body></html>
"""


async def degraded_mode_dispatch(request: Request, call_next):
    """Outermost middleware: short-circuit DB-bound paths while degraded.

    Registered last in create_app() so it runs before the checkpoint,
    storage, and module-gate middleware (which would each hit the DB).
    Costs one attribute read per request when not degraded.
    """
    if not getattr(request.app.state, "db_degraded", False):
        return await call_next(request)

    path = request.url.path
    if path in _EXACT_ALLOW or path.startswith(_PREFIX_ALLOW):
        return await call_next(request)

    # Everything else is assumed DB-bound. Throttled background re-probe
    # so a recovery clears the flag without waiting for a redeploy.
    global _next_probe_at, _probe_in_flight
    now = time.monotonic()
    if now >= _next_probe_at and not _probe_in_flight:
        _next_probe_at = now + PROBE_INTERVAL_SECONDS
        _probe_in_flight = True
        asyncio.create_task(_reprobe(request.app))

    accept = request.headers.get("accept", "")
    if request.method == "GET" and "text/html" in accept:
        return HTMLResponse(_DEGRADED_HTML, status_code=503,
                            headers={"Retry-After": str(int(PROBE_INTERVAL_SECONDS))})
    return JSONResponse(
        {"status": "degraded", "detail": "database unreachable — retry shortly"},
        status_code=503,
        headers={"Retry-After": str(int(PROBE_INTERVAL_SECONDS))},
    )
