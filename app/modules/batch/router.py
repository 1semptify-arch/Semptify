"""
Batch Operations API
====================

Provides batch operation orchestration for explicitly registered handlers.
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.batch_operations import (
    BatchOperationStatus,
    cancel_batch_operation,
    create_batch_operation,
    get_batch_operation,
    get_batch_statistics,
    get_supported_batch_operation_types,
    get_user_batch_operations,
    start_batch_operation,
)
from app.core.capabilities import require_capability
from app.core.security import StorageUser, red_access

logger = logging.getLogger(__name__)
router = APIRouter()

# =============================================================================
# Schemas
# =============================================================================


class BatchRequest(BaseModel):
    """Batch operation request."""

    operation_type: str = Field(..., description="Operation type with a registered batch handler")
    items: list[dict[str, Any]] = Field(..., description="List of items to process")
    settings: dict[str, Any] | None = Field(None, description="Operation settings")


class BatchResponse(BaseModel):
    """Batch operation response."""

    success: bool
    operation_id: str
    operation_type: str
    status: str
    total_items: int
    message: str | None = None



# =============================================================================
# Batch Operations Endpoints
# =============================================================================


@router.post("/create", response_model=BatchResponse)
async def create_batch_operation_endpoint(
    request: BatchRequest, user: StorageUser = Depends(red_access), _=Depends(require_capability("admin_batch_ops"))
):
    """
    Create a new batch operation for a type with a registered handler.
    """
    try:
        # Validate operation type
        if request.operation_type not in get_supported_batch_operation_types():
            raise HTTPException(status_code=400, detail=f"Unsupported operation type: {request.operation_type}")

        # Validate items
        if not request.items:
            raise HTTPException(status_code=400, detail="At least one item is required")

        if len(request.items) > 1000:
            raise HTTPException(status_code=400, detail="Maximum 1000 items per batch operation")

        # Create batch operation
        operation_id = create_batch_operation(
            operation_type=request.operation_type,
            user_id=user.user_id,
            items=request.items,
            settings=request.settings or {},
        )

        return BatchResponse(
            success=True,
            operation_id=operation_id,
            operation_type=request.operation_type,
            status="pending",
            total_items=len(request.items),
            message="Batch operation created successfully",
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Batch operation creation failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to create batch operation")


@router.post("/{operation_id}/start")
async def start_batch_operation_endpoint(
    operation_id: str, user: StorageUser = Depends(red_access), _=Depends(require_capability("admin_batch_ops"))
):
    """
    Start processing a batch operation.
    """
    try:
        # Check if operation exists and belongs to user
        operation = get_batch_operation(operation_id)
        if not operation:
            raise HTTPException(status_code=404, detail="Batch operation not found")

        if operation["user_id"] != user.user_id:
            raise HTTPException(status_code=403, detail="Access denied")

        # Start operation
        success = await start_batch_operation(operation_id)

        if not success:
            raise HTTPException(
                status_code=409, detail="Operation cannot be started (max concurrent operations reached)"
            )

        return {"success": True, "operation_id": operation_id, "message": "Batch operation started successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Batch operation start failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to start batch operation")


@router.post("/{operation_id}/cancel")
async def cancel_batch_operation_endpoint(
    operation_id: str, user: StorageUser = Depends(red_access), _=Depends(require_capability("admin_batch_ops"))
):
    """
    Cancel a batch operation.
    """
    try:
        # Check if operation exists and belongs to user
        operation = get_batch_operation(operation_id)
        if not operation:
            raise HTTPException(status_code=404, detail="Batch operation not found")

        if operation["user_id"] != user.user_id:
            raise HTTPException(status_code=403, detail="Access denied")

        # Cancel operation
        success = cancel_batch_operation(operation_id)

        if not success:
            raise HTTPException(status_code=409, detail="Operation cannot be cancelled")

        return {"success": True, "operation_id": operation_id, "message": "Batch operation cancelled successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Batch operation cancel failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to cancel batch operation")


@router.get("/")
async def get_user_batch_operations_endpoint(
    status: str | None = Query(None, description="Filter by status"),
    limit: int = Query(50, ge=1, le=200, description="Max operations to return"),
    offset: int = Query(0, ge=0, description="Operations offset"),
    user: StorageUser = Depends(red_access),
    _=Depends(require_capability("admin_batch_ops")),
):
    """
    Get all batch operations for the current user.

    Status filters:
    - pending
    - running
    - completed
    - partially_completed
    - failed
    - cancelled
    - paused
    """
    try:
        # Validate status if provided
        status_filter = None
        if status:
            try:
                status_filter = BatchOperationStatus(status)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Invalid status: {status}")

        # Get user operations
        operations = get_user_batch_operations(user.user_id, status_filter)

        # Apply pagination
        total_operations = len(operations)
        paginated_operations = operations[offset : offset + limit]

        return {
            "operations": paginated_operations,
            "total": total_operations,
            "limit": limit,
            "offset": offset,
            "has_more": offset + limit < total_operations,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get user batch operations failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to get batch operations")


@router.get("/statistics")
async def get_batch_statistics_endpoint(
    user: StorageUser = Depends(red_access), _=Depends(require_capability("admin_batch_ops"))
):
    """
    Get batch operations statistics.
    """
    try:
        # Get global statistics
        stats = get_batch_statistics()

        # Get user-specific statistics
        user_operations = get_user_batch_operations(user.user_id)

        user_stats = {
            "total_operations": len(user_operations),
            "completed_operations": len([op for op in user_operations if op["status"] == "completed"]),
            "partially_completed_operations": len(
                [op for op in user_operations if op["status"] == "partially_completed"]
            ),
            "failed_operations": len([op for op in user_operations if op["status"] == "failed"]),
            "running_operations": len([op for op in user_operations if op["status"] == "running"]),
            "pending_operations": len([op for op in user_operations if op["status"] == "pending"]),
        }

        return {"global_statistics": stats, "user_statistics": user_stats}

    except Exception as e:
        logger.error(f"Get batch statistics failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to get batch statistics")


# =============================================================================
# Utility Endpoints
# =============================================================================


@router.get("/supported-operations")
async def get_supported_operations():
    """
    Get list of supported batch operations.
    """
    return {"operations": [{"type": operation_type} for operation_type in get_supported_batch_operation_types()]}


# Declared LAST: FastAPI matches routes in declaration order, so this
# parameterized route must come after every literal GET ("/statistics",
# "/supported-operations") or it shadows them — /statistics previously
# returned 404 "Batch operation not found" for every user.
@router.get("/{operation_id}")
async def get_batch_operation_endpoint(
    operation_id: str, user: StorageUser = Depends(red_access), _=Depends(require_capability("admin_batch_ops"))
):
    """
    Get details of a batch operation.
    """
    try:
        # Get operation
        operation = get_batch_operation(operation_id)
        if not operation:
            raise HTTPException(status_code=404, detail="Batch operation not found")

        # Check ownership
        if operation["user_id"] != user.user_id:
            raise HTTPException(status_code=403, detail="Access denied")

        return operation

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get batch operation failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to get batch operation")
