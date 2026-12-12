"""
Automatic Token Refresh - Silent Background Reconnect

This module provides silent background token refresh for returning users.
If refresh succeeds, the user stays on their current page.
If refresh fails, the user is redirected to full reauth flow.

Contract:
- Minimal user interaction (silent background refresh)
- Session preservation (user stays on current page)
- Fallback to full reauth only when refresh fails
"""

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session_factory
from app.core.key_derivation import decrypt_value
from app.core.log_redaction import safe_exception_log_details
from app.core.oauth_token_manager import OAuthToken, token_manager
from app.core.user_id import parse_user_id
from app.core.utc import utc_now
from app.models.models import Session as SessionModel

logger = logging.getLogger(__name__)

# Track recent refresh failures per user so a single request does not repeatedly
# hit the provider when a refresh token is expired or the network is down.
# This is in-process only, which is sufficient because repeated calls within one
# request share the same process and the same root failure.
_refresh_failures: dict[str, datetime] = {}
_REFRESH_COOLDOWN_SECONDS = 30


class RefreshResult:
    """Result of a token refresh attempt."""

    SUCCESS = "success"
    NO_REFRESH_TOKEN = "no_refresh_token"
    REFRESH_FAILED = "refresh_failed"
    USER_NOT_FOUND = "user_not_found"
    PROVIDER_ERROR = "provider_error"
    TOKEN_CORRUPT = "token_corrupt"


async def ensure_valid_token(user_id: str, db: AsyncSession | None = None) -> tuple[bool, OAuthToken | None, str]:
    """
    Ensure the user has a valid access token, refreshing if needed.

    Returns:
        (is_valid, token, status_code)
        - is_valid: True if token is valid (fresh or refreshed)
        - token: The valid OAuthToken, or None if unavailable
        - status_code: One of RefreshResult constants
    """
    # Check in-memory cache first
    cached_token = token_manager.get_token(user_id)
    if cached_token and not cached_token.is_expired():
        logger.debug(f"Token valid in cache for user {user_id[:6]}***")
        return True, cached_token, RefreshResult.SUCCESS

    # Avoid hammering the provider with repeated refresh attempts in the same
    # request or across rapid sequential calls. A recent failure means the
    # refresh token is stale or the provider is unreachable.
    last_failure = _refresh_failures.get(user_id)
    if last_failure and (utc_now() - last_failure).total_seconds() < _REFRESH_COOLDOWN_SECONDS:
        logger.debug(f"Skipping token refresh for {user_id[:6]}*** — recent failure within cooldown")
        return False, None, RefreshResult.REFRESH_FAILED

    # Token not in cache or expired - try to refresh from DB
    if not db:
        factory = get_session_factory()
        async with factory() as session:
            is_valid, token, status = await _refresh_from_db(user_id, session)
    else:
        is_valid, token, status = await _refresh_from_db(user_id, db)

    # Record recent failures so the same request does not retry repeatedly.
    if is_valid and status == RefreshResult.SUCCESS:
        _refresh_failures.pop(user_id, None)
    else:
        _refresh_failures[user_id] = utc_now()
    return is_valid, token, status


def _try_decrypt(
    encrypted: str | None,
    user_id: str,
    label: str,
    key_version: int | None = None,
) -> tuple[str | None, Exception | None]:
    """Try to decrypt a token and return a user-safe result.

    Returns (value, None) on success or (None, exception) on failure.
    A total failure means the stored token is unreadable under every valid
    key version — the user must reconnect.
    """
    if not encrypted:
        return None, None

    try:
        return decrypt_value(encrypted, user_id, key_version=key_version), None
    except Exception as e:
        logger.warning(
            "Failed to decrypt %s for user %s***: %s",
            label,
            user_id[:6],
            safe_exception_log_details(e),
        )
        return None, e


