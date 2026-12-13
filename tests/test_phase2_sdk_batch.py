"""Regression tests for Phase 2 SDK batch-operation scaffolding."""

import ast
import inspect
import textwrap

import httpx
import pytest

from app.sdk.phase2_sdk import create_sdk, example_usage


@pytest.fixture
async def setup_test_database():
    yield


def _make_sdk():
    sdk = create_sdk(api_base_url="http://testserver", api_key="")
    sdk.session = "test-session"
    return sdk


def test_example_usage_does_not_exercise_upload_batch_operation():
    source = textwrap.dedent(inspect.getsource(example_usage))
    tree = ast.parse(source)

    upload_batch_calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "create_batch_operation":
            continue
        for keyword in node.keywords:
            if keyword.arg == "operation_type" and isinstance(keyword.value, ast.Constant) and keyword.value.value == "upload":
                upload_batch_calls.append(node)

    assert upload_batch_calls == []


@pytest.mark.asyncio
async def test_create_batch_operation_surfaces_server_rejection(monkeypatch):
    requests = []

    class RecordingAsyncClient:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json=None, headers=None):
            requests.append({"url": url, "json": json, "headers": headers})
            return httpx.Response(400, json={"detail": "Unsupported operation type: upload"})

    monkeypatch.setattr(httpx, "AsyncClient", RecordingAsyncClient)

    result = await _make_sdk().create_batch_operation(
        operation_type="upload",
        items=[{"type": "document", "data": {"filename": "lease.pdf"}}],
    )

    assert result == {
        "success": False,
        "error": "Batch operation creation failed",
        "status_code": 400,
    }
    assert requests == [
        {
            "url": "http://testserver/api/batch/create",
            "json": {
                "operation_type": "upload",
                "items": [{"type": "document", "data": {"filename": "lease.pdf"}}],
                "settings": {},
            },
            "headers": {"Content-Type": "application/json", "Authorization": "Bearer test-session"},
        }
    ]
