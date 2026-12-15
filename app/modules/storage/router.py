"""
Semptify 5.0 - Storage OAuth Router (Simplified)

Simple flow:
1. User visits site ▸ check for HMAC-signed semptify_uid cookie
2. If cookie verifies ▸ parse raw user ID ▸ know provider + role
3. Redirect to provider OAuth ▸ get token ▸ find encrypted token in storage
4. Decrypt ▸ user authenticated ▸ load UI based on role

User ID format: <provider><role><random>
Example: GT7x9kM2pQ = Google + Tenant + unique

Migrated from app/routers/storage.py into the storage SDK module.
All imports remain absolute since storage is a CORE module that depends
on shared infrastructure (database, security, navigation, user_id, etc.).
"""

import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from html import escape
from html import escape as html_escape
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from app.core.utc import utc_now

try:
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert as postgresql_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from sqlalchemy.ext.asyncio import AsyncSession

    SQLALCHEMY_AVAILABLE = True
except ImportError:
    AsyncSession = object
    postgresql_insert = None
    select = None
    sqlite_insert = None
    SQLALCHEMY_AVAILABLE = False

from app.core.config import get_settings
from app.core.cookie_auth import set_auth_cookie, verify_user_id
from app.core.database import get_db
from app.core.id_gen import make_id
from app.core.key_derivation import current_key_version, decrypt_value, encrypt_value
from app.core.log_redaction import safe_exception_log_details
from app.core.navigation import navigation
from app.core.security import (
    invalidate_function_access_tokens,
    issue_function_access_token,
    verify_function_access_token,
)
from app.core.ssot_guard import ssot_redirect
from app.core.stateless_oauth import StatelessOAuthManager
from app.core.storage_middleware import is_valid_storage_user
from app.core.user_id import (
    COOKIE_USER_ID,
    generate_user_id,
    get_provider_from_user_id,
    get_role_from_user_id,
    parse_user_id,
)
from app.core.workflow_engine import route_user as _route_user
from app.models.models import OAuthState, Session as SessionModel, StorageConfig, User

router = APIRouter(prefix="/storage", tags=["storage"])
logger = logging.getLogger(__name__)


def _verified_cookie_user_id(cookie_value: str | None) -> str | None:
    """Return the raw user_id from a valid signed cookie, or None."""
    raw_user_id = verify_user_id(cookie_value)
    if not raw_user_id:
        return None

    provider, role, unique_part = parse_user_id(raw_user_id)
    if not provider or not role or not unique_part or len(unique_part) < 6:
        logger.warning("storage auth: signed cookie failed user_id structure validation")
        return None

    return raw_user_id


def _get_settings():
    """Lazy settings getter to avoid import-time validation issues."""
    return get_settings()


def _safe_return_to_path(return_to: str | None) -> str | None:
    """Return only same-site application paths for post-reconnect landing."""
    if not return_to:
        return None
    if not return_to.startswith("/") or return_to.startswith("//"):
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in return_to):
        return None
    return return_to


def _oauth_error_url(provider: str, message: str, return_to: str | None = None) -> str:
    """Build the reconnect-picker error URL without dropping return context."""
    providers_stage = navigation.get_stage("providers")
    providers_path = providers_stage.path if providers_stage else "/storage/providers"
    params = {
        "error": "oauth_callback_failed",
        "provider": provider,
        "message": message,
    }
    safe_return_to = _safe_return_to_path(return_to)
    if safe_return_to:
        params["return_to"] = safe_return_to
    return providers_path + "?" + urlencode(params)


# ============================================================================
# OAuth Configuration
# ============================================================================

OAUTH_CONFIGS = {
    "google_drive": {
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "userinfo_url": "https://www.googleapis.com/oauth2/v2/userinfo",
        "scopes": [
            "https://www.googleapis.com/auth/drive.file",
            "https://www.googleapis.com/auth/userinfo.email",
        ],
    },
    "dropbox": {
        "auth_url": "https://www.dropbox.com/oauth2/authorize",
        "token_url": "https://api.dropboxapi.com/oauth2/token",
        "userinfo_url": "https://api.dropboxapi.com/2/users/get_current_account",
        "scopes": [],
    },
    "onedrive": {
        "auth_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "userinfo_url": "https://graph.microsoft.com/v1.0/me",
        "scopes": ["Files.ReadWrite.AppFolder", "User.Read", "offline_access"],
    },
}

OAUTH_STATE_TIMEOUT_MINUTES = 15  # OAuth state TTL in minutes

# ROLE REVIVAL (Brad, 2026-11-19 — task-b02e2f89): professional roles return
# alongside tenant. /storage/connect?role= may mint tenant, advocate, or legal
# — the client-facing professional roles that G7 workspaces and ADVOCACY
# relationships need. 'admin' is deliberately NOT mintable through OAuth: it
# is ops-level access, minted server-side only (never via a URL parameter).
MINTABLE_ROLES = {"tenant", "user", "advocate", "legal"}

OAUTH_INITIATION_ERROR_MESSAGE = "Storage connection could not be started. Please try again."
OAUTH_CALLBACK_ERROR_MESSAGE = "Storage connection failed. Please try connecting again."
OAUTH_CALLBACK_TOKEN_EXCHANGE_MESSAGE = "The storage provider could not complete the connection. Please try again."
OAUTH_CALLBACK_IDENTITY_MESSAGE = "The storage account could not be verified. Please try again."
_OAUTH_CALLBACK_TRUSTED_BAD_REQUEST_MESSAGES = frozenset(
    {
        "Invalid or expired state. Please try connecting your storage again.",
        "Session expired. Please try connecting your storage again.",
    }
)
_PROVIDER_ERROR_MESSAGES_BY_CODE = {
    "oauth_initiation_failed": frozenset({OAUTH_INITIATION_ERROR_MESSAGE}),
    "oauth_callback_failed": frozenset(
        {
            OAUTH_CALLBACK_ERROR_MESSAGE,
            OAUTH_CALLBACK_TOKEN_EXCHANGE_MESSAGE,
            OAUTH_CALLBACK_IDENTITY_MESSAGE,
        }
        | _OAUTH_CALLBACK_TRUSTED_BAD_REQUEST_MESSAGES
    ),
}


def _oauth_provider_label(provider: str) -> str:
    """Return a finite provider label safe to reflect in an error redirect."""
    return provider if provider in OAUTH_CONFIGS else "unknown"


def _sanitize_provider_error_info(error_info: dict | None) -> dict[str, str] | None:
    """Reduce provider-page error details to finite values safe to render or log."""
    if not error_info:
        return None

    raw_code = error_info.get("code")
    code = raw_code if isinstance(raw_code, str) and raw_code in _PROVIDER_ERROR_MESSAGES_BY_CODE else "unknown"

    raw_message = error_info.get("message")
    allowed_messages = _PROVIDER_ERROR_MESSAGES_BY_CODE.get(code, frozenset())
    if isinstance(raw_message, str) and raw_message in allowed_messages:
        message = raw_message
    elif code == "oauth_initiation_failed":
        message = OAUTH_INITIATION_ERROR_MESSAGE
    else:
        message = OAUTH_CALLBACK_ERROR_MESSAGE

    raw_provider = error_info.get("provider")
    provider = _oauth_provider_label(raw_provider) if isinstance(raw_provider, str) else "unknown"

    return {"code": code, "message": message, "provider": provider}


def _oauth_error_redirect_response(provider: str, error_code: str, message: str) -> HTMLResponse:
    """Return the browser redirect contract for OAuth flow failures.

    Only stable error codes, finite provider labels, and trusted/static messages
    are placed in the URL. ``json.dumps`` keeps the target safely quoted in the
    JavaScript redirect without reflecting attacker-controlled characters.
    """
    providers_path = navigation.get_stage("providers").path
    error_url = (
        providers_path
        + "?"
        + urlencode(
            {
                "error": error_code,
                "provider": _oauth_provider_label(provider),
                "message": message,
            }
        )
    )
    js_target = json.dumps(error_url)
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>Redirecting...</title>
    </head>
    <body>
        <script>
            if (window.top !== window.self) {{
                window.top.location.href = {js_target};
            }} else {{
                window.location.href = {js_target};
            }}
        </script>
        <p>Redirecting...</p>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)


def _oauth_callback_public_message(exc: HTTPException) -> str:
    """Map callback HTTPException details to finite user-safe messages."""
    detail = exc.detail
    if not isinstance(detail, dict):
        return OAUTH_CALLBACK_ERROR_MESSAGE

    error_code = detail.get("error")
    detail_message = detail.get("message")
    if error_code == "bad_request" and detail_message in _OAUTH_CALLBACK_TRUSTED_BAD_REQUEST_MESSAGES:
        return str(detail_message)
    if error_code == "token_exchange_failed":
        return OAUTH_CALLBACK_TOKEN_EXCHANGE_MESSAGE
    if error_code in {"oauth_identity_failed", "oauth_identity_missing_subject"}:
        return OAUTH_CALLBACK_IDENTITY_MESSAGE
    return OAUTH_CALLBACK_ERROR_MESSAGE


# ============================================================================
# Session Status Endpoint - For Returning User Auto-Reconnect (SSOT)
# ============================================================================


class SessionStatusResponse(BaseModel):
    """Session status for returning user auto-reconnect flow."""

    has_session: bool
    is_valid: bool
    user_id: str | None = None
    role: str | None = None
    provider: str | None = None
    has_storage: bool = False


@router.get("/session/status", response_model=SessionStatusResponse)
async def get_session_status(
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
) -> SessionStatusResponse:
    """
    Check storage session status for returning users.

    Returns role and provider from the verified storage identity cookie so
    frontend can auto-redirect to OAuth without asking the user to choose
    a provider again.
    """
    if not semptify_uid:
        return SessionStatusResponse(has_session=False, is_valid=False)

    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        return SessionStatusResponse(has_session=True, is_valid=False)

    session = await get_valid_session(db, user_id, auto_refresh=False)
    if not session or not session.get("access_token"):
        return SessionStatusResponse(has_session=True, is_valid=False, user_id=user_id)

    storage_config = await db.execute(select(StorageConfig).where(StorageConfig.user_id == user_id))
    has_storage = storage_config.scalar_one_or_none() is not None
    if not has_storage:
        return SessionStatusResponse(has_session=True, is_valid=False, user_id=user_id)

    return SessionStatusResponse(
        has_session=True,
        is_valid=True,
        user_id=user_id,
        role=get_role_from_user_id(user_id),
        provider=get_provider_from_user_id(user_id),
        has_storage=has_storage,
    )


async def _cleanup_expired_states(db: AsyncSession) -> None:
    """Remove expired OAuth states from the database."""
    from sqlalchemy import delete as sa_delete

    result = await db.execute(sa_delete(OAuthState).where(OAuthState.expires_at < utc_now()))
    if result.rowcount:
        logger.info(f"○ Cleaned up {result.rowcount} expired OAuth states")

    await db.commit()


# Token expiry buffer (refresh 5 minutes before actual expiry)
TOKEN_EXPIRY_BUFFER = timedelta(minutes=5)


# ============================================================================
# Token Validation & Refresh
# ============================================================================


