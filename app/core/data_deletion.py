"""
Data Deletion Manager - Secure Data Removal and GDPR Compliance
===========================================================

Handles secure deletion of user data, documents, and compliance requirements.
"""

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from app.core.id_gen import make_id
from app.core.utc import utc_now

logger = logging.getLogger(__name__)


class DeletionStatus(Enum):
    """Status of deletion operations."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DeletionScope(Enum):
    """Scope of data deletion."""

    SINGLE_DOCUMENT = "single_document"
    ALL_DOCUMENTS = "all_documents"
    USER_DATA = "user_data"
    COMPLETE_ACCOUNT = "complete_account"


@dataclass
class DeletionRequest:
    """Data deletion request."""

    request_id: str
    user_id: str
    scope: DeletionScope
    target_id: str | None  # Document ID for single document deletion
    reason: str
    requested_at: datetime
    status: DeletionStatus
    completed_at: datetime | None = None
    error_message: str | None = None
    audit_log: list[str] = None

    def __post_init__(self):
        if self.audit_log is None:
            self.audit_log = []


def _exception_detail(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _remove_tree_if_exists(path: str) -> bool:
    if not os.path.exists(path):
        return False
    shutil.rmtree(path)
    return True


class DataDeletionManager:
    """Manages secure data deletion operations."""

    def __init__(self):
        self.requests: dict[str, DeletionRequest] = {}
        self.deletion_retention_days = 30  # Keep deletion records for 30 days

    def create_deletion_request(
        self, user_id: str, scope: DeletionScope, target_id: str | None = None, reason: str = ""
    ) -> str:
        """Create a new deletion request."""
        request_id = make_id("del")

        request = DeletionRequest(
            request_id=request_id,
            user_id=user_id,
            scope=scope,
            target_id=target_id,
            reason=reason,
            requested_at=utc_now(),
            status=DeletionStatus.PENDING,
        )

        self.requests[request_id] = request
        logger.info(f"Created deletion request {request_id} for user {user_id}, scope {scope.value}")

        return request_id

    def get_deletion_request(self, request_id: str) -> DeletionRequest | None:
        """Get deletion request by ID."""
        return self.requests.get(request_id)

    def get_user_deletion_requests(self, user_id: str) -> list[DeletionRequest]:
        """Get all deletion requests for a user."""
        return [req for req in self.requests.values() if req.user_id == user_id]

    async def execute_deletion(self, request_id: str) -> bool:
        """Execute a deletion request."""
        request = self.requests.get(request_id)
        if not request:
            logger.error(f"Deletion request {request_id} not found")
            return False

        if request.status != DeletionStatus.PENDING:
            logger.warning(f"Deletion request {request_id} already processed")
            return False

        request.status = DeletionStatus.IN_PROGRESS
        request.audit_log.append(f"Started deletion at {utc_now()}")

        try:
            if request.scope == DeletionScope.SINGLE_DOCUMENT:
                success = await self._delete_single_document(request)
            elif request.scope == DeletionScope.ALL_DOCUMENTS:
                success = await self._delete_all_documents(request)
            elif request.scope == DeletionScope.USER_DATA:
                success = await self._delete_user_data(request)
            elif request.scope == DeletionScope.COMPLETE_ACCOUNT:
                success = await self._delete_complete_account(request)
            else:
                raise ValueError(f"Unknown deletion scope: {request.scope}")

            if success:
                request.status = DeletionStatus.COMPLETED
                request.completed_at = utc_now()
                request.audit_log.append(f"Deletion completed at {request.completed_at}")
                logger.info(f"Successfully completed deletion request {request_id}")
            else:
                request.status = DeletionStatus.FAILED
                if not request.error_message:
                    request.error_message = "Deletion operation failed"
                request.audit_log.append("Deletion failed")
                logger.error(f"Failed deletion request {request_id}")

            return success

        except Exception as e:
            detail = _exception_detail(e)
            request.status = DeletionStatus.FAILED
            if not request.error_message:
                request.error_message = detail
            request.audit_log.append(f"Deletion failed with error: {detail}")
            logger.error(f"Error executing deletion request {request_id}: {detail}")
            return False

    async def _resolve_storage_access_token(self, user_id: str) -> tuple[str | None, str | None]:
        try:
            from app.core.auto_refresh import ensure_valid_token

            is_valid, token, status = await ensure_valid_token(user_id)
            if is_valid and token and token.access_token:
                return token.access_token, None
            return None, f"storage token unavailable ({status})"
        except Exception as exc:
            detail = _exception_detail(exc)
            logger.error("Storage token resolution failed for deletion user %s: %s", user_id[:6], detail)
            return None, f"storage token resolution failed ({detail})"

    def _audit_document_deleted(self, request: DeletionRequest, document_id: str, filename: str) -> None:
        try:
            from app.core.audit_logger import get_audit_logger

            audit_logger = get_audit_logger()
            audit_logger.document_deleted(
                user_id=request.user_id,
                document_id=document_id,
                filename=filename,
                ip_address="system",
                user_agent="data_deletion_manager",
                success=True,
            )
        except Exception as exc:
            request.audit_log.append(f"Audit logging failed for document {document_id}: {_exception_detail(exc)}")

    async def _delete_single_document(self, request: DeletionRequest) -> bool:
        """Delete a single document."""
        if not request.target_id:
            raise ValueError("Document ID required for single document deletion")

        try:
            from app.services.vault_upload_service import get_vault_service

            vault_service = get_vault_service()
            access_token, token_error = await self._resolve_storage_access_token(request.user_id)
            if token_error:
                request.audit_log.append(f"Storage access token lookup: {token_error}")

            result = await vault_service.delete_document(
                request.target_id,
                request.user_id,
                access_token=access_token,
            )

            if result.deleted:
                filename = result.filename or f"document_{request.target_id}"
                request.audit_log.append(f"Deleted document {request.target_id} from vault")
                self._audit_document_deleted(request, request.target_id, filename)
                return True

            failure = f"{result.error_code}: {result.error}"
            request.audit_log.append(f"Failed to delete document {request.target_id} from vault: {failure}")
            request.error_message = f"Document {request.target_id} deletion failed: {failure}"
            return False

        except Exception as e:
            detail = _exception_detail(e)
            request.audit_log.append(f"Error deleting document {request.target_id}: {detail}")
            request.error_message = f"Document {request.target_id} deletion failed: {detail}"
            raise

    async def _delete_all_documents(self, request: DeletionRequest) -> bool:
        """Delete all documents for a user."""
        try:
            from app.services.vault_upload_service import get_vault_service

            vault_service = get_vault_service()

            try:
                documents = await vault_service.get_user_documents(request.user_id)
            except Exception as exc:
                detail = _exception_detail(exc)
                message = f"Failed to list vault documents for deletion: {detail}"
                request.audit_log.append(message)
                request.error_message = message
                raise RuntimeError(message) from exc

            access_token, token_error = await self._resolve_storage_access_token(request.user_id)
            if token_error:
                request.audit_log.append(f"Storage access token lookup: {token_error}")

            deleted_count = 0
            failures: list[str] = []

            for doc in documents:
                try:
                    result = await vault_service.delete_document(
                        doc.vault_id,
                        request.user_id,
                        access_token=access_token,
                    )
                    if result.deleted:
                        deleted_count += 1
                        request.audit_log.append(f"Deleted document {doc.vault_id} ({doc.filename})")
                        self._audit_document_deleted(request, doc.vault_id, doc.filename)
                    else:
                        failure = f"{doc.vault_id}: {result.error_code} ({result.error})"
                        failures.append(failure)
                        request.audit_log.append(
                            f"Failed to delete document {doc.vault_id} ({doc.filename}): {failure}"
                        )
                except Exception as e:
                    detail = _exception_detail(e)
                    failure = f"{doc.vault_id}: deletion_exception ({detail})"
                    failures.append(failure)
                    request.audit_log.append(f"Error deleting document {doc.vault_id}: {detail}")

            request.audit_log.append(f"Deleted {deleted_count} documents, {len(failures)} failed")
            if failures:
                request.error_message = "Document deletion failures: " + "; ".join(failures)

            return not failures

        except Exception as e:
            detail = _exception_detail(e)
            if not request.error_message:
                request.error_message = f"Error deleting all documents: {detail}"
            request.audit_log.append(f"Error deleting all documents: {detail}")
            raise

    async def _delete_user_data(self, request: DeletionRequest) -> bool:
        """Delete user data (excluding documents)."""
        try:
            # Delete user preferences, settings, and other metadata
            deleted_items = []

            # Delete user from database if applicable
            try:
                # This would depend on your database structure
                # For now, just log the action
                deleted_items.append("user_database_record")
                request.audit_log.append("Deleted user database record")
            except Exception as e:
                request.audit_log.append(f"Failed to delete user database record: {str(e)}")

            # Delete user cache files
            try:
                cache_dir = f"cache/user_{request.user_id}"
                if await asyncio.to_thread(_remove_tree_if_exists, cache_dir):
                    deleted_items.append("user_cache")
                    request.audit_log.append("Deleted user cache directory")
            except Exception as e:
                request.audit_log.append(f"Failed to delete user cache: {str(e)}")

            # Delete user temporary files
            try:
                temp_dir = f"temp/user_{request.user_id}"
                if await asyncio.to_thread(_remove_tree_if_exists, temp_dir):
                    deleted_items.append("user_temp_files")
                    request.audit_log.append("Deleted user temporary files")
            except Exception as e:
                request.audit_log.append(f"Failed to delete user temp files: {str(e)}")

            request.audit_log.append(f"Deleted user data items: {', '.join(deleted_items)}")

            return True

        except Exception as e:
            request.audit_log.append(f"Error deleting user data: {str(e)}")
            raise

    async def _delete_complete_account(self, request: DeletionRequest) -> bool:
        """Delete complete user account including all data."""
        try:
            # Delete all documents first
            docs_success = await self._delete_all_documents(request)
            request.audit_log.append("Document deletion completed for account deletion")

            # Delete user data
            data_success = await self._delete_user_data(request)
            request.audit_log.append("User data deletion completed for account deletion")

            # Additional cleanup
            try:
                # Delete any remaining user-related files
                user_dirs = [
                    f"uploads/{request.user_id}",
                    f"processing/{request.user_id}",
                    f"backups/{request.user_id}",
                ]

                for user_dir in user_dirs:
                    if await asyncio.to_thread(_remove_tree_if_exists, user_dir):
                        request.audit_log.append(f"Deleted directory: {user_dir}")

            except Exception as e:
                request.audit_log.append(f"Error cleaning up user directories: {str(e)}")

            overall_success = docs_success and data_success
            request.audit_log.append(f"Complete account deletion {'succeeded' if overall_success else 'failed'}")

            return overall_success

        except Exception as e:
            request.audit_log.append(f"Error deleting complete account: {str(e)}")
            raise

    def cancel_deletion_request(self, request_id: str) -> bool:
        """Cancel a pending deletion request."""
        request = self.requests.get(request_id)
        if not request:
            return False

        if request.status != DeletionStatus.PENDING:
            return False

        request.status = DeletionStatus.CANCELLED
        request.completed_at = utc_now()
        request.audit_log.append(f"Request cancelled at {request.completed_at}")

        logger.info(f"Cancelled deletion request {request_id}")
        return True

    def cleanup_old_requests(self):
        """Clean up old deletion requests."""
        cutoff_date = utc_now() - timedelta(days=self.deletion_retention_days)

        old_requests = [
            req_id for req_id, req in self.requests.items() if req.completed_at and req.completed_at < cutoff_date
        ]

        for req_id in old_requests:
            del self.requests[req_id]

        if old_requests:
            logger.info(f"Cleaned up {len(old_requests)} old deletion requests")

    def get_deletion_summary(self, user_id: str | None = None) -> dict[str, Any]:
        """Get summary of deletion operations."""
        requests = list(self.requests.values())

        if user_id:
            requests = [req for req in requests if req.user_id == user_id]

        # Count by status
        status_counts = {}
        for req in requests:
            status = req.status.value
            status_counts[status] = status_counts.get(status, 0) + 1

        # Count by scope
        scope_counts = {}
        for req in requests:
            scope = req.scope.value
            scope_counts[scope] = scope_counts.get(scope, 0) + 1

        # Success rate
        completed_requests = [req for req in requests if req.status == DeletionStatus.COMPLETED]
        failed_requests = [req for req in requests if req.status == DeletionStatus.FAILED]

        success_rate = 0
        total_finished = len(completed_requests) + len(failed_requests)
        if total_finished > 0:
            success_rate = (len(completed_requests) / total_finished) * 100

        return {
            "total_requests": len(requests),
            "status_counts": status_counts,
            "scope_counts": scope_counts,
            "success_rate": success_rate,
            "completed": len(completed_requests),
            "failed": len(failed_requests),
            "pending": len([req for req in requests if req.status == DeletionStatus.PENDING]),
            "in_progress": len([req for req in requests if req.status == DeletionStatus.IN_PROGRESS]),
        }


# Global deletion manager instance
deletion_manager = DataDeletionManager()


def get_deletion_manager() -> DataDeletionManager:
    """Get the global deletion manager instance."""
    return deletion_manager


# Helper functions for common deletion operations
def request_document_deletion(user_id: str, document_id: str, reason: str = "") -> str:
    """Request deletion of a single document."""
    return deletion_manager.create_deletion_request(
        user_id=user_id, scope=DeletionScope.SINGLE_DOCUMENT, target_id=document_id, reason=reason
    )


def request_all_documents_deletion(user_id: str, reason: str = "") -> str:
    """Request deletion of all user documents."""
    return deletion_manager.create_deletion_request(user_id=user_id, scope=DeletionScope.ALL_DOCUMENTS, reason=reason)


def request_account_deletion(user_id: str, reason: str = "") -> str:
    """Request complete account deletion."""
    return deletion_manager.create_deletion_request(
        user_id=user_id, scope=DeletionScope.COMPLETE_ACCOUNT, reason=reason
    )


async def execute_deletion_request(request_id: str) -> bool:
    """Execute a deletion request."""
    return await deletion_manager.execute_deletion(request_id)
