"""Regression tests for advanced-search date filters."""

import importlib
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.core.search_engine import SearchEngine, SearchQuery


@pytest.fixture
async def setup_test_database():
    # These focused engine/route probes do not need the shared schema fixture.
    yield


def _engine_with_boundary_documents() -> SearchEngine:
    engine = SearchEngine()
    boundary_documents = [
        ("before-range", datetime(2026, 1, 14, 23, 59, 59, 999999, tzinfo=UTC)),
        ("start-boundary", datetime(2026, 1, 15, 0, 0, 0, 0, tzinfo=UTC)),
        ("end-boundary", datetime(2026, 1, 16, 23, 59, 59, 999999, tzinfo=UTC)),
        ("after-range", datetime(2026, 1, 17, 0, 0, 0, 0, tzinfo=UTC)),
    ]

    for document_id, created_at in boundary_documents:
        assert engine.index_document(
            document_id=document_id,
            user_id="user-1",
            title=f"Lease notice {document_id}",
            content="lease repair notice",
            metadata={},
            file_type="txt",
            tags=["lease"],
        )
        engine.index.document_index[document_id].created_at = created_at
        engine.index.document_index[document_id].updated_at = created_at

    return engine


def test_parse_advanced_date_range_uses_inclusive_utc_day_bounds():
    search_router = importlib.import_module("app.modules.search.router")

    date_range = search_router._parse_advanced_date_range("2026-01-15", "2026-01-16")

    assert date_range == (
        datetime(2026, 1, 15, 0, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 1, 16, 23, 59, 59, 999999, tzinfo=UTC),
    )


def test_search_engine_normalizes_naive_date_range_before_filtering():
    engine = _engine_with_boundary_documents()

    response = engine.search(
        "lease",
        user_id="user-1",
        date_range=(
            datetime(2026, 1, 15, 0, 0, 0, 0),
            datetime(2026, 1, 16, 23, 59, 59, 999999),
        ),
    )

    assert "error" not in response
    assert response["total"] == 2
    assert {result["document"]["document_id"] for result in response["results"]} == {
        "start-boundary",
        "end-boundary",
    }
    assert response["query"]["date_range"] == [
        "2026-01-15T00:00:00+00:00",
        "2026-01-16T23:59:59.999999+00:00",
    ]


def test_search_query_converts_aware_date_bounds_to_utc_instants():
    central = timezone(timedelta(hours=-6))

    query = SearchQuery(
        query="lease",
        date_range=(
            datetime(2026, 1, 14, 18, 0, 0, 0, tzinfo=central),
            datetime(2026, 1, 16, 17, 59, 59, 999999, tzinfo=central),
        ),
    )

    assert query.date_range == (
        datetime(2026, 1, 15, 0, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 1, 16, 23, 59, 59, 999999, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_advanced_route_applies_inclusive_date_filters(monkeypatch):
    search_router = importlib.import_module("app.modules.search.router")
    engine = _engine_with_boundary_documents()
    monkeypatch.setattr(search_router, "get_search_engine", lambda: engine)

    app = FastAPI()
    app.include_router(search_router.router, prefix="/api/search")
    app.dependency_overrides[search_router.green_access] = lambda: SimpleNamespace(user_id="user-1")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/search/advanced",
            params={
                "q": "lease",
                "date_from": "2026-01-15",
                "date_to": "2026-01-16",
                "limit": 10,
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body
    assert body["total"] == 2
    assert {result["document"]["document_id"] for result in body["results"]} == {
        "start-boundary",
        "end-boundary",
    }
    assert body["query"]["date_range"] == [
        "2026-01-15T00:00:00+00:00",
        "2026-01-16T23:59:59.999999+00:00",
    ]