async def validate_token_with_provider(provider: str, access_token: str) -> bool:
    """
    Validate token by making a test API call to the provider.
    Returns True if token is valid, False otherwise.
    """
    import os

    # Skip validation in test mode - mock tokens are always valid
    if os.environ.get("TESTING") == "true":
        return True

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            if provider == "google_drive":
                # Check token info endpoint
                response = await client.get(
                    "https://www.googleapis.com/oauth2/v1/tokeninfo", params={"access_token": access_token}
                )
                return response.status_code == 200

            elif provider == "dropbox":
                # Check current account endpoint
                response = await client.post(
                    "https://api.dropboxapi.com/2/users/get_current_account",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                return response.status_code == 200

            elif provider == "onedrive":
                # Check user profile endpoint
                response = await client.get(
                    "https://graph.microsoft.com/v1.0/me", headers={"Authorization": f"Bearer {access_token}"}
                )
                return response.status_code == 200

            return False
    except Exception:
        return False


async def refresh_access_token(
    db: AsyncSession,
    user_id: str,
    provider: str,
    refresh_token: str,
) -> dict | None:
    """
    Refresh access token using the refresh token.
    Returns new token data if successful, None otherwise.
    """
    if not refresh_token:
        return None

    config = OAUTH_CONFIGS.get(provider)
    if not config:
        return None

    try:
        # Short timeout: token refresh should be fast. A long timeout risks blowing
        # the request timeout when the provider is unreachable, leaving the user
        # staring at a 504 instead of a calm "reconnect" prompt.
        async with httpx.AsyncClient(timeout=5.0) as client:
            if provider == "google_drive":
                response = await client.post(
                    config["token_url"],
                    data={
                        "client_id": _get_settings().google_drive_client_id,
                        "client_secret": _get_settings().google_drive_client_secret,
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                    },
                )

            elif provider == "dropbox":
                # Dropbox uses long-lived tokens, but let's handle refresh anyway
                response = await client.post(
                    config["token_url"],
                    data={
                        "client_id": _get_settings().dropbox_app_key,
                        "client_secret": _get_settings().dropbox_app_secret,
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                    },
                )

            elif provider == "onedrive":
                response = await client.post(
                    config["token_url"],
                    data={
                        "client_id": _get_settings().onedrive_client_id,
                        "client_secret": _get_settings().onedrive_client_secret,
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                        "scope": " ".join(config["scopes"]),
                    },
                )
            else:
                return None

            if response.status_code != 200:
                logger.error(
                    "Token refresh failed for %s: error_id=%s http_status=%s",
                    provider,
                    make_id("err"),
                    response.status_code,
                )
                return None

            token_data = response.json()
            new_access_token = token_data.get("access_token")
            # Some providers return a new refresh token, some don't
            new_refresh_token = token_data.get("refresh_token", refresh_token)
            expires_in = token_data.get("expires_in", 3600)
            expires_at = utc_now() + timedelta(seconds=expires_in)

            # Update session in database
            await save_session_to_db(
                db=db,
                user_id=user_id,
                provider=provider,
                access_token=new_access_token,
                refresh_token=new_refresh_token,
                expires_at=expires_at,
            )

            logger.info(f"Token refreshed successfully for user {user_id[:4]}*** ({provider})")

            return {
                "access_token": new_access_token,
                "refresh_token": new_refresh_token,
                "expires_at": expires_at,
            }

    except Exception as e:
        logger.error(
            "Token refresh error for %s: %s",
            provider,
            safe_exception_log_details(e),
        )
        return None


async def get_valid_session(
    db: AsyncSession,
    user_id: str,
    auto_refresh: bool = True,
) -> dict | None:
    """
    Get a session with a valid (non-expired) access token.
    Will automatically refresh if token is expired and auto_refresh=True.

    STEP 2: Check cloud storage first, then fall back to database.

    Returns session dict with valid token, or None if session invalid/refresh failed.
    """
    # STEP 2: Try cloud storage first (stateless approach)
    # NOTE: Disabled for now - get_vault_client doesn't exist, using DB fallback only
    # try:
    #     from app.services.storage import get_provider
    #     from app.core.user_id import parse_user_id
    #
    #     parsed = parse_user_id(user_id)
    #     storage = get_provider(parsed.provider, access_token=None)
    #
    #     if storage:
    #         oauth_manager = StatelessOAuthManager(storage)
    #         session = await oauth_manager.get_session(user_id)
    #
    #         if session:
    #             logger.info(f"● Session retrieved from cloud storage for user={user_id[:4]}...")
    #
    #             # Check if session is still valid
    #             expires_at = session.get("expires_at")
    #             if expires_at:
    #                 expires_datetime = datetime.fromtimestamp(expires_at, timezone.utc)
    #                 if utc_now() >= (expires_datetime - TOKEN_EXPIRY_BUFFER):
    #                     logger.info(f"Session from cloud storage expired for user={user_id[:4]}..., checking DB")
    #                     # Fall through to DB check for potential refresh
    #                 else:
    #                     # Session is valid
    #                     return session
    #             else:
    #                 # No expiry info, validate with provider
    #                 provider = session.get("provider")
    #                 access_token = session.get("access_token")
    #                 if provider and access_token:
    #                     is_valid = await oauth_manager.validate_token_with_provider(provider, access_token)
    #                     if is_valid:
    #                         return session
    #                     else:
    #                         logger.info(f"Session from cloud storage invalid for user={user_id[:4]}..., checking DB")
    # except Exception as e:
    #     logger.exception(f"Error checking cloud storage for session: {e}")

    # Fallback to database only for now
    session = await get_session_from_db(db, user_id)
    if not session:
        return None

    # Check if token needs refresh
    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    expires_at = session.get("expires_at")
    provider = session.get("provider")

    needs_refresh = False

    # Check expiry time if we have it
    if expires_at:
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        # Ensure expires_at is timezone-aware (assume UTC if naive)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if utc_now() >= (expires_at - TOKEN_EXPIRY_BUFFER):
            needs_refresh = True
            logger.info(f"Token expired for user {user_id[:4]}*** - attempting refresh")

    # If no expiry info, validate with provider
    if not needs_refresh and not expires_at:
        is_valid = await validate_token_with_provider(provider, access_token)
        if not is_valid:
            needs_refresh = True
            logger.info(f"Token invalid for user {user_id[:4]}*** - attempting refresh")

    # Attempt refresh if needed
    if needs_refresh and auto_refresh and refresh_token:
        new_token_data = await refresh_access_token(db, user_id, provider, refresh_token)
        if new_token_data:
            # Refresh saved to DB by refresh_access_token; re-read the session.
            return await get_session_from_db(db, user_id)
        else:
            # Refresh failed - session is invalid
            logger.error(f"Token refresh failed for user {user_id[:4]}*** - session invalidated")
            return None

    if needs_refresh and not auto_refresh:
        # Caller requested a read-only validity check. Do not treat stale session as valid.
        return None

    if needs_refresh and not refresh_token:
        logger.info(f"Token expired and no refresh token for user {user_id[:4]}***")
        return None

    return session


# ============================================================================
# Database Session Helpers
#
# Token encryption/decryption lives in app.core.key_derivation (canonical
# versioned derivation). Do not re-add local helpers here.
# ============================================================================


def _build_session_upsert(dialect_name: str, values: dict):
    """Build the atomic session upsert for a supported database dialect."""
    if dialect_name == "postgresql":
        insert_statement = postgresql_insert(SessionModel)
    elif dialect_name == "sqlite":
        insert_statement = sqlite_insert(SessionModel)
    else:
        raise RuntimeError(f"Unsupported database dialect for atomic session upsert: {dialect_name}")

    update_values = {key: value for key, value in values.items() if key != "user_id"}
    return insert_statement.values(**values).on_conflict_do_update(
        index_elements=[SessionModel.user_id],
        set_=update_values,
    )


async def get_session_from_db(db: AsyncSession, user_id: str) -> dict | None:
    """Load session from the database."""
    result = await db.execute(
        select(SessionModel).where(SessionModel.user_id == user_id).execution_options(populate_existing=True)
    )
    session_row = result.scalar_one_or_none()

    if not session_row:
        return None

    try:
        return {
            "user_id": session_row.user_id,
            "provider": session_row.provider,
            "access_token": decrypt_value(
                session_row.access_token_encrypted, user_id, key_version=session_row.key_version
            ),
            "refresh_token": decrypt_value(
                session_row.refresh_token_encrypted, user_id, key_version=session_row.key_version
            )
            if session_row.refresh_token_encrypted
            else None,
            "authenticated_at": session_row.authenticated_at.isoformat() if session_row.authenticated_at else None,
            "expires_at": session_row.expires_at.isoformat() if session_row.expires_at else None,
        }
    except Exception:
        # Decryption failed - session may be corrupted
        return None


async def save_session_to_db(
    db: AsyncSession,
    user_id: str,
    provider: str,
    access_token: str,
    refresh_token: str | None = None,
    expires_at: datetime | None = None,
) -> None:
    """Save session to database with one atomic upsert."""
    now = utc_now()
    values = {
        "user_id": user_id,
        "provider": provider,
        # Always re-encrypt with the current key version (this remains the
        # lazy re-encryption path for key rotation).
        "access_token_encrypted": encrypt_value(access_token, user_id),
        "refresh_token_encrypted": encrypt_value(refresh_token, user_id) if refresh_token else None,
        "key_version": current_key_version(),
        "authenticated_at": now,
        "last_activity": now,
        "expires_at": expires_at,
    }
    statement = _build_session_upsert(db.get_bind().dialect.name, values)

    await db.execute(statement)
    await db.commit()


async def recover_session_from_storage(
    db: AsyncSession,
    user_id: str,
    base_url: str,
) -> dict | None:
    """
    Attempt to recover a session for a user whose DB session is missing.

    Constraint: recovery requires a valid access token to read cloud storage,
    but the token lives in cloud storage — a chicken-and-egg problem.
    The only working recovery path is OAuth re-authentication.

    Steps:
    1. Check DB again (may have been written by a concurrent request).
    2. If not found, return None — caller must redirect the user to OAuth.

    NOTE: rehome.html / encrypted identity file approach is PARKED pending
    format decision. Do not implement cloud-read recovery here until that
    design is finalised.
    """
    provider, _role, _ = parse_user_id(user_id)
    if not provider:
        return None

    session = await get_session_from_db(db, user_id)
    if session:
        return session

    logger.info("Session recovery: no DB session for %s*** — OAuth re-auth required", user_id[:4])
    return None


async def get_or_create_storage_config(
    db: AsyncSession,
    user_id: str,
    provider: str,
) -> StorageConfig:
    """Get existing storage config or create a new one."""
    result = await db.execute(select(StorageConfig).where(StorageConfig.user_id == user_id))
    config = result.scalar_one_or_none()

    if not config:
        config = StorageConfig(
            user_id=user_id,
            primary_provider=provider,
            connected_providers=provider,
        )
        db.add(config)
        await db.commit()
        await db.refresh(config)

    return config


async def get_user_from_db(db: AsyncSession, user_id: str) -> User | None:
    """Get user from database."""
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_user_by_provider_subject(
    db: AsyncSession,
    provider: str,
    provider_subject: str,
) -> User | None:
    """Find user by OAuth provider and provider-asserted subject/account id."""
    result = await db.execute(
        select(User).where(
            User.primary_provider == provider,
            User.storage_user_id == provider_subject,
        )
    )
    # Use first() instead of scalar_one_or_none() to handle duplicate users gracefully
    # This can happen if the same Google account was used to create multiple users
    return result.scalars().first()


async def create_or_update_user(
    db: AsyncSession,
    user_id: str,
    provider: str,
    storage_user_id: str | None = None,
) -> User:
    """Create new user or update existing one.

    SSOT PRIVACY RULE: No email, display_name, or PII is written.
    User identity is provider + storage_user_id only.
    """
    # Strip HMAC signature for database operations (User.id is VARCHAR(24))
    db_user_id = user_id.split(".")[0] if "." in user_id else user_id
    user = await get_user_from_db(db, db_user_id)

    _, role, _ = parse_user_id(user_id)
    now = utc_now()

    if user:
        # Update last login
        user.last_login = now
        if storage_user_id and user.storage_user_id != storage_user_id:
            user.storage_user_id = storage_user_id
    else:
        # Create new user
        user = User(
            id=db_user_id,
            primary_provider=provider,
            storage_user_id=storage_user_id or db_user_id,
            default_role=role,
            last_login=now,
        )
        db.add(user)

    await db.commit()
    return user


# ============================================================================
# Models
# ============================================================================


# ============================================================================
# Main Entry Point - Check Cookie & Auto-Route
# ============================================================================


@router.get("/entry")
async def storage_entry(
    request: Request,
    semptify_uid: str | None = Cookie(None),
    return_to: str | None = None,
):
    """
    Entry point for returning users ONLY.
    Redirects to reconnect if cookie exists, otherwise to onboarding start.

    Args:
        return_to: Optional URL to return to after reconnect (for task continuation)
    """
    # Build reconnect URL with return_to if provided
    if _verified_cookie_user_id(semptify_uid):
        reconnect_path = navigation.get_reconnect_flow()
        reconnect_url = reconnect_path
        safe_return_to = _safe_return_to_path(return_to)
        if safe_return_to:
            reconnect_url = f"{reconnect_path}?{urlencode({'return_to': safe_return_to})}"
        return ssot_redirect(reconnect_url, context="storage_entry reconnect")

    # No cookie - send to onboarding start (NOT provider selection)
    start_path = navigation.get_onboarding_start()
    return ssot_redirect(start_path, context="storage_entry no cookie")


@router.get("/connect")
async def storage_connect(
    request: Request,
    role: str = Query(...),
):
    """
    Entry point for NEW users only.
    Shows provider selection for the onboarding user.

    Args:
        role: Carried through OAuth state (tenant only — onboarding solo).
    """
    # Onboarding solo: only tenant/user can flow into OAuth state
    if role not in MINTABLE_ROLES:
        role = "tenant"

    # Store role in session/temp storage for OAuth flow
    # This will be retrieved in OAuth callback
    from app.core.checkpoint_middleware import set_checkpoint_cookie

    response = HTMLResponse(content=_generate_connect_page(role=role))
    set_checkpoint_cookie(response)
    return response


@router.get("/")
async def storage_home(
    request: Request,
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Main entry point. Checks cookie and routes user appropriately.

    Returning User Flow (seamless reconnect):
    - Has valid cookie + valid session ▸ Route to their home page
    - Has valid cookie + invalid session ▸ Silent OAuth reauthorize (same provider)
    - No cookie ▸ Show provider selection page for new users
    """
    providers_stage = navigation.get_stage("providers")
    providers_path = providers_stage.path if providers_stage else "/storage/providers"

    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        # New user - show provider selection
        return ssot_redirect(providers_path, context="storage_home providers")

    # Returning user - check if they have a valid session
    provider, role, _ = parse_user_id(user_id)

    # Try to get valid session (will auto-refresh if possible)
    session = await get_valid_session(db, user_id, auto_refresh=True)

    if session:
        # Valid session - route to their home page
        return ssot_redirect(await _route_user(user_id), context="storage_home session valid")

    # Session expired/invalid and refresh failed - need to reauthorize
    # Extract provider from their existing user ID (no need to ask user)
    if provider and provider in OAUTH_CONFIGS:
        # Silent reauthorize: redirect to OAuth with the same provider
        # User never has to select provider or role - it's encoded in their ID
        oauth_url = f"/storage/auth/{provider}?existing_uid={user_id}"
        return ssot_redirect(oauth_url, context="storage_home silent reauth")

    # Fallback: if we can't determine provider, show reconnect page
    return ssot_redirect(navigation.get_stage("reconnect").path, context="storage_home reconnect fallback")


# /storage/reconnect is handled by app/modules/onboarding/reconnect.py
# Reconnect is a gate enforcement concern (storage_connected gate), not a storage
# infrastructure concern. The onboarding module owns the full gate lifecycle.


def _generate_connect_page(role: str) -> str:
    """Generate the provider selection page for NEW users."""
    settings = _get_settings()

    # Provider button configurations
    PROVIDER_CONFIG = {
        "google_drive": ("●", "Google Drive", settings.google_drive_client_id),
        "dropbox": ("○", "Dropbox", settings.dropbox_app_key),
        "onedrive": ("◆", "OneDrive", settings.onedrive_client_id),
    }

    # Generate HTML
    html = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Connect Storage - Semptify</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 1rem;
        }}
        .container {{
            background: white;
            border-radius: 16px;
            padding: 2rem;
            box-shadow: 0 20px 40px rgba(0,0,0,0.1);
            max-width: 500px;
            width: 100%;
        }}
        .icon {{ font-size: 3rem; margin-bottom: 1rem; text-align: center; }}
        h1 {{ text-align: center; margin-bottom: 0.5rem; color: #1a1a2e; }}
        .subtitle {{ text-align: center; color: #64748b; margin-bottom: 2rem; }}
        .provider-btn {{
            display: flex;
            align-items: center;
            justify-content: flex-start;
            width: 100%;
            padding: 1rem;
            margin-bottom: 1rem;
            border: 2px solid #e2e8f0;
            border-radius: 12px;
            background: white;
            cursor: pointer;
            transition: all 0.2s;
            text-decoration: none;
            color: inherit;
        }}
        .provider-btn:hover {{
            border-color: #667eea;
            transform: translateY(-2px);
            box-shadow: 0 4px 12px rgba(102, 126, 234, 0.1);
        }}
        .provider-btn:disabled {{
            opacity: 0.5;
            cursor: not-allowed;
        }}
        .provider-icon {{ font-size: 1.5rem; margin-right: 1rem; }}
        .provider-info {{ flex: 1; }}
        .provider-name {{ font-weight: 600; color: #1a1a2e; }}
        .provider-desc {{ font-size: 0.85rem; color: #64748b; margin-top: 0.25rem; }}
        .role-badge {{
            display: inline-block;
            background: #f0f9ff;
            color: #0369a1;
            padding: 0.25rem 0.75rem;
            border-radius: 9999px;
            font-size: 0.75rem;
            font-weight: 600;
            margin-bottom: 1.5rem;
            text-align: center;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="icon">◆</div>
        <h1>Connect Your Storage</h1>
        <div class="role-badge">Role: {role.title()}</div>
        <p class="subtitle">Choose where to store your documents. Your data stays private and under your control.</p>

        <div class="provider-buttons">
    """

    # Add provider buttons
    for pid, (icon, name, enabled) in PROVIDER_CONFIG.items():
        if enabled:
            html += f"""
            <a href="/storage/auth/{pid}?role={role}" class="provider-btn">
                <span class="provider-icon">{icon}</span>
                <div class="provider-info">
                    <div class="provider-name">{name}</div>
                    <div class="provider-desc">Secure cloud storage</div>
                </div>
            </a>
            """
        else:
            html += f"""
            <button class="provider-btn" disabled>
                <span class="provider-icon">{icon}</span>
                <div class="provider-info">
                    <div class="provider-name">{name}</div>
                    <div class="provider-desc">Coming soon</div>
                </div>
            </button>
            """

    html += """
        </div>
    </div>
</body>
</html>
    """

    return html


# _generate_reconnect_html moved to app/modules/onboarding/reconnect.py as _reconnect_html


@router.get("/providers")
async def list_providers(
    request: Request,
    semptify_uid: str | None = Cookie(None),
    role: str | None = Query(None),
    from_source: str | None = Query(None, alias="from"),
    return_to: str | None = Query(None),
    error: str | None = Query(None),
    message: str | None = Query(None),
    provider: str | None = Query(None),
):
    """Serve storage reconnect providers page with correct OAuth links."""
    from pathlib import Path

    # Serve the reconnect-specific HTML file with /storage/auth/ links
    # Navigate from router.py to repo root: app/modules/storage/router.py -> app/ -> repo root
    base_dir = Path(__file__).parent.parent.parent.parent
    reconnect_page = base_dir / "static" / "onboarding" / "providers-reconnect.html"
    if reconnect_page.exists():
        from fastapi.responses import FileResponse

        return FileResponse(reconnect_page)
    """
    Show storage provider selection page.
    Returns HTML page for browsers, JSON for API clients.

    Query params from OAuth callback errors:
    - error: Error code (e.g., "oauth_callback_failed")
    - message: Human-readable error message
    - provider: Which provider failed
    """
    verified_user_id = _verified_cookie_user_id(semptify_uid)

    # Check Accept header - if JSON requested, return JSON
    accept = request.headers.get("accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return await _providers_json(verified_user_id)

    # Build error info for display
    error_info = None
    if error:
        error_info = _sanitize_provider_error_info({"code": error, "message": message, "provider": provider})
        logger.warning(
            "OAuth error displayed: error_code=%s provider=%s",
            error_info["code"],
            error_info["provider"],
        )

    # Return HTML page
    return HTMLResponse(content=_generate_providers_html(verified_user_id, role, from_source, return_to, error_info))


async def _providers_json(user_id: str | None = None):
    """Return providers as JSON for API clients."""
    providers = []

    # Check if returning user
    current_provider = None
    current_role = None
    if user_id:
        current_provider = get_provider_from_user_id(user_id)
        current_role = get_role_from_user_id(user_id)

    if _get_settings().google_drive_client_id:
        providers.append(
            {
                "id": "google_drive",
                "name": "Google Drive",
                "icon": "google",
                "enabled": True,
                "connected": current_provider == "google_drive",
            }
        )

    if _get_settings().dropbox_app_key:
        providers.append(
            {
                "id": "dropbox",
                "name": "Dropbox",
                "icon": "dropbox",
                "enabled": True,
                "connected": current_provider == "dropbox",
            }
        )

    if _get_settings().onedrive_client_id:
        providers.append(
            {
                "id": "onedrive",
                "name": "OneDrive",
                "icon": "microsoft",
                "enabled": True,
                "connected": current_provider == "onedrive",
            }
        )

    return {
        "providers": providers,
        "current_user_id": user_id,
        "current_provider": current_provider,
        "current_role": current_role,
    }


def _generate_providers_html(
    user_id: str | None = None,
    role: str | None = None,
    from_source: str | None = None,
    return_to: str | None = None,
    error_info: dict | None = None,
) -> str:
    """Generate the storage provider selection HTML page."""
    current_provider = None
    if user_id:
        current_provider = get_provider_from_user_id(user_id)

    # Build error display HTML if there was an OAuth error
    error_html = ""
    error_info = _sanitize_provider_error_info(error_info)
    if error_info:
        safe_message = escape(error_info["message"], quote=True)
        safe_code = escape(error_info["code"], quote=True)
        safe_provider = escape(error_info["provider"], quote=True)
        error_html = f"""
        <div class="error-banner" id="error-banner">
            <div class="error-icon">◆</div>
            <div class="error-content">
                <div class="error-title">Connection Failed</div>
                <div class="error-message">{safe_message}</div>
                <div class="error-debug" style="display: none;">Error code: {safe_code} | Provider: {safe_provider}</div>
            </div>
            <button class="error-close" onclick="document.getElementById('error-banner').style.display='none'">×</button>
        </div>
        """

    auth_params: dict[str, str] = {}
    if role in MINTABLE_ROLES:
        auth_params["role"] = role
    if from_source:
        auth_params["from"] = from_source
    if return_to and return_to.startswith("/") and not return_to.startswith("//"):
        auth_params["return_to"] = return_to
    auth_suffix = f"?{urlencode(auth_params)}" if auth_params else ""

    # Build provider cards
    provider_cards = ""

    if _get_settings().google_drive_client_id:
        connected = "connected" if current_provider == "google_drive" else ""
        provider_cards += f"""
        <a href="/storage/auth/google_drive{auth_suffix}" class="provider-card {connected}">
            <div class="provider-icon">
                <svg viewBox="0 0 24 24" width="48" height="48">
                    <path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/>
                    <path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/>
                    <path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z"/>
                    <path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z"/>
                </svg>
            </div>
            <div class="provider-name">Google Drive</div>
            <div class="provider-status">{" ● Connected" if connected else "Click to connect"}</div>
        </a>
        """

    if _get_settings().dropbox_app_key:
        connected = "connected" if current_provider == "dropbox" else ""
        provider_cards += f"""
        <a href="/storage/auth/dropbox{auth_suffix}" class="provider-card {connected}">
            <div class="provider-icon">
                <svg viewBox="0 0 24 24" width="48" height="48">
                    <path fill="#0061FF" d="M12 6.19L6.5 9.89l5.5 3.7-5.5 3.7L1 13.59l5.5-3.7L1 6.19 6.5 2.5 12 6.19zm0 7.4l5.5-3.7L12 6.19 6.5 9.89l5.5 3.7zm0 3.7l-5.5-3.7 5.5 3.7 5.5-3.7-5.5 3.7zm5.5-7.4L12 6.19l5.5-3.69L23 6.19l-5.5 3.7zm-5.5 11.1l-5.5-3.7v1.5l5.5 3.7 5.5-3.7v-1.5l-5.5 3.7z"/>
                </svg>
            </div>
            <div class="provider-name">Dropbox</div>
            <div class="provider-status">{" ● Connected" if connected else "Click to connect"}</div>
        </a>
        """

    if _get_settings().onedrive_client_id:
        connected = "connected" if current_provider == "onedrive" else ""
        provider_cards += f"""
        <a href="/storage/auth/onedrive{auth_suffix}" class="provider-card {connected}">
            <div class="provider-icon">
                <svg viewBox="0 0 24 24" width="48" height="48">
                    <path fill="#0078D4" d="M10.5 18.5c0 .28-.22.5-.5.5H3c-1.1 0-2-.9-2-2v-1c0-2.21 1.79-4 4-4 .34 0 .68.04 1 .12V12c0-2.76 2.24-5 5-5 2.06 0 3.83 1.24 4.6 3.02.13-.01.26-.02.4-.02 2.76 0 5 2.24 5 5s-2.24 5-5 5h-5c-.28 0-.5-.22-.5-.5z"/>
                </svg>
            </div>
            <div class="provider-name">OneDrive</div>
            <div class="provider-status">{" ● Connected" if connected else "Click to connect"}</div>
        </a>
        """

    if not provider_cards:
        provider_cards = """
        <div class="no-providers">
            <p>◆ No storage providers configured.</p>
            <p>Please contact support to set up cloud storage integration.</p>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Connect Your Storage - Semptify</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 50%, #0f3460 100%);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            padding: 2rem;
            color: #fff;
        }}
        .container {{
            max-width: 600px;
            width: 100%;
            text-align: center;
        }}
        .logo {{
            font-size: 3rem;
            margin-bottom: 1rem;
        }}
        .step-indicator {{
            background: rgba(255,255,255,0.1);
            padding: 0.5rem 1rem;
            border-radius: 20px;
            font-size: 0.85rem;
            margin-bottom: 1rem;
            display: inline-block;
        }}
        h1 {{
            font-size: 2rem;
            font-weight: 600;
            margin-bottom: 0.5rem;
        }}
        .subtitle {{
            color: #94a3b8;
            margin-bottom: 2rem;
            font-size: 1.1rem;
        }}
        .security-badge {{
            display: inline-flex;
            align-items: center;
            gap: 0.5rem;
            background: rgba(16, 185, 129, 0.1);
            border: 1px solid rgba(16, 185, 129, 0.3);
            color: #10b981;
            padding: 0.5rem 1rem;
            border-radius: 2rem;
            font-size: 0.875rem;
            margin-bottom: 2rem;
        }}
        .alert-box {{
            display: block;
            background: rgba(239, 68, 68, 0.15);
            border: 2px solid rgba(239, 68, 68, 0.5);
            color: #fca5a5;
            padding: 1rem 1.5rem;
            border-radius: 0.75rem;
            margin-bottom: 2rem;
            font-size: 0.95rem;
            font-weight: 500;
            line-height: 1.6;
        }}
        .providers {{
            display: flex;
            flex-direction: column;
            gap: 1rem;
        }}
        .provider-card {{
            display: flex;
            align-items: center;
            gap: 1rem;
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid rgba(255, 255, 255, 0.1);
            border-radius: 1rem;
            padding: 1.5rem;
            text-decoration: none;
            color: #fff;
            transition: all 0.2s ease;
        }}
        .provider-card:hover {{
            background: rgba(255, 255, 255, 0.1);
            border-color: rgba(59, 130, 246, 0.5);
            transform: translateY(-2px);
        }}
        .provider-card.connected {{
            border-color: #10b981;
            background: rgba(16, 185, 129, 0.1);
        }}
        .provider-icon {{
            flex-shrink: 0;
        }}
        .provider-name {{
            font-size: 1.25rem;
            font-weight: 600;
            flex: 1;
            text-align: left;
        }}
        .provider-status {{
            color: #94a3b8;
            font-size: 0.875rem;
        }}
        .provider-card.connected .provider-status {{
            color: #10b981;
        }}
        .info-box {{
            margin-top: 2rem;
            padding: 1.5rem;
            background: rgba(59, 130, 246, 0.1);
            border: 1px solid rgba(59, 130, 246, 0.3);
            border-radius: 0.75rem;
            text-align: left;
        }}
        .info-box h3 {{
            color: #60a5fa;
            margin-bottom: 0.75rem;
            font-size: 1rem;
        }}
        .info-box ul {{
            color: #94a3b8;
            font-size: 0.9rem;
            padding-left: 1.5rem;
        }}
        .info-box li {{
            margin-bottom: 0.5rem;
        }}
        .no-providers {{
            padding: 2rem;
            background: rgba(239, 68, 68, 0.1);
            border: 1px solid rgba(239, 68, 68, 0.3);
            border-radius: 0.75rem;
            color: #fca5a5;
        }}
        .error-banner {{
            display: flex;
            align-items: flex-start;
            gap: 1rem;
            background: rgba(239, 68, 68, 0.15);
            border: 2px solid rgba(239, 68, 68, 0.5);
            border-radius: 0.75rem;
            padding: 1rem 1.25rem;
            margin-bottom: 1.5rem;
            color: #fca5a5;
            text-align: left;
            max-width: 100%;
        }}
        .error-icon {{
            font-size: 1.5rem;
            flex-shrink: 0;
        }}
        .error-content {{
            flex: 1;
        }}
        .error-title {{
            font-weight: 600;
            font-size: 1rem;
            margin-bottom: 0.25rem;
            color: #f87171;
        }}
        .error-message {{
            font-size: 0.9rem;
            line-height: 1.4;
        }}
        .error-debug {{
            font-size: 0.75rem;
            margin-top: 0.5rem;
            color: #94a3b8;
            font-family: monospace;
        }}
        .error-close {{
            background: none;
            border: none;
            color: #fca5a5;
            font-size: 1.5rem;
            cursor: pointer;
            padding: 0;
            line-height: 1;
            opacity: 0.7;
            transition: opacity 0.2s;
        }}
        .error-close:hover {{
            opacity: 1;
        }}
        footer {{
            margin-top: 2rem;
            color: #64748b;
            font-size: 0.875rem;
        }}
        footer a {{
            color: #60a5fa;
            text-decoration: none;
        }}
    </style>
</head>
<body>
    <div class="container">
        {error_html}
        <div class="logo">▸</div>
        {"<div class='step-indicator'>Step 2 of 3</div>" if from_source == "onboarding" and role == "user" else "<div class='step-indicator'>Step 3 of 3</div>" if from_source == "onboarding" else ""}
        <h1>Connect Your Storage</h1>
        <p class="subtitle">Your documents stay in YOUR cloud storage. We never store your files.</p>

        <div class="security-badge">
            ◆ Your data, your storage, your control
        </div>

        <div class="alert-box">
            <strong>◆ IMPORTANT:</strong> Semptify requires a cloud storage provider.<br>
            <span style="font-size: 0.95rem; color: #cbd5e1;">Local storage is NOT supported. Please select one of the providers below.</span>
        </div>

        <div class="providers">
            {provider_cards}
        </div>

        <div class="info-box">
            <h3>◆ Why connect storage?</h3>
            <ul>
                <li><strong>Security:</strong> Your documents never leave your control</li>
                <li><strong>Privacy:</strong> We can't access your files without your permission</li>
                <li><strong>Portability:</strong> Switch devices anytime - your data follows you</li>
                <li><strong>Backup:</strong> Your cloud provider handles backup and sync</li>
            </ul>
        </div>

        <footer>
            <p>Semptify &copy; 2025 · <a href="/privacy.html">Privacy</a> · <a href="/help.html">Help</a></p>
        </footer>
    </div>

    <script>
        function setReconnectMessage(text, isError = false) {{
            let el = document.getElementById('reconnect-status');
            if (!el) {{
                el = document.createElement('div');
                el.id = 'reconnect-status';
                el.style.marginTop = '1rem';
                el.style.padding = '0.85rem 1rem';
                el.style.borderRadius = '0.75rem';
                el.style.fontSize = '0.9rem';
                el.style.fontWeight = '500';
                document.querySelector('.providers')?.after(el);
            }}
            el.textContent = text;
            el.style.background = isError ? 'rgba(239, 68, 68, 0.2)' : 'rgba(59, 130, 246, 0.2)';
            el.style.border = isError ? '1px solid rgba(239, 68, 68, 0.45)' : '1px solid rgba(59, 130, 246, 0.45)';
            el.style.color = isError ? '#fecaca' : '#bfdbfe';
        }}

        async function prepareReconnectAndRedirect(href) {{
            try {{
                const prep = await fetch('/storage/prepare-reconnect', {{
                    method: 'POST',
                    credentials: 'include',
                }});
                const data = await prep.json();

                if (data.ready_for_reconnect) {{
                    setReconnectMessage('Reconnect prep complete. Redirecting...');
                    window.location.href = href;
                    return;
                }}

                if (data.state === 'connected' || data.state === 'refreshed') {{
                    setReconnectMessage('Session is valid. Continuing to provider...');
                    window.location.href = href;
                    return;
                }}

                setReconnectMessage(data.message || 'Unable to prepare reconnect. Please try again.', true);
            }} catch (e) {{
                window.location.href = href;
            }}
        }}

        document.querySelectorAll('.provider-card[href^="/storage/auth/"]').forEach((card) => {{
            card.addEventListener('click', (event) => {{
                event.preventDefault();
                const href = card.getAttribute('href');
                if (!href) return;
                prepareReconnectAndRedirect(href);
            }});
        }});
    </script>
</body>
</html>"""


@router.get("/providers/json")
async def list_providers_json(
    semptify_uid: str | None = Cookie(None),
):
    """List available storage providers as JSON (explicit endpoint)."""
    providers = []

    # Check if returning user
    verified_user_id = _verified_cookie_user_id(semptify_uid)
    current_provider = None
    current_role = None
    if verified_user_id:
        current_provider = get_provider_from_user_id(verified_user_id)
        current_role = get_role_from_user_id(verified_user_id)

    if _get_settings().google_drive_client_id:
        providers.append(
            {
                "id": "google_drive",
                "name": "Google Drive",
                "icon": "google",
                "enabled": True,
                "connected": current_provider == "google_drive",
            }
        )

    if _get_settings().dropbox_app_key:
        providers.append(
            {
                "id": "dropbox",
                "name": "Dropbox",
                "icon": "dropbox",
                "enabled": True,
                "connected": current_provider == "dropbox",
            }
        )

    if _get_settings().onedrive_client_id:
        providers.append(
            {
                "id": "onedrive",
                "name": "OneDrive",
                "icon": "microsoft",
                "enabled": True,
                "connected": current_provider == "onedrive",
            }
        )

    return {
        "providers": providers,
        "current_user_id": verified_user_id,
        "current_provider": current_provider,
        "current_role": current_role,
    }


# ============================================================================
# OAuth Flow
# ============================================================================


@router.get("/auth/{provider}")
async def initiate_oauth(
    provider: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    role: str | None = None,
    existing_uid: str | None = None,
    return_to: str | None = None,
):
    """
    Start OAuth flow.

    - New user: role param determines their role (defaults to 'tenant')
    - Returning user: role extracted from existing_uid cookie, param ignored
    - return_to: URL to redirect to after OAuth (for setup wizards)
    """
    try:
        logger.debug(f"DEBUG: OAuth init for provider: {provider}")
        if provider not in OAUTH_CONFIGS:
            logger.debug(f"DEBUG: Unknown provider: {provider}")
            raise HTTPException(status_code=400, detail=f"Unknown provider: {provider}")

        # For returning users, extract role from their existing user ID.
        # existing_uid may be a plain UID (HMAC already stripped by reconnect),
        # so use parse_user_id which handles both signed and plain formats.
        role_from_identity = False
        if existing_uid:
            _, extracted_role, _ = parse_user_id(existing_uid)
            if extracted_role:
                role = extracted_role
                role_from_identity = True
                logger.debug("Returning user (existing_uid) - extracted role '%s'", role)

        if not role:
            # Try extracting from signed cookie
            cookie_uid = request.cookies.get(COOKIE_USER_ID)
            if cookie_uid and is_valid_storage_user(cookie_uid):
                _, extracted_role, _ = parse_user_id(cookie_uid)
                role = extracted_role or "tenant"
                role_from_identity = True
                logger.debug("Returning user (cookie) - extracted role '%s'", role)

        # Onboarding solo: a role that did not come from a verified identity
        # (existing_uid / signed cookie) is just a URL parameter — it can only
        # be tenant/user. Extracted pro roles pass through for reauth; param
        # roles like ?role=legal demote so they can never reach OAuth state.
        if not role_from_identity:
            role = (role or "tenant").strip().lower()
            if role not in MINTABLE_ROLES:
                logger.info("OAuth init: non-identity role '%s' demoted to tenant", role)
                role = "tenant"

        # Keep returning-user reauth bound to the current browser cookie.
        # cookie_uid is the raw signed value (user_id.hmac); existing_uid from the URL
        # is the verified plain user_id (signature already stripped by verify_user_id).
        # Compare the verified form of the cookie against existing_uid.
        _rc = request.cookies.get(COOKIE_USER_ID)
        raw_cookie = str(_rc) if _rc is not None else None
        from app.core.cookie_auth import verify_user_id as _verify_uid

        cookie_uid = _verify_uid(raw_cookie) if raw_cookie else None
        if existing_uid and cookie_uid and existing_uid != cookie_uid:
            # Ignore mismatched query input to prevent UID swapping attempts.
            existing_uid = None

        # Only reuse cookie_uid if this is explicitly a reauth flow (existing_uid present)
        # For fresh OAuth flows (no existing_uid), always generate new ID
        if existing_uid and not cookie_uid:
            # Reauth flow with existing_uid but no cookie - proceed with existing_uid
            pass  # Intentional: use existing_uid as-is
        elif existing_uid and cookie_uid and existing_uid == cookie_uid:
            # Reauth flow with matching cookie - proceed with existing_uid
            pass  # Intentional: use existing_uid as-is
        # DO NOT automatically set existing_uid from cookie_uid for fresh flows

        if existing_uid:
            existing_provider, _, _ = parse_user_id(existing_uid)
            if existing_provider != provider:
                raise HTTPException(
                    status_code=400,
                    detail="existing_uid provider mismatch for requested OAuth provider",
                )

        config = OAUTH_CONFIGS[provider]

        # Housekeeping: remove expired states from the database.
        # Safe to call — DELETE permission confirmed working (callback calls this too).
        await _cleanup_expired_states(db)

        # Generate state for CSRF and persist to DB.
        state = secrets.token_urlsafe(32)
        safe_return_to = _safe_return_to_path(return_to)
        oauth_state_row = OAuthState(
            id=state,
            provider=provider,
            role=role,
            existing_uid=existing_uid,
            return_to=safe_return_to,
            created_at=utc_now(),
            expires_at=utc_now() + timedelta(minutes=OAUTH_STATE_TIMEOUT_MINUTES),
        )
        db.add(oauth_state_row)
        await db.commit()

        # Build callback URL
        # Use PUBLIC_BASE_URL if set (for proxies/production), else request.base_url
        settings = _get_settings()
        if settings.public_base_url:
            base_url = settings.public_base_url.rstrip("/")
        else:
            base_url = str(request.base_url).rstrip("/")
        # Use /storage/callback/{provider} to match Google Cloud Console registration
        callback_uri = f"{base_url}/storage/callback/{provider}"
        logger.debug(f"DEBUG: Callback URI: {callback_uri}")

        # Build OAuth URL based on provider
        if provider == "google_drive":
            params = {
                "client_id": _get_settings().google_drive_client_id,
                "redirect_uri": callback_uri,
                "response_type": "code",
                "scope": " ".join(config["scopes"]),
                "state": state,
                "access_type": "offline",
                "prompt": "consent",
            }
        elif provider == "dropbox":
            params = {
                "client_id": _get_settings().dropbox_app_key,
                "redirect_uri": callback_uri,
                "response_type": "code",
                "state": state,
                "token_access_type": "offline",
            }
        elif provider == "onedrive":
            params = {
                "client_id": _get_settings().onedrive_client_id,
                "redirect_uri": callback_uri,
                "response_type": "code",
                "scope": " ".join(config["scopes"]),
                "state": state,
            }
        else:
            raise HTTPException(status_code=400, detail="Provider not implemented")

        auth_url = f"{config['auth_url']}?{urlencode(params)}"
        # External OAuth URLs are exempt from SSOT (they're not app navigation)
        return RedirectResponse(url=auth_url, status_code=302)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "OAuth initiation unexpected error for provider=%s endpoint=oauth_initiation %s",
            _oauth_provider_label(provider),
            safe_exception_log_details(exc),
        )
        return _oauth_error_redirect_response(
            provider=provider,
            error_code="oauth_initiation_failed",
            message=OAUTH_INITIATION_ERROR_MESSAGE,
        )


@router.get("/callback/{provider}")
async def oauth_callback(
    provider: str,
    request: Request,
    code: str = Query(...),
    state: str = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """
    OAuth callback for RECONNECT flow (returning users refreshing tokens).

    NOTE: New user onboarding is handled by app/modules/onboarding/ callback at
    /onboarding/callback/{provider}. This callback is ONLY for reconnect.

    Handles:
    - Token refresh for returning users
    - Vault-setup routing for users whose vault was never created (gate check)
    - return_to restoration for mid-task expiry
    """
    state_return_to = None
    try:
        # Clean up any old states first.
        await _cleanup_expired_states(db)

        # Consume the state (delete immediately to prevent replay).
        from sqlalchemy import delete as sa_delete

        result = await db.execute(sa_delete(OAuthState).where(OAuthState.id == state).returning(OAuthState))
        state_row = result.scalar_one_or_none()
        await db.commit()

        if not state_row:
            providers_stage = navigation.get_stage("providers")
            providers_path = providers_stage.path if providers_stage else "/storage/providers"
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "bad_request",
                    "message": "Invalid or expired state. Please try connecting your storage again.",
                    "action": "redirect",
                    "redirect_url": providers_path,
                },
            )

        state_return_to = _safe_return_to_path(state_row.return_to)

        if state_row.provider != provider:
            raise HTTPException(status_code=400, detail="Provider mismatch")

        # SQLite returns naive datetimes even for timezone=True columns; normalise to UTC.
        state_expires = state_row.expires_at
        if state_expires.tzinfo is None:
            state_expires = state_expires.replace(tzinfo=UTC)

        if utc_now() > state_expires:
            providers_stage = navigation.get_stage("providers")
            providers_path = providers_stage.path if providers_stage else "/storage/providers"
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "bad_request",
                    "message": "Session expired. Please try connecting your storage again.",
                    "action": "redirect",
                    "redirect_url": providers_path,
                },
            )

        state_data = {
            "provider": state_row.provider,
            "role": state_row.role,
            "existing_uid": state_row.existing_uid,
            "return_to": state_return_to,
        }

        # Build callback URL (use PUBLIC_BASE_URL if set)
        settings = _get_settings()
        if settings.public_base_url:
            base_url = settings.public_base_url.rstrip("/")
        else:
            base_url = str(request.base_url).rstrip("/")
        callback_uri = f"{base_url}/storage/callback/{provider}"

        # Exchange code for tokens
        token_data = await _exchange_code(provider, code, callback_uri)
        access_token = token_data["access_token"]

        # First-run source of truth: provider-asserted identity proof.
        identity = await _fetch_oauth_identity(provider, access_token)
        provider_subject = identity["provider_subject"]
        # NOTE: OAuth email/name are NOT stored per Semptify privacy policy.
        # User PII lives only in their cloud storage vault, never Semptify's database.

        # Determine user ID
        existing_uid = state_data.get("existing_uid")
        matched_user = None  # set below if a returning user is found by provider subject
        if existing_uid:
            # Check if this existing_uid actually exists in database and matches current OAuth subject
            existing_provider, _, _ = parse_user_id(existing_uid)
            if existing_provider != provider:
                raise HTTPException(status_code=400, detail="existing_uid/provider mismatch in callback")

            bound_user = await get_user_from_db(db, existing_uid)

            # Only reuse existing_uid if the user exists AND OAuth subject matches
            if bound_user and bound_user.storage_user_id == provider_subject:
                user_id = existing_uid
                logger.info(f"▸ OAuth callback: Returning user with existing ID: {user_id}")
            else:
                # existing_uid doesn't match current OAuth account - treat as new user
                matched_user = await get_user_by_provider_subject(db, provider, provider_subject)
                if matched_user:
                    # Found a different user account for this OAuth subject
                    user_id = matched_user.id
                    # Use stored default_role from DB — authoritative source for role
                    role = (matched_user.default_role or "tenant").strip().lower()
                    logger.info(
                        f"▸ OAuth callback: Matched existing user by provider subject (different from existing_uid): {user_id} (role={role})"
                    )
                else:
                    # Completely new user - generate new ID
                    role = (state_data.get("role") or "tenant").strip().lower()
                    if role not in MINTABLE_ROLES:
                        role = "tenant"
                    user_id = generate_user_id(provider, role)
                    logger.info(f"🆕 OAuth callback: New user (existing_uid didn't match OAuth subject): {user_id}")
        else:
            # First check if this OAuth subject already has a Semptify account.
            matched_user = await get_user_by_provider_subject(db, provider, provider_subject)
            if matched_user:
                user_id = matched_user.id
                # Use stored default_role from DB — authoritative source for role
                # This ensures admin/manager roles persist across OAuth sessions
                state_role = (state_data.get("role") or "").strip().lower()
                db_role = (matched_user.default_role or "tenant").strip().lower()
                # If a higher-privilege role was requested via state AND the user is already
                # registered (e.g. admin re-connecting OAuth), update their stored role.
                # Onboarding solo: OAuth state can never carry or change a professional
                # role — both sides must be mintable, so a tampered state can't elevate
                # (and can't accidentally downgrade a pro user either).
                if (
                    state_role
                    and state_role != db_role
                    and state_role in MINTABLE_ROLES
                    and db_role in MINTABLE_ROLES
                ):
                    matched_user.default_role = state_role
                    await db.commit()
                    role = state_role
                    logger.info(
                        f"▸ OAuth callback: Updated default_role for existing user {user_id[:6]}... from {db_role} to {state_role}"
                    )
                else:
                    role = db_role
                # Onboarding solo: a stored pro-role value is legacy data —
                # session role is always tenant now.
                if role not in MINTABLE_ROLES:
                    role = "tenant"
                logger.info(f"▸ OAuth callback: Matched existing user by provider subject: {user_id} (role={role})")
            else:
                # New user - generate ID encoding provider + role
                role = (state_data.get("role") or "tenant").strip().lower()
                if role not in MINTABLE_ROLES:
                    role = "tenant"
                user_id = generate_user_id(provider, role)
                logger.info(f"🆕 OAuth callback: New user - generated ID: {user_id} (provider={provider}, role={role})")
                logger.info(f"   Provider subject: {provider_subject}")
                logger.info(f"   No existing_uid in state: {not state_data.get('existing_uid')}")
                logger.info(f"   No matched user by subject: {matched_user is None}")

        refresh_token = token_data.get("refresh_token", "")
        expires_in = token_data.get("expires_in", 3600)

        # STEP 1: Always persist session to the database.
        # get_valid_session reads from DB (cloud check is disabled), so the DB
        # must always have the latest tokens. Without this, reconnect finds
        # stale tokens in the DB and triggers OAuth again in a loop.
        expires_at = utc_now() + timedelta(seconds=expires_in)
        await save_session_to_db(
            db=db,
            user_id=user_id,
            provider=provider,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
        )

        # STEP 2: Also store in cloud storage (supplementary, for stateless access)
        try:
            from app.services.storage import get_provider

            storage = get_provider(provider, access_token=access_token)

            if storage:
                oauth_manager = StatelessOAuthManager(storage)
                token_stored = await oauth_manager.store_oauth_tokens(
                    user_id=user_id,
                    provider=provider,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    expires_at=int(utc_now().timestamp() + expires_in),
                )

                if token_stored:
                    logger.info(
                        "OAuth tokens stored in cloud storage for user=%s*** provider=%s", user_id[:4], provider
                    )
                    session_data = {
                        "user_id": user_id,
                        "provider": provider,
                        "access_token": access_token,
                        "expires_at": int(utc_now().timestamp() + expires_in),
                        "created_at": utc_now().isoformat() + "Z",
                    }
                    session_stored = await oauth_manager.store_session(user_id, session_data)
                    if session_stored:
                        logger.info("Session stored in cloud storage for user=%s***", user_id[:4])
                    else:
                        logger.warning("Cloud session store failed for user=%s*** (DB already saved)", user_id[:4])
                else:
                    logger.warning("Cloud token store failed for user=%s*** (DB already saved)", user_id[:4])
        except Exception as e:
            logger.warning("Cloud storage save failed for user=%s***: %s (DB already saved)", user_id[:4], e)
        # NOTE: Semptify does NOT store user PII (email, name) in its database.
        # User data lives only in their cloud storage vault.
        # A user is "new" only if they had no existing_uid in state AND were not
        # matched to an existing DB account by provider subject during this callback.
        is_new_user = not state_data.get("existing_uid") and not matched_user

        # CRITICAL: Create User record in database before marking gate complete
        # The middleware checks for user existence and gate completion
        await create_or_update_user(
            db=db,
            user_id=user_id,
            provider=provider,
            storage_user_id=provider_subject,
        )

        await get_or_create_storage_config(db, user_id, provider)

        # Permanently record that storage authentication is complete.
        # This is the ProcessGroup exit gate: session saved + user row written = storage connected.
        # Canonical gate writer — single source for all gate writes.
        from app.modules.onboarding.gates import mark_gate as _mark_gate

        await _mark_gate(db, user_id, "storage_connected")

        # Seed capability defaults for this user if not already seeded.
        # Safe to call on every login — only inserts missing rows and never
        # reactivates an inactive revocation tombstone.
        # Use a nested transaction to prevent permission errors from affecting the main flow.
        try:
            from app.core.capabilities import seed_capability_defaults

            await db.begin_nested()
            await seed_capability_defaults(user_id, role, db)
            await db.commit()
        except Exception as _cap_err:
            logger.warning("Capability seeding skipped for %s: %s", user_id[:6], _cap_err)
            # Rollback the nested transaction only
            await db.rollback()

        # Cache token in-memory so vault_init (called seconds later) can find it.
        # Without this, get_current_user falls back to DB lookup which may race.
        from app.core.oauth_token_manager import OAuthToken, token_manager

        token_manager.store_token(
            user_id,
            OAuthToken(
                access_token=access_token,
                refresh_token=refresh_token or None,
                expires_at=utc_now() + timedelta(seconds=expires_in),
                provider=provider,
            ),
        )

        # Check the vault flag via the canonical reader — never read
        # completed_groups directly. Vault creation itself is owned by the
        # /onboarding/vault-setup three-step flow (folders → security wiring →
        # mandatory first document) so every build gets vault_checks audit rows
        # and the live write/read probe. A user who connected storage outside
        # onboarding is routed there below.
        from app.modules.onboarding.gates import check_gate as _check_gate

        vault_initialized = await _check_gate(db, user_id, "vault_initialized")

        # Determine landing page.
        return_to = state_data.get("return_to")

        if not vault_initialized:
            # Vault not initialized — redirect to 3-step vault setup pages
            # This prevents Cloudflare 504 timeout from synchronous vault creation
            vault_setup_stage = navigation.get_stage("vault_setup")
            landing = vault_setup_stage.path if vault_setup_stage else "/onboarding/vault-setup"
            logger.info(
                "Routing to vault-setup: vault_initialized=%s is_new=%s user=%s",
                vault_initialized,
                is_new_user,
                user_id[:6] + "***",
            )
        elif return_to:
            landing = return_to
        else:
            landing = await _route_user(user_id)

        logger.info(
            "OAuth callback complete: user=%s new=%s vault_initialized=%s landing=%s",
            user_id[:6] + "***" if user_id else "EMPTY",
            is_new_user,
            vault_initialized,
            landing,
        )

        # DEBUG: Verify user_id before setting cookie
        if not user_id:
            logger.error("CRITICAL: user_id is empty! Cannot set auth cookie.")
            raise HTTPException(status_code=500, detail="User ID missing after OAuth")

        # Use HTML meta refresh so cookies are committed before navigation.
        # 302 redirects can race with Set-Cookie processing in some browsers.
        landing_html = html_escape(landing, quote=True)
        html_content = f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8">
