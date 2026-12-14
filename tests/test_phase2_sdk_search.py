"""Contract tests for the Phase 2 SDK advanced-search client."""

import ast
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.core.utc import utc_now
from app.sdk.phase2_sdk import _ADVANCED_SEARCH_FILTER_KEYS, create_sdk


@pytest.fixture
async def setup_test_database():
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


def _metadata_doc(
    document_id,
    *,
    filename,
    description="lease repair notice",
    document_type="legal",
    mime_type="application/pdf",
    tags=None,
):
    return SimpleNamespace(
        vault_id=document_id,
        user_id="user-1",
        filename=filename,
        document_type=document_type,
        description=description,
        mime_type=mime_type,
        registry_id=f"reg-{document_id}",
        uploaded_at=utc_now(),
        processed=True,
        tags=list(tags or []),
    )


def _install_metadata_vault(monkeypatch, docs):
    import app.services.vault_upload_service as vault_upload_service

    class FakeVaultService:
        def __init__(self, documents):
            self.documents = list(documents)

        async def get_user_documents(self, user_id, access_token=None):
            return list(self.documents)

    service = FakeVaultService(docs)
    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: service)


def _install_real_advanced_route(monkeypatch, docs):
    _install_metadata_vault(monkeypatch, docs)
    search_module = importlib.import_module("app.modules.search.router")

    app = FastAPI()
    app.include_router(search_module.router, prefix="/api/search")
    app.dependency_overrides[search_module.green_access] = lambda: SimpleNamespace(
        user_id="user-1",
        access_token=None,
    )

    real_async_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)


def _advanced_search_parameter_defaults():
    router_path = Path(__file__).resolve().parents[1] / "app" / "modules" / "search" / "router.py"
    tree = ast.parse(router_path.read_text(encoding="utf-8"), filename=str(router_path))
    advanced_search = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "advanced_search"
    )

    positional = advanced_search.args.args
    defaults = [None] * (len(positional) - len(advanced_search.args.defaults)) + list(advanced_search.args.defaults)
    parameters = {argument.arg: default for argument, default in zip(positional, defaults)}
    parameters.update(
        {
            argument.arg: default
            for argument, default in zip(advanced_search.args.kwonlyargs, advanced_search.args.kw_defaults)
        }
    )
    return parameters


def _call_name(node):
    if not isinstance(node, ast.Call):
        return ""
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _advanced_search_contract():
    import app.modules.search.register  # noqa: F401 — triggers registration
    from app.core.module_contracts import contract_registry

    contract = contract_registry.get("search", "search_advanced")
    assert contract is not None, "search::search_advanced contract must be registered"
    return contract


def test_sdk_filter_names_match_live_advanced_search_signature():
    server_parameters = set(_advanced_search_parameter_defaults())

    assert set(_ADVANCED_SEARCH_FILTER_KEYS) <= server_parameters
    assert "filters" not in server_parameters
    assert "sort_by" not in server_parameters


def test_advanced_search_contract_inputs_match_live_route_surface():
    parameters = _advanced_search_parameter_defaults()
    query_parameters = {name for name, default in parameters.items() if _call_name(default) == "Query"}
    dependency_parameters = {name for name, default in parameters.items() if _call_name(default) == "Depends"}
    expected_query_parameters = {
        "q",
        "search_type",
        "operator",
        "file_types",
        "tags",
        "date_from",
        "date_to",
        "limit",
        "offset",
    }

    assert query_parameters == expected_query_parameters
    assert dependency_parameters == {"user"}

    contract = _advanced_search_contract()
    required_inputs = {raw for raw in contract.inputs if not raw.endswith("?")}
    optional_inputs = {raw[:-1] for raw in contract.inputs if raw.endswith("?")}

    assert required_inputs == {"q", "user_id"}
    assert optional_inputs == expected_query_parameters - {"q"}


