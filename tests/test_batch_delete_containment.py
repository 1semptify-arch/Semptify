"""Regression tests for honest removal of pretend batch-delete machinery."""

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import batch_operations
from app.core.batch_operations import get_batch_processor, get_supported_batch_operation_types
from app.core.module_contracts import contract_registry


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these are pure batch-shape tests."""
    yield


def test_delete_is_not_a_batch_operation_type():
    assert not hasattr(batch_operations, "BatchOperationType")
    assert "delete" not in get_supported_batch_operation_types()


def test_core_create_rejects_delete_before_creating_operation():
    processor = get_batch_processor()
    operation_count_before = len(processor.operations)

    with pytest.raises(ValueError, match="Unsupported operation type: delete"):
        batch_operations.create_batch_operation(
            "delete",
            "GUtest1234",
            items=[{"type": "document", "data": {"document_id": "doc-to-delete"}}],
        )

    assert len(processor.operations) == operation_count_before


def test_no_delete_handler_or_pretend_success_function_is_registered():
    processor = get_batch_processor()

    assert not hasattr(batch_operations, "batch_delete_handler")
    assert all(operation_type != "delete" for operation_type in processor.handlers)
    assert all(handler.__name__ != "batch_delete_handler" for handler in processor.handlers.values())


def test_create_endpoint_rejects_delete_without_success_response():
    batch_router_module = importlib.import_module("app.modules.batch.router")
    request = batch_router_module.BatchRequest(
        operation_type="delete",
        items=[{"type": "document", "data": {"document_id": "doc-to-delete"}}],
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            batch_router_module.create_batch_operation_endpoint(
                request,
                SimpleNamespace(user_id="GUtest1234"),
            )
        )

    assert exc_info.value.status_code == 400
    assert "Unsupported operation type" in exc_info.value.detail


def test_prepare_batch_delete_route_is_removed():
    batch_router_module = importlib.import_module("app.modules.batch.router")

    assert not hasattr(batch_router_module, "prepare_batch_delete")
    assert not any(route.path == "/delete/prepare" for route in batch_router_module.router.routes)


def test_supported_operations_does_not_advertise_delete():
    batch_router_module = importlib.import_module("app.modules.batch.router")

    payload = asyncio.run(batch_router_module.get_supported_operations())

    assert all(operation["type"] != "delete" for operation in payload["operations"])


def test_batch_delete_function_group_contract_is_removed():
    importlib.import_module("app.modules.batch.register")

    assert contract_registry.get("batch", "batch_prepare_batch_delete") is None


def test_batch_module_contract_artifact_does_not_advertise_delete():
    contract_path = Path(__file__).resolve().parent.parent / "app" / "modules" / "batch" / "module_contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))

    assert "batch_prepare_batch_delete" not in contract["layout"]
    assert "7 registered function groups" in contract["layout"]
    assert "/delete/prepare" not in contract["process_description"]