<meta http-equiv="refresh" content="0;url={landing_html}">
<title>Redirecting...</title>
</head><body><p>Redirecting to your dashboard...</p></body></html>"""

        response = HTMLResponse(content=html_content)
        set_auth_cookie(response, user_id, secure=request.url.scheme == "https")

        # NOTE: semdrive_provider cookie removed - provider is encoded in user_id
        # This simplifies to single cookie architecture (stateless)

        logger.info("Auth cookie set for user: %s, redirecting to %s", user_id[:6] + "***", landing)
        response.delete_cookie("semptify_redirect_loop_count")

        return response
    except HTTPException as exc:
        provider_status = None
        if isinstance(exc.detail, dict):
            raw_provider_status = exc.detail.get("provider_status")
            provider_status = raw_provider_status if isinstance(raw_provider_status, int) else None

        logger.warning(
            "OAuth callback HTTP error for provider=%s endpoint=oauth_callback status_code=%s detail_type=%s provider_status=%s",
            _oauth_provider_label(provider),
            exc.status_code,
            type(exc.detail).__name__,
            provider_status,
        )
        error_url = _oauth_error_url(_oauth_provider_label(provider), _oauth_callback_public_message(exc), state_return_to)

        # Use JavaScript redirect to avoid cross-origin blocking
        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <title>Redirecting...</title>
        </head>
        <body>
            <script>
                if (window.top !== window.self) {{
                    window.top.location.href = '{error_url}';
                }} else {{
                    window.location.href = '{error_url}';
                }}
            </script>
            <p>Redirecting...</p>
        </body>
        </html>
        """
        return HTMLResponse(content=html_content)
    except Exception as exc:
        logger.error(
            "OAuth callback unexpected error for provider=%s endpoint=oauth_callback %s",
            _oauth_provider_label(provider),
            safe_exception_log_details(exc),
        )
        error_url = _oauth_error_url(_oauth_provider_label(provider), OAUTH_CALLBACK_ERROR_MESSAGE, state_return_to)

        # Use JavaScript redirect to avoid cross-origin blocking
        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <title>Redirecting...</title>
        </head>
        <body>
            <script>
                if (window.top !== window.self) {{
                    window.top.location.href = '{error_url}';
                }} else {{
                    window.location.href = '{error_url}';
                }}
            </script>
            <p>Redirecting...</p>
        </body>
        </html>
        """
        return HTMLResponse(content=html_content)


# ============================================================================
# Token Exchange
# ============================================================================


async def _exchange_code(provider: str, code: str, redirect_uri: str) -> dict:
    """Exchange OAuth code for tokens."""
    config = OAUTH_CONFIGS[provider]

    async with httpx.AsyncClient() as client:
        if provider == "google_drive":
            response = await client.post(
                config["token_url"],
                data={
                    "code": code,
                    "client_id": _get_settings().google_drive_client_id,
                    "client_secret": _get_settings().google_drive_client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        elif provider == "dropbox":
            response = await client.post(
                config["token_url"],
                data={
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                },
                auth=(_get_settings().dropbox_app_key, _get_settings().dropbox_app_secret),
            )
        elif provider == "onedrive":
            response = await client.post(
                config["token_url"],
                data={
                    "code": code,
                    "client_id": _get_settings().onedrive_client_id,
                    "client_secret": _get_settings().onedrive_client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        else:
            raise HTTPException(status_code=400, detail="Provider not implemented")

        if response.status_code != 200:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "token_exchange_failed",
                    "message": OAUTH_CALLBACK_TOKEN_EXCHANGE_MESSAGE,
                    "provider_status": response.status_code,
                },
            )

        return response.json()


async def _fetch_oauth_identity(provider: str, access_token: str) -> dict:
    """
    Fetch provider-asserted account identity.

    First-run rule: OAuth token exchange is not enough by itself; we require
    successful provider identity lookup (userinfo/me/current_account) before
    we bind/create the Semptify user and proceed to vault provisioning.
    """
    config = OAUTH_CONFIGS.get(provider)
    if not config or not config.get("userinfo_url"):
        raise HTTPException(status_code=400, detail="OAuth identity endpoint unavailable")

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if provider == "dropbox":
                response = await client.post(
                    config["userinfo_url"],
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json",
                    },
                    content="null",
                )
            else:
                response = await client.get(
                    config["userinfo_url"],
                    headers={"Authorization": f"Bearer {access_token}"},
                )

        if response.status_code != 200:
            raise HTTPException(
                status_code=401,
                detail={
                    "error": "oauth_identity_failed",
                    "message": "OAuth identity verification failed with the storage provider.",
                },
            )

        payload = response.json()

        if provider == "google_drive":
            provider_subject = payload.get("id")
        elif provider == "dropbox":
            provider_subject = payload.get("account_id")
        elif provider == "onedrive":
            provider_subject = payload.get("id")
        else:
            provider_subject = None

        if not provider_subject:
            raise HTTPException(
                status_code=401,
                detail={
                    "error": "oauth_identity_missing_subject",
                    "message": "OAuth identity response did not include a provider subject id.",
                },
            )

        # SSOT PRIVACY: Only provider_subject is returned.
        # Email, name, and all PII remain at the provider; Semptify is stateless.
        return {
            "provider_subject": provider_subject,
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "oauth_identity_failed",
                "message": "Unable to verify storage account identity from OAuth provider.",
            },
        )


async def _vault_access_ready(
    user_id: str,
    provider: str,
    access_token: str,
    base_url: str,
) -> tuple[bool, str]:
    """Check whether vault is ready for function-token access (created + enabled)."""
    from app.core.vault_paths import PROVISIONING_FILE
    from app.services.storage import get_provider
    from app.services.storage.vault_manager import get_vault_manager

    try:
        storage = get_provider(provider, access_token=access_token)
        vault = get_vault_manager(storage, user_id, base_url)

        has_token = await vault.validate_token()
        if not has_token:
            return False, "vault_token_missing"

        try:
            state_bytes = await storage.download_file(PROVISIONING_FILE)
            state = json.loads(state_bytes.decode("utf-8"))
            if state.get("vault_enabled") is True and state.get("state") == "enabled":
                return True, "enabled"
            return False, "vault_not_enabled"
        except Exception:
            # Backward compatibility: older vaults may not have provisioning_state.json
            return True, "legacy_vault_token_valid"
    except Exception:
        return False, "vault_verification_failed"


# ============================================================================
# Session & Status Endpoints
# ============================================================================


@router.get("/rehome/{user_id}")
async def rehome_device(
    user_id: str,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Legacy GET rehome — RETIRED as a cookie-issuing path.

    Security fix (handoffs/rehome-auth-fix-spec-2026-12-09.md, Brad-approved):
    the old GET endpoint minted a valid auth cookie for anyone who knew a
    user_id — every check was server-side state, the requester proved nothing.
    GET rehome now NEVER sets a cookie. Recovery requires either the current
    Rehome.html bearer credential (POST /storage/rehome) or full OAuth
    reconnect, which proves control through the provider.
    """
    provider, _role, _unique = parse_user_id(user_id)
    provider_names = {"google_drive": "Google Drive", "dropbox": "Dropbox", "onedrive": "OneDrive"}
    provider_display = provider_names.get(provider, "your storage provider")
    return HTMLResponse(
        content=_error_html(
            "Use Your Rehome File",
            f"This link can't reconnect your device anymore. Open the current Rehome.html "
            f"inside your {provider_display} Semptify5.0 folder and click Connect This Device. "
            "If the file is missing or out of date, reconnect your storage account instead.",
        ),
        status_code=410,
    )


