"""Focused tests for admin-ops reachability through StorageRequirementMiddleware."""

import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-storage-middleware-admin-ops")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.core.security import require_admin
from app.core.storage_middleware import StorageRequirementMiddleware

VALID_ADMIN_TOKEN = "valid-admin-token"


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these are pure middleware tests."""
    yield


async def fake_require_admin(request: Request) -> dict:
    """Test double for route-level admin auth: only the exact valid bearer passes."""
    if request.headers.get("authorization") != f"Bearer {VALID_ADMIN_TOKEN}":
        raise HTTPException(status_code=401, detail="Invalid admin token")
    return {"id": "test_admin"}


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(StorageRequirementMiddleware, enforce=True)

    mixed_router = APIRouter(prefix="/api/registry")

    @mixed_router.get("/flagged", dependencies=[Depends(require_admin)])
    async def flagged_documents() -> dict:
        return {"queue": "flagged"}

    @mixed_router.get("/stats")
    async def registry_stats(admin: dict = Depends(require_admin)) -> dict:
        return {"stats": True, "admin": admin["id"]}

    @mixed_router.get("/documents")
    async def tenant_documents() -> dict:
        return {"documents": []}

    admin_router = APIRouter(
        prefix="/api/admin/system",
        dependencies=[Depends(require_admin)],
    )

    @admin_router.get("/health")
    async def admin_system_health() -> dict:
        return {"status": "ok"}

    app.include_router(mixed_router)
    app.include_router(admin_router)

    @app.get("/api/tenant/data")
    async def tenant_data() -> dict:
        return {"tenant": True}

    app.dependency_overrides[require_admin] = fake_require_admin
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_build_app())


def _auth_headers(token: str = VALID_ADMIN_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_valid_bearer_reaches_router_level_admin_ops_route(client: TestClient):
    response = client.get("/api/admin/system/health", headers=_auth_headers())

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_valid_bearer_reaches_endpoint_level_admin_ops_route_in_mixed_router(client: TestClient):
    response = client.get("/api/registry/flagged", headers=_auth_headers())

    assert response.status_code == 200
    assert response.json() == {"queue": "flagged"}


def test_valid_bearer_reaches_parameter_level_admin_ops_route(client: TestClient):
    response = client.get("/api/registry/stats", headers=_auth_headers())

    assert response.status_code == 200
    assert response.json() == {"stats": True, "admin": "test_admin"}


def test_invalid_bearer_is_rejected_by_route_auth_not_storage_gate(client: TestClient):
    response = client.get("/api/registry/flagged", headers=_auth_headers("not-an-admin-token"))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid admin token"}


def test_missing_admin_credential_stays_storage_gated(client: TestClient):
    response = client.get("/api/registry/flagged")

    assert response.status_code == 401
    assert response.json()["error"] == "storage_required"


def test_bearer_does_not_open_non_admin_route(client: TestClient):
    response = client.get("/api/tenant/data", headers=_auth_headers())

    assert response.status_code == 401
    assert response.json()["error"] == "storage_required"


def test_bearer_does_not_open_non_admin_route_in_same_mixed_router(client: TestClient):
    response = client.get("/api/registry/documents", headers=_auth_headers())

    assert response.status_code == 401
    assert response.json()["error"] == "storage_required"


def test_bearer_does_not_open_unmatched_route(client: TestClient):
    response = client.get("/api/registry/not-a-route", headers=_auth_headers())

    assert response.status_code == 401
    assert response.json()["error"] == "storage_required"
