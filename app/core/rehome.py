"""
Rehome — canonical capability + artifact module.

Single source of truth for everything about the rehome recovery credential:

- capability generation / hashing / verification (spec:
  handoffs/rehome-auth-fix-spec-2026-12-09.md, Brad-approved 2026-12-09)
- the rehome.json metadata record schema (hash only — never the raw capability)
- signed short-lived confirmation tickets (login-CSRF interstitial)
- Rehome.html generation (POST form — never GET links, never fetch())
- ensure_rehome_pair(): the one writer every birth/repair/rotation path uses

Security model: Rehome.html is a bearer credential. Possession of the current
file proves vault access ("open your storage = you can recover"). The hash in
.semtify/auth/rehome.json is what the server checks; the raw capability exists
only inside Rehome.html.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from html import escape

from app.core.key_derivation import hmac_sign, hmac_verify
from app.core.user_id import parse_user_id
from app.core.vault_paths import AUTH_FOLDER, REHOME_FILE, SEMPTIFY_ROOT

logger = logging.getLogger(__name__)

REHOME_CAPABILITY_VERSION = 1
REHOME_TICKET_DOMAIN = "rehome-ticket"
REHOME_TICKET_TTL_SECONDS = 300


# ---------------------------------------------------------------------------
# Capability — generation, hashing, verification
# ---------------------------------------------------------------------------

def generate_rehome_capability() -> str:
    """256-bit URL-safe bearer capability. Exists raw only inside Rehome.html."""
    return secrets.token_urlsafe(32)


def hash_rehome_capability(capability: str) -> str:
    return hashlib.sha256(capability.encode("utf-8")).hexdigest()


def verify_rehome_capability(record: dict, capability: str) -> bool:
    """Constant-time hash comparison. Fails closed on any malformed input."""
    if not isinstance(record, dict) or not capability:
        return False
    expected = str(record.get("capability_sha256") or "")
    if not expected:
        return False
    actual = hash_rehome_capability(capability)
    return hmac.compare_digest(expected, actual)


def build_rehome_record(
    user_id: str,
    provider: str,
    capability: str,
    created_at: str,
    rotated_at: str | None = None,
) -> dict:
    """The rehome.json v1 schema — hash only, never the raw capability."""
    return {
        "version": REHOME_CAPABILITY_VERSION,
        "user_id": user_id,
        "provider": provider,
        "capability_sha256": hash_rehome_capability(capability),
        "created_at": created_at,
        "rotated_at": rotated_at,
    }


def validate_rehome_record(record: object, user_id: str, provider: str) -> bool:
    """Structural validation: supported version, matching identity, hash present."""
    if not isinstance(record, dict):
        return False
    if record.get("version") != REHOME_CAPABILITY_VERSION:
        return False
    if record.get("user_id") != user_id:
        return False
    if record.get("provider") != provider:
        return False
    expected = str(record.get("capability_sha256") or "")
    return len(expected) == 64 and all(c in "0123456789abcdef" for c in expected)


# ---------------------------------------------------------------------------
# Confirmation tickets — signed, short-lived, login-CSRF protection
# ---------------------------------------------------------------------------

def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def mint_rehome_ticket(user_id: str, provider: str, device_id: str, now: float | None = None) -> str:
    """Mint a signed 5-minute confirmation ticket.

    The ticket is not a second user secret — it exists only so the first POST
    cannot silently issue a cookie. Cookie issuance requires the second,
    deliberate same-site confirmation click.
    """
    now = time.time() if now is None else now
    payload = {
        "purpose": "rehome-confirm",
        "uid": user_id,
        "provider": provider,
        "device_id": device_id,
        "nonce": secrets.token_urlsafe(16),
        "iat": int(now),
        "exp": int(now) + REHOME_TICKET_TTL_SECONDS,
    }
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    payload_b64 = _b64url_encode(payload_json.encode("utf-8"))
    sig = hmac_sign(payload_b64, domain=REHOME_TICKET_DOMAIN)
    return f"{payload_b64}.{sig}"


def verify_rehome_ticket(ticket: str, now: float | None = None) -> dict | None:
    """Verify a confirmation ticket. Returns the payload dict or None.

    Uses the canonical hmac_verify so SECRET_KEY history/grace is honored and
    all secret mixing stays inside key_derivation.
    """
    now = time.time() if now is None else now
    if not ticket or "." not in ticket:
        return None
    payload_b64, _, sig = ticket.rpartition(".")
    if not payload_b64 or not sig:
        return None
    if not hmac_verify(payload_b64, sig, domain=REHOME_TICKET_DOMAIN):
        return None
    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("purpose") != "rehome-confirm":
        return None
    required = ("uid", "provider", "device_id", "nonce", "iat", "exp")
    if any(not payload.get(k) for k in required):
        return None
    try:
        if now >= float(payload["exp"]):
            return None
    except (TypeError, ValueError):
        return None
    return payload


# ---------------------------------------------------------------------------
# Rehome.html generation — POST form only, never GET links, never fetch()
# ---------------------------------------------------------------------------

def generate_rehome_html(user_id: str, provider: str, base_url: str, capability: str) -> str:
    """
    Generate Rehome.html — the bearer credential users click to reconnect.

    Transport rules (spec change 1):
    - capability travels ONLY in a POST form body, never in a URL
    - no fetch() — file:// origins cannot rely on it
    - no auto-submit — connecting a device is a deliberate click
    """
    _, role, _ = parse_user_id(user_id)

    provider_names = {"google_drive": "Google Drive", "dropbox": "Dropbox", "onedrive": "OneDrive"}
    provider_display = provider_names.get(provider, provider)

    base_url_esc = escape(base_url, quote=True)
    user_id_esc = escape(user_id, quote=True)
    provider_esc = escape(provider, quote=True)
    capability_esc = escape(capability, quote=True)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Semptify - Reconnect Device</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            color: #f8fafc;
            padding: 20px;
        }}
        .container {{
            background: #1e293b;
            border-radius: 20px;
            padding: 40px;
            max-width: 420px;
            width: 100%;
            text-align: center;
            box-shadow: 0 25px 50px rgba(0,0,0,0.5);
            border: 1px solid #334155;
        }}
        .logo {{ font-size: 3.5rem; margin-bottom: 15px; }}
        h1 {{ font-size: 1.8rem; margin-bottom: 8px; color: #f8fafc; }}
        .subtitle {{ color: #94a3b8; margin-bottom: 25px; font-size: 0.95rem; }}
        .info-box {{
            background: #334155;
            border-radius: 12px;
            padding: 20px;
            margin-bottom: 25px;
            text-align: left;
        }}
        .info-row {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 10px 0;
            border-bottom: 1px solid #475569;
        }}
        .info-row:last-child {{ border-bottom: none; }}
        .info-label {{ color: #94a3b8; font-size: 0.9rem; }}
        .info-value {{ font-weight: 600; }}
        .btn {{
            width: 100%;
            padding: 16px 30px;
            font-size: 1.1rem;
            font-weight: 600;
            border: none;
            border-radius: 12px;
            cursor: pointer;
            background: linear-gradient(135deg, #3b82f6, #8b5cf6);
            color: white;
            transition: all 0.2s;
        }}
        .btn:hover {{
            transform: translateY(-2px);
            box-shadow: 0 10px 30px rgba(59,130,246,0.4);
        }}
        .security-note {{
            margin-top: 20px;
            padding: 12px;
            background: rgba(16,185,129,0.1);
            border-radius: 8px;
            font-size: 0.8rem;
            color: #10b981;
            text-align: left;
        }}
        .security-note strong {{ display: block; margin-bottom: 4px; }}
        .cred-note {{
            margin-top: 12px;
            padding: 12px;
            background: rgba(245,158,11,0.1);
            border-radius: 8px;
            font-size: 0.8rem;
            color: #f59e0b;
            text-align: left;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="logo">&#127968;</div>
        <h1>Welcome Back</h1>
        <p class="subtitle">Reconnect this device to your Semptify account</p>

        <div class="info-box">
            <div class="info-row">
                <span class="info-label">Storage Provider</span>
                <span class="info-value">{escape(provider_display)}</span>
            </div>
            <div class="info-row">
                <span class="info-label">Account Type</span>
                <span class="info-value" style="text-transform: capitalize;">{escape(role or "User")}</span>
            </div>
        </div>

        <form method="post" action="{base_url_esc}/storage/rehome">
            <input type="hidden" name="user_id" value="{user_id_esc}">
            <input type="hidden" name="provider" value="{provider_esc}">
            <input type="hidden" name="rehome_capability" value="{capability_esc}">
            <button type="submit" class="btn">Connect This Device</button>
        </form>

        <div class="security-note">
            <strong>Secure Connection</strong>
            Your data stays encrypted in your {escape(provider_display)}.
            Semptify never stores your files on external servers.
        </div>

        <div class="cred-note">
            <strong>Keep this file private</strong>
            This file can reconnect this account. Do not share it or move it
            outside your storage vault.
        </div>
    </div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Pair writer — the ONE way rehome.json + Rehome.html are ever written
# ---------------------------------------------------------------------------

async def ensure_rehome_pair(
    storage,
    user_id: str,
    provider: str,
    base_url: str,
    force_rotate: bool = False,
) -> dict:
    """Validate or write the rehome artifact pair. The only canonical writer.

    Pair:
      1. .semptify/auth/rehome.json — hash metadata (REHOME_FILE)
      2. Semptify5.0/Rehome.html — bearer credential

    Idempotency: a valid existing pair is preserved unless force_rotate=True.
    Missing/malformed/mismatched pieces cause a fresh pair to be written.
    Rotation always writes a fresh capability — old Rehome.html copies die.

    Returns {"status": "preserved"|"written"|"rotated", "capability": str|None}
    The raw capability is returned ONLY when a new pair was written (callers
    must never log it).
    """
    from app.core.utc import utc_now

    existing_record = None
    if not force_rotate:
        try:
            raw = await storage.download_file(REHOME_FILE)
            existing_record = json.loads(raw.decode("utf-8"))
        except Exception:
            existing_record = None

    html_exists = False
    if not force_rotate:
        try:
            html_exists = bool(await storage.file_exists(f"{SEMPTIFY_ROOT}/Rehome.html"))
        except Exception:
            html_exists = False

    if (
        existing_record is not None
        and html_exists
        and validate_rehome_record(existing_record, user_id, provider)
    ):
        return {"status": "preserved", "capability": None}

    capability = generate_rehome_capability()
    now = utc_now().isoformat()
    created_at = now
    if existing_record is not None and isinstance(existing_record, dict):
        created_at = str(existing_record.get("created_at") or now)

    record = build_rehome_record(
        user_id=user_id,
        provider=provider,
        capability=capability,
        created_at=created_at,
        rotated_at=now if force_rotate or existing_record is not None else None,
    )

    # Order matters: hash record first, then the credential that depends on it.
    await storage.upload_file(
        file_content=json.dumps(record, indent=2).encode("utf-8"),
        destination_path=AUTH_FOLDER,
        filename="rehome.json",
        mime_type="application/json",
    )
    html = generate_rehome_html(user_id, provider, base_url, capability)
    await storage.upload_file(
        file_content=html.encode("utf-8"),
        destination_path=SEMPTIFY_ROOT,
        filename="Rehome.html",
        mime_type="text/html",
    )

    status = "rotated" if (force_rotate or existing_record is not None) else "written"
    return {"status": status, "capability": capability}