async def _rehome_load_verified_context(
    db: AsyncSession,
    request: Request,
    user_id: str,
    provider: str,
) -> tuple[dict | None, HTMLResponse | None]:
    """Shared rehome validation: identity, session, provider token, vault.

    Returns (context, None) on success or (None, error_response) on failure.
    NEVER issues a cookie — that happens only at the confirm step.
    """
    from app.services.storage.vault_manager import get_vault_manager

    parsed_provider, _role, unique = parse_user_id(user_id)
    if not parsed_provider or not unique:
        return None, HTMLResponse(
            content=_error_html(
                "Invalid Account", "The account ID is invalid. Please try again from your cloud storage."
            ),
            status_code=400,
        )
    if provider != parsed_provider:
        return None, HTMLResponse(
            content=_error_html("Invalid Account", "The account and storage provider do not match."),
            status_code=400,
        )

    provider_names = {"google_drive": "Google Drive", "dropbox": "Dropbox", "onedrive": "OneDrive"}
    provider_display = provider_names.get(provider, provider)

    session = await get_session_from_db(db, user_id)
    if not session:
        return None, HTMLResponse(
            content=_error_html(
                "Session Not Found",
                f"No active session found. Please reconnect your {provider_display} account to restore access.",
            ),
            status_code=401,
        )

    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    if not access_token:
        return None, HTMLResponse(
            content=_error_html(
                "Invalid Session", "Session exists but has no access token. Please reconnect your storage."
            ),
            status_code=401,
        )

    is_valid = await validate_token_with_provider(provider, access_token)
    if not is_valid:
        if refresh_token:
            new_token_data = await refresh_access_token(db, user_id, provider, refresh_token)
            if new_token_data:
                access_token = new_token_data.get("access_token")
                is_valid = True
            else:
                return None, HTMLResponse(
                    content=_error_html(
                        "Token Expired",
                        f"Your {provider_display} session has expired and could not be refreshed. Please reconnect.",
                    ),
                    status_code=401,
                )
        else:
            return None, HTMLResponse(
                content=_error_html("Token Expired", f"Your {provider_display} session has expired. Please reconnect."),
                status_code=401,
            )

    try:
        from app.services.storage import get_provider

        storage = get_provider(provider, access_token=access_token)
        vault = get_vault_manager(storage, user_id, str(request.base_url).rstrip("/"))

        if not await vault.validate_token():
            return None, HTMLResponse(
                content=_error_html(
                    "Vault Not Found", "Your vault could not be found in cloud storage. Please complete initial setup."
                ),
                status_code=404,
            )

        from app.core.vault_paths import REHOME_FILE

        try:
            raw_record = await storage.download_file(REHOME_FILE)
            record = json.loads(raw_record.decode("utf-8"))
        except Exception:
            return None, HTMLResponse(
                content=_error_html(
                    "Recovery Not Set Up",
                    "This vault does not have a current recovery credential. Please reconnect your storage "
                    "account — once you are signed in, regenerating Rehome.html restores file-based recovery.",
                ),
                status_code=404,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Rehome: vault verification error for user=%s***: %s", user_id[:4], e)
        return None, HTMLResponse(
            content=_error_html(
                "Verification Failed",
                f"Could not verify your vault in {provider_display}. Please try again or reconnect.",
            ),
            status_code=500,
        )

    return (
        {
            "session": session,
            "access_token": access_token,
            "vault": vault,
            "record": record,
            "provider_display": provider_display,
        },
        None,
    )


@router.post("/rehome")
async def rehome_submit(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Rehome step 1 — capability proof. Called by the form inside Rehome.html.

    Validates the bearer capability against the hash record in the vault,
    then returns a confirmation page. NEVER issues a cookie here — the first
    POST cannot be a cookie-issuing primitive or cross-site forms could
    silently log victims into attacker accounts (login CSRF).
    """
    from app.core.rehome import (
        mint_rehome_ticket,
        validate_rehome_record,
        verify_rehome_capability,
    )

    form = await request.form()
    user_id = str(form.get("user_id") or "")
    provider = str(form.get("provider") or "")
    capability = str(form.get("rehome_capability") or "")

    context, error = await _rehome_load_verified_context(db, request, user_id, provider)
    if error is not None:
        return error

    record = context["record"]
    if not validate_rehome_record(record, user_id, provider):
        logger.warning("Rehome: malformed/mismatched rehome record for user=%s***", user_id[:4])
        return HTMLResponse(
            content=_error_html(
                "Recovery File Outdated",
                "Your Rehome.html does not match this vault's recovery record. Sign in with your storage "
                "account and regenerate Rehome.html, then use the new file.",
            ),
            status_code=403,
        )

    if not verify_rehome_capability(record, capability):
        logger.warning("Rehome: capability mismatch for user=%s***", user_id[:4])
        return HTMLResponse(
            content=_error_html(
                "Recovery File Outdated",
                "This Rehome.html is no longer valid — a newer one was created. Use the current file in "
                "your Semptify5.0 folder, or reconnect your storage account.",
            ),
            status_code=403,
        )

    # Capability proven. Mint the short-lived confirmation ticket — no cookie yet.
    device_id = secrets.token_urlsafe(16)
    ticket = mint_rehome_ticket(user_id, provider, device_id)

    from html import escape as _esc

    _p, role, _u = parse_user_id(user_id)
    masked_id = (user_id[:4] + "...") if len(user_id) > 4 else user_id
    confirm_html = f"""<!DOCTYPE html>
<html>
<head>
    <title>Confirm Connection</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
            color: #f8fafc;
            display: flex; align-items: center; justify-content: center;
            min-height: 100vh; margin: 0; padding: 20px;
        }}
        .box {{
            background: #1e293b; padding: 40px; border-radius: 20px;
            text-align: center; max-width: 450px; width: 100%;
            box-shadow: 0 25px 50px rgba(0,0,0,0.5); border: 1px solid #334155;
        }}
        h1 {{ color: #f8fafc; margin-bottom: 15px; font-size: 1.6rem; }}
        .info {{
            background: #334155; padding: 20px; border-radius: 12px;
            margin: 25px 0; text-align: left;
        }}
        .row {{ display: flex; justify-content: space-between; padding: 10px 0; border-bottom: 1px solid #475569; }}
        .row:last-child {{ border-bottom: none; }}
        .label {{ color: #94a3b8; }}
        .value {{ font-weight: 600; }}
        .warn {{
            background: rgba(245,158,11,0.12); color: #f59e0b;
            padding: 12px; border-radius: 8px; font-size: 0.85rem; margin-bottom: 20px;
        }}
        .btn {{
            width: 100%; padding: 16px 30px; font-size: 1.1rem; font-weight: 600;
            border: none; border-radius: 12px; cursor: pointer;
            background: linear-gradient(135deg, #3b82f6, #8b5cf6); color: white;
        }}
        .btn:hover {{ transform: translateY(-2px); box-shadow: 0 10px 30px rgba(59,130,246,0.4); }}
    </style>
</head>
<body>
    <div class="box">
        <h1>Connect this device?</h1>
        <p style="color:#94a3b8;">You are about to connect this browser to the account below.</p>
        <div class="info">
            <div class="row">
                <span class="label">Storage</span>
                <span class="value">{_esc(context["provider_display"])}</span>
            </div>
            <div class="row">
                <span class="label">Account Type</span>
                <span class="value" style="text-transform: capitalize;">{_esc(role or "User")}</span>
            </div>
            <div class="row">
                <span class="label">Account</span>
                <span class="value" style="font-family: monospace;">{_esc(masked_id)}</span>
            </div>
        </div>
        <div class="warn">Only continue if you opened your own Rehome.html from your own storage.</div>
        <form method="post" action="/storage/rehome/confirm">
            <input type="hidden" name="rehome_ticket" value="{_esc(ticket, quote=True)}">
            <button type="submit" class="btn">Yes, Connect This Device</button>
        </form>
    </div>
</body>
</html>"""
    return HTMLResponse(content=confirm_html)


@router.post("/rehome/confirm")
async def rehome_confirm(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Rehome step 2 — the ONLY cookie-issuing rehome path.

    Verifies the signed 5-minute ticket from step 1, re-validates session,
    record presence, and vault, registers the device exactly once, then sets
    the auth cookie on the final response.
    """
    from app.core.rehome import validate_rehome_record, verify_rehome_ticket
    from app.modules.onboarding.gates import mark_gate

    form = await request.form()
    ticket = str(form.get("rehome_ticket") or "")
    payload = verify_rehome_ticket(ticket)
    if payload is None:
        return HTMLResponse(
            content=_error_html(
                "Confirmation Expired",
                "The confirmation expired or was invalid. Open your Rehome.html and try again.",
            ),
            status_code=403,
        )

    user_id = str(payload["uid"])
    provider = str(payload["provider"])
    device_id = str(payload["device_id"])

    context, error = await _rehome_load_verified_context(db, request, user_id, provider)
    if error is not None:
        return error

    # Catch rotation/deletion during the confirmation window.
    if not validate_rehome_record(context["record"], user_id, provider):
        return HTMLResponse(
            content=_error_html(
                "Recovery Changed",
                "The recovery credential changed while confirming. Open the current Rehome.html and try again.",
            ),
            status_code=403,
        )

    vault = context["vault"]
    user_agent = request.headers.get("User-Agent", "Unknown")
    await vault.register_device(device_id, "Rehomed Device", user_agent)
    logger.info("Rehome: device registered for user=%s*** device_id=%s", user_id[:4], device_id[:8])

    try:
        await mark_gate(db, user_id, "storage_connected")
    except Exception as e:
        logger.warning("Rehome: failed to mark storage_connected gate for user=%s***: %s", user_id[:4], e)

    success_html = f"""<!DOCTYPE html>
<html>
<head>
    <title>Reconnected!</title>
    <meta http-equiv="refresh" content="2;url=/welcome">
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
            color: #f8fafc;
            display: flex; align-items: center; justify-content: center;
            min-height: 100vh; margin: 0;
        }}
        .box {{
            background: #1e293b; padding: 50px; border-radius: 20px;
            text-align: center; max-width: 450px;
            box-shadow: 0 25px 50px rgba(0,0,0,0.5);
        }}
        h1 {{ color: #10b981; margin-bottom: 15px; }}
        .redirect {{ color: #94a3b8; font-size: 0.9rem; margin-top: 20px; }}
    </style>
</head>
<body>
    <div class="box">
        <h1>Welcome Home!</h1>
        <p>This device is now connected to your Semptify account on {context["provider_display"]}.</p>
        <p class="redirect">Taking you to your dashboard...</p>
    </div>
</body>
</html>"""

    final = HTMLResponse(content=success_html)
    set_auth_cookie(final, user_id, secure=request.url.scheme == "https")
    logger.info("Rehome: auth cookie set for user=%s***", user_id[:4])
    return final


def _error_html(title: str, message: str) -> str:
    """Generate error HTML page."""
    return f"""<!DOCTYPE html>
<html>
<head><title>Error - {title}</title>
<style>
    body {{ font-family: sans-serif; background: #0f172a; color: #f8fafc;
           display: flex; align-items: center; justify-content: center;
           min-height: 100vh; margin: 0; }}
    .box {{ background: #1e293b; padding: 40px; border-radius: 16px; text-align: center; max-width: 400px; }}
    h1 {{ color: #ef4444; margin-bottom: 15px; }}
    p {{ color: #94a3b8; }}
    a {{ color: #3b82f6; }}
</style>
</head>
<body>
    <div class="box">
        <h1>◆ {title}</h1>
        <p>{message}</p>
        <p style="margin-top: 20px;"><a href="/storage/providers">▸ Try again</a></p>
    </div>
</body>
</html>"""


@router.get("/sync/{user_id}")
async def sync_device_legacy(user_id: str, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """
    Legacy sync endpoint - redirects to rehome.
    Kept for backwards compatibility with old Semptify_Sync.html files.
    """
    return await rehome_device(user_id, request, response, db)


@router.get("/status")
async def get_status(
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Get current auth status for the verified storage identity cookie.
    Returns provider, role, and access token for API calls.
    Automatically refreshes expired tokens if possible.
    """
    user_id = _verified_cookie_user_id(semptify_uid)
    logger.info("◆ /storage/status called - verified user: %s", user_id[:4] + "***" if user_id else "None")
    if not user_id:
        if semptify_uid:
            return {"authenticated": False, "reason": "invalid_cookie"}
        return {"authenticated": False}

    # Use get_valid_session which handles token refresh automatically
    session = await get_valid_session(db, user_id, auto_refresh=True)
    logger.info(f"◆ Session lookup result: {bool(session)}")

    if not session:
        # Have cookie but no active/valid session - need to re-auth
        provider, role, _ = parse_user_id(user_id)
        return {
            "authenticated": False,
            "user_id": user_id,
            "provider": provider,
            "role": role,
            "needs_reauth": True,
            "reason": "token_expired_or_invalid",
        }

    provider, role, _ = parse_user_id(user_id)
    return {
        "authenticated": True,
        "user_id": user_id,
        "provider": provider,
        "role": role,
        "access_token": session["access_token"],
        "expires_at": session.get("expires_at"),
    }


@router.get("/session")
async def get_session_info(
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """Get session info for the verified storage identity cookie (without sensitive access token)."""
    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        if semptify_uid:
            return {"authenticated": False, "reason": "invalid_cookie"}
        return {"authenticated": False}

    provider, role, _ = parse_user_id(user_id)
    raw_session = await get_session_from_db(db, user_id)
    valid_session = await get_valid_session(db, user_id, auto_refresh=False)

    return {
        "authenticated": valid_session is not None,
        "user_id": user_id,
        "provider": provider,
        "role": role,
        "provider_name": {
            "google_drive": "Google Drive",
            "dropbox": "Dropbox",
            "onedrive": "OneDrive",
        }.get(provider, provider),
        "role_name": role.title() if role else None,
        "expires_at": raw_session.get("expires_at") if raw_session else None,
        "needs_reauth": raw_session is not None and valid_session is None,
        "session_present": raw_session is not None,
    }


# ============================================================================
# Returning User Reconnect API
# ============================================================================


@router.post("/api/user/lookup")
async def lookup_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Look up user by provider for returning user reconnect.

    Semptify does not store email — email-based lookup is not supported.
    Request body: {"provider": "google_drive"}
    Response: {"found": true, "oauth_required": true} OR {"found": false}
    """
    try:
        data = await request.json()

        if not data:
            return {"found": False, "error": "No data provided"}

        # Lookup by provider (user selects their provider to re-authenticate)
        if "provider" in data and data["provider"]:
            # User selected a provider - they'll need to OAuth to identify themselves
            # Store preference and return redirect info
            return {
                "found": True,
                "oauth_required": True,
                "provider": data["provider"],
                "message": "Please authenticate with your storage provider",
            }

        return {"found": False}

    except Exception as e:
        logger.error(f"◆ Error in lookup_user: {e}")
        return {"found": False, "error": "Lookup failed"}


@router.post("/api/session/restore")
async def restore_session(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Restore user session after reconnect.

    Request body: {"user_id": "usr_..."}
    Response: {"success": true, "redirect_url": "/tenant/dashboard"} OR
              {"oauth_required": true, "oauth_url": "/storage/providers?..."}
    """
    try:
        data = await request.json()
        user_id = data.get("user_id")

        if not user_id:
            return {"success": False, "error": "No user_id provided"}

        # Parse user_id to get provider and role
        from app.core.user_id import parse_user_id

        provider, role, provider_account_id = parse_user_id(user_id)

        # Check for existing valid session in DB — module-local function
        # (the old `from app.services.storage import get_valid_session` targeted
        # a symbol that does not exist there; this endpoint was silently broken
        # before the security retirement).
        session = await get_valid_session(db, user_id, auto_refresh=True)

        if session:
            # SECURITY (2026-12-09, same class as the rehome hole): this endpoint
            # used to mint an auth cookie for anyone who POSTed a user_id that had
            # a live server-side session — no proof of anything. Server-side state
            # is never proof. Session restoration now ALWAYS requires fresh
            # cryptographic proof: the rehome capability flow or OAuth reconnect.
            logger.warning(
                "session/restore cookie path retired — refused user=%s***",
                user_id[:4],
            )
            return {
                "success": False,
                "oauth_required": True,
                "oauth_url": f"/storage/providers?user_id={user_id}",
                "message": "Please re-authenticate with your storage provider, or use your Rehome.html file.",
            }

        # No valid session - need OAuth re-authentication
        # NOTE: Do NOT set return_to here - let OAuth callback use route_user() to determine landing
        return {
            "success": False,
            "oauth_required": True,
            "oauth_url": f"/storage/providers?user_id={user_id}",
            "message": "Storage connection needs renewal",
        }

    except Exception as e:
        logger.error(f"◆ Error in restore_session: {e}")
        return {"success": False, "error": "Session restoration failed"}


@router.post("/prepare-reconnect")
async def prepare_reconnect(
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Ensure stale persistent sessions are fully disconnected before reconnect.
    This endpoint clears cache + DB session rows only when token is invalid and cannot refresh.
    """
    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        return {
            "ready_for_reconnect": True,
            "state": "disconnected",
            "message": "No valid session cookie found.",
        }

    session = await get_session_from_db(db, user_id)
    if not session:
        return {
            "ready_for_reconnect": True,
            "state": "disconnected",
            "message": "No persistent session found.",
        }

    provider = session.get("provider")
    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")

    is_valid = await validate_token_with_provider(provider, access_token)
    if is_valid:
        return {
            "ready_for_reconnect": False,
            "state": "connected",
            "message": "Session is still valid. Reconnect not required.",
            "provider": provider,
        }

    refreshed = None
    if refresh_token:
        refreshed = await refresh_access_token(db, user_id, provider, refresh_token)

    if refreshed:
        return {
            "ready_for_reconnect": False,
            "state": "refreshed",
            "message": "Token was refreshed. Reconnect not required.",
            "provider": provider,
        }

    # Fully disconnect stale state so OAuth reconnect can proceed cleanly.
    result = await db.execute(select(SessionModel).where(SessionModel.user_id == user_id))
    session_row = result.scalar_one_or_none()
    if session_row:
        await db.delete(session_row)
        await db.commit()

    await invalidate_function_access_tokens(user_id, db=db)

    return {
        "ready_for_reconnect": True,
        "state": "disconnected_stale",
        "message": "Stale session cleared. OAuth reconnect can proceed.",
        "provider": provider,
        "needs_reauth": True,
    }


@router.post("/function-token/issue")
async def issue_function_token(
    request: Request,
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """Issue short-lived function access token after verifying cookie + vault readiness."""
    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    session = await get_valid_session(db, user_id, auto_refresh=True)
    if not session:
        raise HTTPException(status_code=401, detail="Session expired or invalid")

    provider = session.get("provider")
    access_token = session.get("access_token")
    base_url = str(request.base_url).rstrip("/")
    ready, reason = await _vault_access_ready(
        user_id=user_id,
        provider=provider,
        access_token=access_token,
        base_url=base_url,
    )

    if not ready:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "vault_not_ready",
                "reason": reason,
                "message": "Vault is not ready for function access yet",
            },
        )

    token_payload = await issue_function_access_token(
        user_id,
        context={
            "provider": provider,
            "reason": "vault_functions",
            "scopes": ["overlay:read", "overlay:write"],
            "document_ids": ["*"],
        },
        db=db,
    )
    return {
        "success": True,
        "token": token_payload["token"],
        "expires_at": token_payload["expires_at"],
        "reverify_in_seconds": token_payload["reverify_in_seconds"],
    }


@router.get("/function-token/verify")
async def verify_function_token_endpoint(
    request: Request,
    refresh: bool = Query(True),
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """Verify (and optionally refresh) short-lived function access token validity."""
    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        reason = "invalid_cookie" if semptify_uid else "no_cookie"
        return {"valid": False, "reason": reason, "needs_reauth": True}

    # Cookie/session must still be valid for token to be trusted.
    session = await get_valid_session(db, user_id, auto_refresh=True)
    if not session:
        return {"valid": False, "reason": "session_invalid", "needs_reauth": True}

    token_value = request.headers.get("X-Function-Token")
    if not token_value:
        return {"valid": False, "reason": "token_missing", "needs_reauth": False}

    result = await verify_function_access_token(user_id, token_value, refresh=refresh, db=db)
    result["needs_reauth"] = False
    return result


@router.post("/validate")
async def validate_and_refresh_token(
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Validate current access token and refresh if needed.
    Returns detailed status about token validity.
    """
    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        return {
            "valid": False,
            "reason": "invalid_cookie" if semptify_uid else "no_session",
            "message": "No valid session cookie found",
        }

    # First get raw session without auto-refresh
    session = await get_session_from_db(db, user_id)
    if not session:
        return {
            "valid": False,
            "reason": "no_session",
            "message": "No session found in database",
        }

    provider = session.get("provider")
    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    expires_at = session.get("expires_at")

    # Check if token is expired
    token_expired = False
    if expires_at:
        if isinstance(expires_at, str):
            expires_at_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        else:
            expires_at_dt = expires_at
        # Ensure expires_at_dt is timezone-aware (assume UTC if naive)
        if expires_at_dt.tzinfo is None:
            expires_at_dt = expires_at_dt.replace(tzinfo=UTC)
        token_expired = utc_now() >= expires_at_dt

    # Validate with provider
    is_valid = await validate_token_with_provider(provider, access_token)

    if is_valid and not token_expired:
        return {
            "valid": True,
            "provider": provider,
            "expires_at": expires_at,
            "message": "Token is valid",
        }

    # Token is invalid or expired - try to refresh
    if refresh_token:
        new_token_data = await refresh_access_token(db, user_id, provider, refresh_token)
        if new_token_data:
            return {
                "valid": True,
                "refreshed": True,
                "provider": provider,
                "expires_at": new_token_data["expires_at"].isoformat(),
                "message": "Token was expired but successfully refreshed",
            }

    # Could not refresh
    return {
        "valid": False,
        "reason": "token_invalid",
        "has_refresh_token": bool(refresh_token),
        "provider": provider,
        "message": "Token is invalid and could not be refreshed. Please re-authenticate.",
    }



# ============================================================================
# Logout
# ============================================================================


@router.get("/logout-reset", response_class=HTMLResponse)
async def logout_reset(response: Response):
    """
    GET endpoint to clear a stale semptify_uid cookie and redirect to provider selection.
    Used when a user has a cookie that no longer has a matching DB record.
    """
    providers_stage = navigation.get_stage("providers")
    providers_path = providers_stage.path if providers_stage else "/storage/providers"
    redirect = ssot_redirect(providers_path, context="logout_reset")
    redirect.delete_cookie(COOKIE_USER_ID)
    redirect.delete_cookie("semptify_redirect_loop_count")
    return redirect


@router.post("/logout")
async def logout(
    response: Response,
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """Clear session and cookie."""
    user_id = _verified_cookie_user_id(semptify_uid)
    if user_id:
        await invalidate_function_access_tokens(user_id, db=db)
        # Remove from database
        result = await db.execute(select(SessionModel).where(SessionModel.user_id == user_id))
        session_row = result.scalar_one_or_none()
        if session_row:
            await db.delete(session_row)
            await db.commit()

    response.delete_cookie(COOKIE_USER_ID)
    return {"success": True}


@router.post("/regenerate-rehome")
async def regenerate_rehome(
    request: Request,
    semptify_uid: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Regenerate the Rehome.html file in user's cloud storage.
    This is useful if the file is missing or was deleted.
    """
    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    session = await get_valid_session(db, user_id, auto_refresh=True)
    if not session:
        raise HTTPException(status_code=401, detail="Session expired")

    provider = session.get("provider")
    access_token = session.get("access_token")
    base_url = str(request.base_url).rstrip("/")

    try:
        from app.services.storage import get_provider
        from app.services.storage.vault_manager import get_vault_manager

        storage = get_provider(provider, access_token=access_token)
        vault = get_vault_manager(storage, user_id, base_url)

        success = await vault.regenerate_rehome_file()

        if success:
            return {"success": True, "message": "Rehome.html file regenerated successfully in your cloud storage"}
        else:
            return {
                "success": False,
                "message": "Failed to regenerate rehome file. Check that your vault is properly initialized.",
            }
    except Exception as e:
        return {"success": False, "message": f"Error regenerating rehome file: {str(e)}"}


# ============================================================================
# Legal Integrity Endpoints
# ============================================================================


@router.post("/integrity/hash")
async def hash_document_content(
    content: bytes = b"",
    semptify_uid: str | None = Cookie(None),
):
    """
    Create SHA-256 hash of document content.
    This hash can be used to verify document hasn't been tampered with.
    Returns court-admissible cryptographic fingerprint.
    """
    from app.services.storage.legal_integrity import create_notarized_timestamp, hash_document

    if not content:
        raise HTTPException(status_code=400, detail="No content provided")

    doc_hash = hash_document(content)
    timestamp = await create_notarized_timestamp()

    return {
        "hash": doc_hash,
        "algorithm": "SHA-256",
        "timestamp": timestamp,
        "user_id": _verified_cookie_user_id(semptify_uid),
        "legal_note": "This hash is a cryptographic fingerprint that uniquely identifies this document. Any modification to the document will produce a different hash.",
    }


@router.post("/integrity/proof")
async def create_document_proof(
    content: bytes = b"",
    action: str = "upload",
    semptify_uid: str | None = Cookie(None),
):
    """
    Create complete cryptographic proof for a document.
    Includes hash, timestamp, and signature suitable for court submission.
    """
    from app.services.storage.legal_integrity import get_legal_integrity

    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")

    if not content:
        raise HTTPException(status_code=400, detail="No content provided")

    integrity = get_legal_integrity(user_id)
    proof = await integrity.create_document_proof(content, action)

    return {
        "proof": proof.to_dict(),
        "verification_url": f"/storage/integrity/verify/{proof.proof_id}",
        "legal_note": "This proof provides court-admissible evidence of document authenticity and timestamp.",
    }


@router.post("/integrity/verify")
async def verify_document_integrity(
    content: bytes = b"",
    proof_data: dict | None = None,
    semptify_uid: str | None = Cookie(None),
):
    """
    Verify document against its proof.
    Returns detailed verification report suitable for court presentation.
    """
    from app.services.storage.legal_integrity import DocumentProof, get_legal_integrity

    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")

    if proof_data is None:
        proof_data = {}

    if not content or not proof_data:
        raise HTTPException(status_code=400, detail="Content and proof required")

    try:
        proof = DocumentProof.from_dict(proof_data)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid proof format: {e}")

    integrity = get_legal_integrity(user_id)
    verification = integrity.verify_document(content, proof)

    return verification


@router.get("/integrity/timestamp")
async def get_legal_timestamp():
    """
    Get current legal timestamp with cryptographic proof.
    Can be used to prove when an action occurred.
    """
    from app.services.storage.legal_integrity import create_notarized_timestamp

    return await create_notarized_timestamp()


# ============================================================================
# Certificate Generation Endpoints
# ============================================================================


@router.post("/certificate/generate")
async def generate_certificate(
    request: Request,
    document_name: str = "Uploaded Document",
    semptify_uid: str | None = Cookie(None),
):
    """
    Generate a legal verification certificate for a document.

    Upload a document and receive:
    - Certificate data (JSON)
    - Printable HTML certificate
    - Plain text certificate
    - Cryptographic proof

    The certificate can be printed and attached to court filings.
    """
    from app.services.storage.certificate_generator import quick_certificate

    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")

    # Read document from request body
    content = await request.body()
    if not content:
        raise HTTPException(status_code=400, detail="No document content provided")

    base_url = str(request.base_url).rstrip("/")

    result = await quick_certificate(
        document_content=content,
        document_name=document_name,
        user_id=user_id,
        base_url=base_url,
    )

    return {
        "success": True,
        "certificate_id": result["certificate"]["certificate_id"],
        "verification_code": result["certificate"]["verification_code"],
        "certificate": result["certificate"],
        "proof": result["proof"],
    }


@router.post("/certificate/html")
async def generate_certificate_html_endpoint(
    request: Request,
    document_name: str = "Uploaded Document",
    semptify_uid: str | None = Cookie(None),
):
    """
    Generate printable HTML certificate.
    Returns HTML that can be printed or saved as PDF.
    """
    from app.services.storage.certificate_generator import quick_certificate

    user_id = _verified_cookie_user_id(semptify_uid)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")

    content = await request.body()
    if not content:
        raise HTTPException(status_code=400, detail="No document content provided")

    base_url = str(request.base_url).rstrip("/")

    result = await quick_certificate(
        document_content=content,
        document_name=document_name,
        user_id=user_id,
        base_url=base_url,
    )

    return HTMLResponse(content=result["html"])


@router.get("/certificate/verify/{certificate_id}")
async def verify_certificate(
    certificate_id: str,
    code: str | None = None,
):
    """
    Verify a certificate by ID.
    This is the endpoint that QR codes and verification links point to.
    """
    # In a full implementation, we would look up the certificate from storage
    # For now, return verification instructions

    return HTMLResponse(
        content=f"""<!DOCTYPE html>
<html>
<head>
    <title>Certificate Verification - {certificate_id}</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #1e3a5f 0%, #2d5a87 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            margin: 0;
            color: white;
        }}
        .box {{
            background: white;
            color: #1a1a1a;
            padding: 40px;
            border-radius: 16px;
            max-width: 500px;
            text-align: center;
            box-shadow: 0 20px 60px rgba(0,0,0,0.3);
        }}
        .icon {{ font-size: 4rem; margin-bottom: 20px; }}
        h1 {{ color: #1e3a5f; margin-bottom: 10px; }}
        .cert-id {{
            font-family: monospace;
            background: #f0f4f8;
            padding: 10px 20px;
            border-radius: 8px;
            margin: 20px 0;
            font-size: 14px;
        }}
        .code {{
            font-family: monospace;
            font-size: 24px;
            color: #1e3a5f;
            letter-spacing: 2px;
            margin: 20px 0;
        }}
        .status {{
            background: #dcfce7;
            color: #166534;
            padding: 15px;
            border-radius: 8px;
            margin-top: 20px;
        }}
        .info {{
            font-size: 14px;
            color: #666;
            margin-top: 20px;
        }}
    </style>
</head>
<body>
    <div class="box">
        <div class="icon">◆</div>
        <h1>Certificate Verification</h1>
        <div class="cert-id">{certificate_id}</div>
        {'<div class="code">Code: ' + code + "</div>" if code else ""}
        <div class="status">
            ● Certificate format is valid
        </div>
        <div class="info">
            To fully verify this certificate, the original document must be
            re-hashed and compared against the stored cryptographic fingerprint.
            <br><br>
            Contact the document owner to obtain the original file for verification.
        </div>
    </div>
</body>
</html>"""
    )
