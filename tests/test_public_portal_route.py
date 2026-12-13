"""Regression coverage for the Public/Members /portal regrouping."""

from contextlib import asynccontextmanager

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from app.core.cookie_auth import sign_user_id
from app.core.navigation import navigation
from app.main import app
from app.modules.portal.registry import portal

ROLE_TEST_UIDS = {
    "tenant": "GUportal01",
    "advocate": "GVportal01",
    "legal": "GLportal01",
    "researcher": "GRportal01",
}


@asynccontextmanager
async def connected_role_client(role: str):
    """Yield a client whose signed storage identity has the START gate marked."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.database import get_engine
    from app.models.models import User

    user_id = ROLE_TEST_UIDS[role]
    engine = get_engine()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        session.add(
            User(
                id=user_id,
                primary_provider="google_drive",
                storage_user_id=user_id,
                default_role=role,
                completed_groups="storage_connected",
            )
        )
        await session.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={"semptify_uid": sign_user_id(user_id)},
    ) as client:
        yield client


def service_row(soup: BeautifulSoup, service_id: str):
    row = soup.select_one(f'[data-service-id="{service_id}"]')
    assert row is not None, f"missing portal row for {service_id}"
    return row


def service_cta(soup: BeautifulSoup, service_id: str):
    cta = service_row(soup, service_id).select_one("a.cta-button")
    assert cta is not None, f"missing portal CTA for {service_id}"
    return cta


def test_portal_registry_access_contract():
    """Registry rows carry exactly the approved two-group access model."""
    assert [group["id"] for group in portal.ACCESS_GROUPS] == ["public", "members"]

    valid_groups = {group["id"] for group in portal.ACCESS_GROUPS}
    for service in portal.get_visible_services():
        assert service.access_group in valid_groups
        if service.active_stage:
            assert navigation.get_stage(service.active_stage), service.active_stage
        if service.access_group == "members":
            assert service.requires_auth, service.id

    for service_id, roles, active_stage in (
        ("advocate_portal", ("advocate", "multi_client_advocate"), "advocate_home"),
        ("legal_portal", ("legal", "judge"), "legal_home"),
        ("researcher_tools", ("researcher", "research"), "researcher_home"),
    ):
        service = portal.get_service(service_id)
        assert service is not None
        assert service.visible is True
        assert service.access_group == "members"
        assert service.role_gate == roles
        assert service.active_stage == active_stage

    # Researcher identity decoding exists, but OAuth cannot mint a researcher
    # today. The portal must not offer a connect path that demotes to tenant.
    assert portal.get_service("researcher_tools").connect_role == ""


@pytest.mark.anyio
async def test_public_portal_renders_exactly_public_and_members_groups(client):
    response = await client.get("/portal", follow_redirects=False)

    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.select_one("h1").get_text(strip=True) == "Tenant Rights, Documented"
    groups = soup.select("section.portal-group")
    assert [group.get("id") for group in groups] == ["portal-public", "portal-members"]
    assert [group.select_one("h2").get_text(strip=True) for group in groups] == ["Public", "Members"]

    # The restored six-pillar loop and its malformed repeated CTA are gone.
    assert "What Semptify does for you" not in response.text
    assert 'id="pillar-information"' not in response.text
    assert "Ready to protect your rights?" not in response.text
    assert "Ready to start?" not in response.text
    assert len(soup.select(".cta-section")) == 0

    public = soup.select_one("#portal-public")
    members = soup.select_one("#portal-members")
    assert "Law Library" in public.get_text()
    assert "Filing a Complaint" in public.get_text()
    assert "Tenant Document Organizer" in members.get_text()
    assert "Advocate Portal" in members.get_text()
    assert "Legal Portal" in members.get_text()
    assert "Researcher Tools" in members.get_text()


@pytest.mark.anyio
async def test_public_portal_anonymous_ctas_are_truthful(client):
    response = await client.get("/portal", follow_redirects=False)

    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")

    assert service_cta(soup, "tenant_organizer").get("href") == "/preamble"
    assert service_cta(soup, "tenant_organizer").get_text(strip=True) == "Connect storage"
    assert service_cta(soup, "advocate_portal").get("href") == "/storage/connect?role=advocate"
    assert service_cta(soup, "legal_portal").get("href") == "/storage/connect?role=legal"

    # There is currently no honest self-serve researcher minting path.
    assert service_cta(soup, "researcher_tools").get("href") == "/toolbox/researcher_data"
    assert service_row(soup, "researcher_tools").get("data-access-state") == "connect_storage"


@pytest.mark.anyio
async def test_public_portal_service_ctas_resolve_and_do_not_repeat(client):
    response = await client.get("/portal", follow_redirects=False)

    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    ctas = soup.select(".svc-row a.cta-button")
    assert ctas

    pairs = {(cta.get_text(strip=True), cta.get("href")) for cta in ctas}
    assert len(pairs) == len(ctas), "portal service rows repeat a CTA label/path pair"

    for cta in ctas:
        href = cta.get("href")
        assert href, cta.get_text(strip=True)
        if not href.startswith("/"):
            continue
        cta_response = await client.get(href, follow_redirects=False)
        assert cta_response.status_code < 400, (href, cta_response.status_code)


@pytest.mark.anyio
async def test_public_portal_connected_tenant_sees_member_workspace_and_role_gates():
    async with connected_role_client("tenant") as role_client:
        response = await role_client.get("/portal", follow_redirects=False)

    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert "Storage status:" in response.text
    assert "Connected" in response.text

    assert service_cta(soup, "tenant_organizer").get("href") == "/dc"
    assert service_cta(soup, "tenant_organizer").get_text(strip=True) == "Open Document Center"

    for service_id, status_path in (
        ("advocate_portal", "/toolbox/advocate_portal"),
        ("legal_portal", "/toolbox/legal_portal"),
        ("researcher_tools", "/toolbox/researcher_data"),
    ):
        assert service_cta(soup, service_id).get("href") == status_path
        assert service_row(soup, service_id).get("data-access-state") == "role_gated"


@pytest.mark.anyio
async def test_public_portal_connected_professional_roles_get_matching_home_ctas():
    expectations = {
        "advocate": ("advocate_portal", "/advocate/home", "Open Advocate Home"),
        "legal": ("legal_portal", "/legal/home", "Open Legal Home"),
        "researcher": ("researcher_tools", "/researcher/home", "Open Researcher Home"),
    }

    for role, (service_id, path, label) in expectations.items():
        async with connected_role_client(role) as role_client:
            response = await role_client.get("/portal", follow_redirects=False)

        assert response.status_code == 200, role
        soup = BeautifulSoup(response.text, "html.parser")
        cta = service_cta(soup, service_id)
        assert cta.get("href") == path, role
        assert cta.get_text(strip=True) == label, role
        assert service_row(soup, service_id).get("data-access-state") == "available", role


@pytest.mark.anyio
async def test_portal_services_api_returns_two_access_groups(client):
    response = await client.get("/api/portal/services", follow_redirects=False)

    assert response.status_code == 200
    data = response.json()
    assert [group["id"] for group in data["service_groups"]] == ["public", "members"]
    assert data["portal_access"]["storage_connected"] is False
    assert {service["access_group"] for service in data["services"]} == {"public", "members"}

    member_ids = {
        service["id"]
        for group in data["service_groups"]
        if group["id"] == "members"
        for service in group["services"]
    }
    assert {"tenant_organizer", "advocate_portal", "legal_portal", "researcher_tools"} <= member_ids
