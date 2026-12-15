"""Regression tests for non-destructive batch honesty and rollup outcomes."""

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import batch_operations
from app.core.batch_operations import (
    BatchOperationStatus,
    BatchProcessor,
    get_batch_processor,
    get_supported_batch_operation_types,
)
from app.core.module_contracts import contract_registry


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these are pure batch-shape tests."""
    yield


NON_REAL_OPERATION_TYPES = [
    "upload",
    "export",
    "import",
    "move",
    "copy",
    "tag",
    "analyze",
    "preview",
    "delete",
]


@pytest.mark.parametrize("operation_type", NON_REAL_OPERATION_TYPES)
def test_core_create_rejects_non_real_operation_types_before_creating(operation_type):
    processor = get_batch_processor()
    operation_count_before = len(processor.operations)

    with pytest.raises(ValueError, match=f"Unsupported operation type: {operation_type}"):
        batch_operations.create_batch_operation(
            operation_type,
            "GUtest1234",
            items=[{"type": "document", "data": {"document_id": "doc-1"}}],
        )

    assert len(processor.operations) == operation_count_before


@pytest.mark.parametrize("operation_type", NON_REAL_OPERATION_TYPES)
def test_create_endpoint_rejects_non_real_operation_types_without_success_response(operation_type):
    batch_router_module = importlib.import_module("app.modules.batch.router")
    request = batch_router_module.BatchRequest(
        operation_type=operation_type,
        items=[{"type": "document", "data": {"document_id": "doc-1"}}],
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


def test_pretend_upload_export_handlers_are_removed_and_no_default_handlers_registered():
    processor = get_batch_processor()

    assert not hasattr(batch_operations, "batch_upload_handler")
    assert not hasattr(batch_operations, "batch_export_handler")
    assert processor.handlers == {}
    assert get_supported_batch_operation_types() == []


def test_type_specific_prepare_and_execute_routes_are_removed():
    batch_router_module = importlib.import_module("app.modules.batch.router")
    route_paths = {route.path for route in batch_router_module.router.routes}

    assert not hasattr(batch_router_module, "prepare_batch_upload")
    assert not hasattr(batch_router_module, "execute_batch_upload")
    assert not hasattr(batch_router_module, "prepare_batch_export")
    assert "/upload/prepare" not in route_paths
    assert "/upload/execute/{operation_id}" not in route_paths
    assert "/export/prepare" not in route_paths


def test_supported_operations_is_empty_when_no_real_handlers_are_registered():
    batch_router_module = importlib.import_module("app.modules.batch.router")

    payload = asyncio.run(batch_router_module.get_supported_operations())

    assert payload == {"operations": []}


def test_removed_upload_export_function_group_contracts_are_absent():
    importlib.import_module("app.modules.batch.register")

    assert contract_registry.get("batch", "batch_prepare_batch_upload") is None
    assert contract_registry.get("batch", "batch_execute_batch_upload") is None
    assert contract_registry.get("batch", "batch_prepare_batch_export") is None


def test_batch_module_contract_artifact_does_not_advertise_non_real_operations():
    contract_path = Path(__file__).resolve().parent.parent / "app" / "modules" / "batch" / "module_contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))

    assert "7 registered function groups" in contract["layout"]
    for contract_name in (
        "batch_prepare_batch_upload",
        "batch_execute_batch_upload",
        "batch_prepare_batch_export",
    ):
        assert contract_name not in contract["layout"]

    for route in ("/upload/prepare", "/upload/execute/{operation_id}", "/export/prepare"):
        assert route not in contract["process_description"]


async def _run_test_operation(handler, item_count, batch_size=10):
    processor = BatchProcessor()
    progress_updates = []

    async def record_progress_update(operation):
        progress_updates.append((operation.status, operation.progress))

    processor._send_progress_update = record_progress_update
    processor.progress_updates = progress_updates
    processor.register_handler("test_operation", handler)
    operation_id = processor.create_batch_operation(
        "test_operation",
        "GUtest1234",
        items=[{"type": "document", "data": {"document_id": f"doc-{index}"}} for index in range(item_count)],
        settings={"batch_size": batch_size, "delay_between_batches": 0},
    )

    assert await processor.start_batch_operation(operation_id)
    task = processor.active_operations[operation_id]
    await task

    return processor, processor.operations[operation_id]


def test_rollup_is_completed_only_when_every_item_succeeds():
    async def handler(batch_items, settings):
        return [{"success": True, "item_id": item.item_id, "data": {"ok": True}} for item in batch_items]

    processor, operation = asyncio.run(_run_test_operation(handler, item_count=2))

    assert operation.status == BatchOperationStatus.COMPLETED
    assert operation.completed_items == 2
    assert operation.failed_items == 0
    assert processor.stats["completed_operations"] == 1
    assert processor.stats["partially_completed_operations"] == 0
    assert processor.stats["failed_operations"] == 0


def test_rollup_is_partially_completed_when_some_items_fail():
    async def handler(batch_items, settings):
        return [
            {"success": index == 0, "item_id": item.item_id, "error": None if index == 0 else "item failed"}
            for index, item in enumerate(batch_items)
        ]

    processor, operation = asyncio.run(_run_test_operation(handler, item_count=2))

    assert operation.status == BatchOperationStatus.PARTIALLY_COMPLETED
    assert operation.completed_items == 1
    assert operation.failed_items == 1
    assert processor.stats["completed_operations"] == 0
    assert processor.stats["partially_completed_operations"] == 1
    assert processor.stats["failed_operations"] == 0


def test_rollup_is_failed_when_every_item_fails():
    async def handler(batch_items, settings):
        return [{"success": False, "item_id": item.item_id, "error": "item failed"} for item in batch_items]

    processor, operation = asyncio.run(_run_test_operation(handler, item_count=2))

    assert operation.status == BatchOperationStatus.FAILED
    assert operation.completed_items == 0
    assert operation.failed_items == 2
    assert processor.stats["completed_operations"] == 0
    assert processor.stats["partially_completed_operations"] == 0
    assert processor.stats["failed_operations"] == 1


def test_rollup_applies_handler_results_across_multiple_batches():
    async def handler(batch_items, settings):
        return [{"success": True, "item_id": item.item_id, "data": {"ok": True}} for item in batch_items]

    processor, operation = asyncio.run(_run_test_operation(handler, item_count=3, batch_size=2))

    assert operation.status == BatchOperationStatus.COMPLETED
    assert operation.completed_items == 3
    assert operation.failed_items == 0
    assert all(item.status == "completed" for item in operation.items)
    assert processor.stats["total_items_processed"] == 3


def test_handler_exception_marks_operation_failed_not_completed():
    async def handler(batch_items, settings):
        raise RuntimeError("handler exploded")

    processor, operation = asyncio.run(_run_test_operation(handler, item_count=1))

    assert operation.status == BatchOperationStatus.FAILED
    assert processor.stats["completed_operations"] == 0
    assert processor.stats["partially_completed_operations"] == 0
    assert processor.stats["failed_operations"] == 1
