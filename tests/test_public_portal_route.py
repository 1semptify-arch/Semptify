"""Regression coverage for the public /portal page."""

import pytest


@pytest.mark.anyio
async def test_public_portal_renders_pillars(client):
    response = await client.get("/portal", follow_redirects=False)

    assert response.status_code == 200
    assert "What Semptify does for you" in response.text
    for pillar_id in (
        "information",
        "research",
        "documentation",
        "organize",
        "collaborate",
        "be_heard",
        "partner",
    ):
        assert f'id="pillar-{pillar_id}"' in response.text

    assert "Tenant Document Organizer" in response.text
    assert "Advocate Portal" not in response.text
    assert "Legal Portal" not in response.text
    assert "Researcher Tools" not in response.text