async def _refresh_from_db(user_id: str, db: AsyncSession) -> tuple[bool, OAuthToken | None, str]:
    """
    Load refresh token from DB and attempt async refresh.

    This uses the async provider-specific refresh path in storage/router.py
    instead of the synchronous token_manager.refresh_token_if_needed(). The
    synchronous path blocks the async event loop and causes timeouts / reconnect
    loops under uvicorn (especially on Render free-tier spin-down).
    """
    try:
        # Get session from DB (not User - sessions store the tokens)
        result = await db.execute(select(SessionModel).where(SessionModel.user_id == user_id))
        session_row = result.scalar_one_or_none()

        if not session_row:
            logger.warning(f"Session {user_id[:6]}*** not found in DB")
            return False, None, RefreshResult.USER_NOT_FOUND

        # Decrypt refresh token. If the stored token is unreadable, the
        # encryption key has changed and the only safe recovery is to have the
        # tenant reconnect through OAuth. Do not continue to provider refresh
        # with a corrupt token.
        refresh_token, refresh_error = _try_decrypt(
            session_row.refresh_token_encrypted, user_id, "refresh token",
            key_version=session_row.key_version,
        )
        if refresh_error:
            return False, None, RefreshResult.TOKEN_CORRUPT
        if not refresh_token:
            logger.warning(f"No refresh token for user {user_id[:6]}***")
            return False, None, RefreshResult.NO_REFRESH_TOKEN

        # Parse provider from user_id
        provider, role, unique = parse_user_id(user_id)
        if not provider:
            logger.error(f"Could not parse provider from user_id {user_id[:6]}***")
            return False, None, RefreshResult.PROVIDER_ERROR

        # Decrypt access token. If it is unreadable but the refresh token is
        # valid, we can recover by treating the token as expired and asking the
        # provider for a fresh access token.
        access_token, access_error = _try_decrypt(
            session_row.access_token_encrypted, user_id, "access token",
            key_version=session_row.key_version,
        )
        force_expired = bool(access_error)
        if access_error:
            # Force a provider refresh with the valid refresh token.
            access_token = ""

        # Normalize naive expires_at to UTC so token.is_expired() does not crash
        # comparing aware and naive datetimes (SQLite returns naive datetimes).
        expires_at = session_row.expires_at
        if force_expired or not expires_at:
            # Access token is unreadable or missing — make the token immediately
            # expired so we go straight to provider refresh instead of returning
            # an empty token as "valid".
            expires_at = utc_now()
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)

        # Create token object from DB data
        token = OAuthToken(
            access_token=access_token,  # May be expired
            refresh_token=refresh_token,
            expires_at=expires_at,
            provider=provider,
        )

        # Store in token_manager cache so sync helpers can find a valid token
        token_manager.store_token(user_id, token)

        # If the token is still valid, no provider call needed.
        if not token.is_expired():
            logger.debug(f"Token still valid for user {user_id[:6]}***")
            return True, token, RefreshResult.SUCCESS

        # Token expired/melting - use the async provider-specific refresh.
        # Local import avoids a top-level circular import: storage/router.py
        # imports this module's public API.
        try:
            from app.modules.storage.router import refresh_access_token

            new_token_data = await refresh_access_token(db, user_id, provider, refresh_token)
        except Exception as e:
            logger.error(
                "Async token refresh raised for user %s***: %s",
                user_id[:6],
                safe_exception_log_details(e),
            )
            return False, None, RefreshResult.PROVIDER_ERROR

        if not new_token_data:
            logger.warning(f"Token refresh failed for user {user_id[:6]}***")
            return False, None, RefreshResult.REFRESH_FAILED

        # refresh_access_token already persists new tokens to the DB.
        # Rebuild the in-memory OAuthToken and cache it.
        new_token = OAuthToken(
            access_token=new_token_data["access_token"],
            refresh_token=new_token_data.get("refresh_token", refresh_token),
            expires_at=new_token_data["expires_at"],
            provider=provider,
        )
        token_manager.store_token(user_id, new_token)

        logger.info(f"Silent refresh succeeded for user {user_id[:6]}***")
        return True, new_token, RefreshResult.SUCCESS

    except Exception as e:
        logger.error(
            "Error during silent refresh for user %s***: %s",
            user_id[:6],
            safe_exception_log_details(e),
        )
        return False, None, RefreshResult.PROVIDER_ERROR


async def get_valid_token_or_redirect(
    user_id: str, return_to: str, db: AsyncSession | None = None
) -> tuple[OAuthToken | None, str | None, str]:
    """
    Get a valid token, or return the redirect URL for full reauth.

    This is the main entry point for storage middleware.

    Returns:
        (token, redirect_url, status)
        - If token is valid: (token, None, success)
        - If reauth needed: (None, redirect_url, <reason>)
    """
    is_valid, token, status = await ensure_valid_token(user_id, db)

    if is_valid:
        return token, None, status

    # Refresh failed - need full reauth
    from app.core.navigation import navigation

    provider, role, unique = parse_user_id(user_id)
    reconnect_stage = navigation.get_stage("reconnect")
    reconnect_path = reconnect_stage.path if reconnect_stage else "/storage/reconnect"

    # Build reconnect URL with return_to
    provider = provider or ""
    reconnect_url = f"{reconnect_path}?return_to={return_to}&provider={provider}"

    logger.info(f"Reauth required for user {user_id[:6]}*** (status={status}) → {reconnect_path}")
    return None, reconnect_url, status


def register_provider_refresh_callbacks():
    """Register all provider-specific refresh callbacks."""
    from app.core.oauth_token_manager import (
        register_dropbox_refresh_callback,
        register_google_refresh_callback,
        register_onedrive_refresh_callback,
    )

    register_google_refresh_callback()
    register_dropbox_refresh_callback()
    register_onedrive_refresh_callback()

    logger.info("All provider refresh callbacks registered")


# Auto-register on module import
register_provider_refresh_callbacks()
