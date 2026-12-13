"""Contract tests for the Phase 2 SDK advanced-search client."""

import ast
from pathlib import Path

import httpx
import pytest

from app.core.search_engine import SearchEngine, SearchType
from app.sdk.phase2_sdk import _ADVANCED_SEARCH_FILTER_KEYS, create_sdk


@pytest.fixture
async def setup_test_database():
    # These are pure client/service contract probes; shadowing the canonical
    # autouse DB fixture avoids unrelated schema setup cost.
    yield


def _make_sdk():
    sdk = create_sdk(api_base_url="http://testserver", api_key="")
    sdk.session = "test-session"
    return sdk


def _install_recording_client(monkeypatch, payload=None):
    requests = []
    response_payload = payload or {"results": [], "total": 0, "search_time": 0.01}

    class RecordingAsyncClient:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None, headers=None):
            requests.append({"url": url, "params": params or {}, "headers": headers or {}})
            return httpx.Response(200, json=response_payload)

    monkeypatch.setattr(httpx, "AsyncClient", RecordingAsyncClient)
    return requests


def test_sdk_filter_names_match_live_advanced_search_signature():
    router_path = Path(__file__).resolve().parents[1] / "app" / "modules" / "search" / "router.py"
    tree = ast.parse(router_path.read_text(encoding="utf-8"), filename=str(router_path))
    advanced_search = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "advanced_search"
    )
    server_parameters = {argument.arg for argument in advanced_search.args.args + advanced_search.args.kwonlyargs}

    assert set(_ADVANCED_SEARCH_FILTER_KEYS) <= server_parameters
    assert "filters" not in server_parameters
    assert "sort_by" not in server_parameters


def test_server_search_engine_applies_file_type_and_tag_filters():
    engine = SearchEngine()
    assert engine.index_document(
        document_id="pdf-doc",
        user_id="user-1",
        title="Lease packet",
        content="lease repair notice",
        metadata={},
        file_type="pdf",
        tags=["lease"],
    )
    assert engine.index_document(
        document_id="txt-doc",
        user_id="user-1",
        title="Lease note",
        content="lease repair notice",
        metadata={},
        file_type="txt",
        tags=["notice"],
    )

    response = engine.search(
        "lease",
        user_id="user-1",
        search_type=SearchType.HYBRID,
        file_types=["pdf"],
        tags=["lease"],
        limit=10,
    )

    result_ids = [result["document"]["document_id"] for result in response["results"]]
    assert result_ids == ["pdf-doc"]


def test_server_search_engine_offset_changes_result_slice():
    engine = SearchEngine()
    assert engine.index_document(
        document_id="high-doc",
        user_id="user-1",
        title="lease lease",
        content="lease lease lease",
        metadata={},
        file_type="pdf",
        tags=[],
    )
    assert engine.index_document(
        document_id="low-doc",
        user_id="user-1",
        title="note",
        content="lease",
        metadata={},
        file_type="pdf",
        tags=[],
    )

    first_page = engine.search("lease", user_id="user-1", search_type=SearchType.HYBRID, limit=1, offset=0)
    second_page = engine.search("lease", user_id="user-1", search_type=SearchType.HYBRID, limit=1, offset=1)

    assert first_page["results"][0]["document"]["document_id"] == "high-doc"
    assert second_page["results"][0]["document"]["document_id"] == "low-doc"


@pytest.mark.asyncio
async def test_search_documents_round_trip_through_real_advanced_route(monkeypatch):
    import importlib
    from types import SimpleNamespace

    from fastapi import FastAPI

    search_module = importlib.import_module("app.modules.search.router")
    engine = SearchEngine()
    assert engine.index_document(
        document_id="pdf-doc",
        user_id="user-1",
        title="Lease packet",
        content="lease repair notice",
        metadata={},
        file_type="pdf",
        tags=["lease"],
    )
    assert engine.index_document(
        document_id="txt-doc",
        user_id="user-1",
        title="Lease note",
        content="lease repair notice",
        metadata={},
        file_type="txt",
        tags=["notice"],
    )
    monkeypatch.setattr(search_module, "get_search_engine", lambda: engine)

    app = FastAPI()
    app.include_router(search_module.router, prefix="/api/search")
    app.dependency_overrides[search_module.green_access] = lambda: SimpleNamespace(user_id="user-1")

    real_async_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    result = await _make_sdk().search_documents("lease", filters={"file_types": ["pdf"], "tags": ["lease"]})

    assert result["success"] is True
    result_ids = [item["document"]["document_id"] for item in result["results"]]
    assert result_ids == ["pdf-doc"]


@pytest.mark.asyncio
async def test_search_documents_sends_only_server_consumed_parameters(monkeypatch):
    requests = _install_recording_client(monkeypatch)

    result = await _make_sdk().search_documents("lease")

    assert result["success"] is True
    assert len(requests) == 1
    assert requests[0]["url"] == "http://testserver/api/search/advanced"
    assert requests[0]["params"] == {"q": "lease", "limit": 20}
    assert "filters" not in requests[0]["params"]
    assert "sort_by" not in requests[0]["params"]
    assert requests[0]["headers"] == {"Authorization": "Bearer test-session"}


@pytest.mark.asyncio
async def test_search_documents_translates_supported_filters_to_server_parameters(monkeypatch):
    requests = _install_recording_client(monkeypatch)

    result = await _make_sdk().search_documents(
        "lease",
        filters={"file_types": ["pdf", "txt"], "tags": ["lease", "repair"], "offset": 40},
        limit=10,
    )

    assert result["success"] is True
    assert requests[0]["params"] == {
        "q": "lease",
        "limit": 10,
        "file_types": "pdf,txt",
        "tags": "lease,repair",
        "offset": 40,
    }
    assert "filters" not in requests[0]["params"]


@pytest.mark.asyncio
async def test_search_documents_rejects_unknown_filter_before_http(monkeypatch):
    requests = _install_recording_client(monkeypatch)

    with pytest.raises(ValueError, match="Unsupported advanced search filter\\(s\\): document_type"):
        await _make_sdk().search_documents("lease", filters={"document_type": "lease"})

    assert requests == []


@pytest.mark.asyncio
async def test_search_documents_rejects_non_relevance_sort_before_http(monkeypatch):
    requests = _install_recording_client(monkeypatch)

    with pytest.raises(ValueError, match="only relevance ordering"):
        await _make_sdk().search_documents("lease", sort_by="created_at")

    assert requests == []


@pytest.mark.parametrize("filter_name", ["search_type", "operator", "date_from", "date_to"])
@pytest.mark.asyncio
async def test_search_documents_rejects_unproven_server_parameters_before_http(monkeypatch, filter_name):
    requests = _install_recording_client(monkeypatch)

    with pytest.raises(ValueError, match=rf"Unsupported advanced search filter\(s\): {filter_name}"):
        await _make_sdk().search_documents("lease", filters={filter_name: "x"})

    assert requests == []


@pytest.mark.asyncio
async def test_search_documents_surfaces_server_error_payload(monkeypatch):
    _install_recording_client(
        monkeypatch,
        payload={"error": "Search backend failed", "results": [], "total": 0},
    )

    result = await _make_sdk().search_documents("lease")

    assert result["success"] is False
    assert result["error"] == "Search backend failed"
    assert result["status_code"] == 200
