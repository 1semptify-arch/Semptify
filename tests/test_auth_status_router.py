"""Focused regression tests for the auth status router."""

import os

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

from app.core.cookie_auth import sign_user_id  # noqa: E402
from app.modules.auth.router import router as auth_router  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def auth_client():
    app = FastAPI()
    app.include_router(auth_router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.anyio
async def test_auth_me_accepts_valid_signed_cookie(auth_client):
    """A valid signed storage-identity cookie returns provider and role."""
    raw_user_id = "GUowner123"
    signed_cookie = sign_user_id(raw_user_id)
    auth_client.cookies.set("semptify_uid", signed_cookie)

    response = await auth_client.get("/api/auth/me")

    assert response.status_code == 200
    data = response.json()
    assert data["authenticated"] is True
    assert data["provider"] == "google_drive"
    assert data["role"] == "tenant"
    assert data["user_id"].startswith(raw_user_id[:4])
    assert "." not in data["user_id"].rstrip("*")


@pytest.mark.anyio
async def test_auth_me_rejects_tampered_cookie(auth_client):
    """A structurally valid but tampered signature fails closed."""
    signed_cookie = sign_user_id("GUowner123")
    replacement = "0" if not signed_cookie.endswith("0") else "1"
    tampered_cookie = signed_cookie[:-1] + replacement
    auth_client.cookies.set("semptify_uid", tampered_cookie)

    response = await auth_client.get("/api/auth/me")

    assert response.status_code == 200
    assert response.json() == {
        "authenticated": False,
        "user_id": None,
        "provider": None,
        "role": None,
    }


@pytest.mark.anyio
async def test_auth_me_rejects_missing_or_unsigned_cookie(auth_client):
    """Missing and unsigned cookies are unauthenticated without errors."""
    missing_response = await auth_client.get("/api/auth/me")
    assert missing_response.status_code == 200
    assert missing_response.json()["authenticated"] is False

    auth_client.cookies.set("semptify_uid", "GUowner123")
    unsigned_response = await auth_client.get("/api/auth/me")
    assert unsigned_response.status_code == 200
    assert unsigned_response.json()["authenticated"] is False