def test_search_module_contract_derivation_policy_is_current():
    contract = _advanced_search_contract()
    import tools.derive_module_contracts as derive_tool
    from app.core.module_contracts import contract_registry

    contract_path = Path(__file__).resolve().parents[1] / "app" / "modules" / "search" / "module_contract.json"
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    groups = [group for group in contract_registry.list_contracts() if group.module == "search"]

    assert {group.group_name for group in groups} == {
        "search_global",
        "search_advanced",
        "search_suggestions",
        "search_quick",
    }
    assert derive_tool.assess_contract(data, contract_path.parent, groups) == []
    assert contract.description in data["process_description"]
    for output in contract.outputs:
        assert output in data["output_how"]


@pytest.mark.asyncio
async def test_advanced_search_contract_outputs_match_live_payloads(monkeypatch):
    docs = [_metadata_doc("lease-doc", filename="lease packet.pdf", tags=["lease"])]
    _install_metadata_vault(monkeypatch, docs)
    search_module = importlib.import_module("app.modules.search.router")
    contract = _advanced_search_contract()

    required_outputs = {raw for raw in contract.outputs if not raw.endswith("?")}
    optional_outputs = {raw[:-1] for raw in contract.outputs if raw.endswith("?")}
    assert required_outputs == {"results", "total", "query", "search_time", "metadata_only", "content_search"}
    assert optional_outputs == {"error"}

    user = SimpleNamespace(user_id="user-1", access_token=None)

    async def run_search():
        return await search_module.advanced_search(
            q="lease",
            search_type="metadata",
            operator="and",
            file_types=None,
            tags=None,
            date_from=None,
            date_to=None,
            limit=20,
            offset=0,
            user=user,
        )

    payload = await run_search()
    assert set(payload) == required_outputs
    assert payload["total"] == 1
    assert payload["query"]["operator"] == "and"
    assert payload["metadata_only"] is True
    assert payload["content_search"] == "disabled_zero_possession"
    assert isinstance(payload["search_time"], float)

    class BrokenVaultService:
        async def get_user_documents(self, *args, **kwargs):
            raise RuntimeError("vault unavailable")

    import app.services.vault_upload_service as vault_upload_service

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: BrokenVaultService())
    error_payload = await run_search()

    assert set(error_payload) == {"error", "results", "total", "metadata_only"}
    assert set(error_payload) <= required_outputs | optional_outputs


@pytest.mark.asyncio
async def test_search_documents_round_trip_through_real_advanced_route(monkeypatch):
    docs = [
        _metadata_doc(
            "pdf-doc",
            filename="lease packet.pdf",
            mime_type="application/pdf",
            tags=["lease"],
        ),
        _metadata_doc(
            "txt-doc",
            filename="lease note.txt",
            mime_type="text/plain",
            tags=["notice"],
        ),
    ]
    _install_real_advanced_route(monkeypatch, docs)

    result = await _make_sdk().search_documents("lease", filters={"file_types": ["pdf"], "tags": ["lease"]})

    assert result["success"] is True
    result_ids = [item["document"]["document_id"] for item in result["results"]]
    assert result_ids == ["pdf-doc"]
    assert result["total"] == 1


@pytest.mark.asyncio
async def test_search_documents_offset_changes_result_slice_through_real_route(monkeypatch):
    docs = [
        _metadata_doc("a-doc", filename="a lease.pdf", description="lease"),
        _metadata_doc("z-doc", filename="z lease.pdf", description="lease"),
    ]
    _install_real_advanced_route(monkeypatch, docs)
    sdk = _make_sdk()

    first_page = await sdk.search_documents("lease", filters={"offset": 0}, limit=1)
    second_page = await sdk.search_documents("lease", filters={"offset": 1}, limit=1)

    assert first_page["success"] is True
    assert second_page["success"] is True
    assert first_page["total"] == 2
    assert second_page["total"] == 2
    first_ids = [item["document"]["document_id"] for item in first_page["results"]]
    second_ids = [item["document"]["document_id"] for item in second_page["results"]]
    assert first_ids == ["a-doc"]
    assert second_ids == ["z-doc"]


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
async def test_search_documents_rejects_non_dict_filters_before_http(monkeypatch):
    requests = _install_recording_client(monkeypatch)

    with pytest.raises(ValueError, match="filters must be a dictionary"):
        await _make_sdk().search_documents("lease", filters="tags=lease")

    assert requests == []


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
async def test_search_documents_rejects_filters_outside_narrow_sdk_contract_before_http(monkeypatch, filter_name):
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
