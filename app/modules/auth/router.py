"""
Authentication Status Router

Provides authentication status endpoints for checking current user state.
"""

from fastapi import APIRouter, Cookie
from pydantic import BaseModel

from app.core.cookie_auth import verify_user_id
from app.core.storage_middleware import is_valid_storage_user
from app.core.user_id import parse_user_id

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


class AuthStatusResponse(BaseModel):
    """Response model for auth status check."""

    authenticated: bool
    user_id: str | None = None
    provider: str | None = None
    role: str | None = None


@router.get("/me", response_model=AuthStatusResponse)
async def get_auth_status(
    semptify_uid: str | None = Cookie(default=None),
):
    """
    Get current authentication status.

    Returns user info if authenticated, or unauthenticated status if not.
    This endpoint is used by the frontend to check if the user is logged in.
    """
    if not semptify_uid:
        return AuthStatusResponse(authenticated=False)

    # Verify the user is valid
    raw_user_id = verify_user_id(semptify_uid)
    if raw_user_id is None or not is_valid_storage_user(semptify_uid):
        return AuthStatusResponse(authenticated=False)

    # Parse the user ID to extract provider and role
    provider, role, _unique_part = parse_user_id(raw_user_id)
    if not provider or not role:
        return AuthStatusResponse(authenticated=False)

    return AuthStatusResponse(
        authenticated=True,
        user_id=raw_user_id[:12] + "***",  # Partial ID for security
        provider=provider,
        role=role,
    )


@router.get("/register")
async def auth_register_info():
    """
    Auth registration endpoint info.

    Returns information about registration. Actual registration
    is handled by the onboarding module.
    """
    return {
        "message": "Registration is handled through the onboarding flow",
        "onboarding_url": "/onboarding/start",
    }
