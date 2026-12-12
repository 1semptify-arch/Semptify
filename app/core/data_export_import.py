"""Legacy export/import quarantine boundary.

The pre-teardown GDPR export/import scaffold wrote export bundles and import
uploads to server temporary storage. That is incompatible with Semptify's
zero-possession boundary, so this module now fails closed. The canonical
tenant-owned document export is ``/api/vault/export``; a broader record-export
surface requires its own approved vault-native design.
"""

from __future__ import annotations

from typing import Any, NoReturn

CANONICAL_DOCUMENT_EXPORT = "/api/vault/export"
QUARANTINE_ERROR = "legacy_export_import_quarantined"
QUARANTINE_MESSAGE = (
    "Legacy server-side export/import is quarantined. "
    "Use /api/vault/export for the tenant-owned document archive."
)


class ExportImportQuarantinedError(RuntimeError):
    """Raised when code tries to use the retired server-side export/import path."""


def quarantine_detail() -> dict[str, Any]:
    """Machine-readable quarantine status shared by the API and tests."""
    return {
        "error": QUARANTINE_ERROR,
        "message": QUARANTINE_MESSAGE,
        "canonical_document_export": CANONICAL_DOCUMENT_EXPORT,
        "server_side_artifacts": False,
        "import_supported": False,
    }


class DataExportImportManager:
    """Fail-closed compatibility shell for the removed export/import manager.

    No export or import jobs can be created here. The empty job dictionaries
    remain only so read-only introspection keeps its historical shape without
    reintroducing server-side artifacts.
    """

    def __init__(self):
        self.active_exports: dict[str, dict[str, Any]] = {}
        self.active_imports: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _fail_closed(operation: str) -> NoReturn:
        raise ExportImportQuarantinedError(f"Legacy export/import {operation} is quarantined")

    def create_export_request(
        self, user_id: str, export_type: Any, format: Any, filters: dict[str, Any] | None = None
    ) -> str:
        """Reject legacy export-job creation before user data is touched."""
        self._fail_closed("export creation")

    def create_import_request(
        self, user_id: str, import_type: str, format: Any, validation_required: bool = True
    ) -> str:
        """Reject legacy import-job creation before user data is touched."""
        self._fail_closed("import creation")

    async def process_export_request(self, export_id: str) -> bool:
        """Reject legacy export processing; no server artifact is produced."""
        self._fail_closed("export processing")

    def get_export_request(self, export_id: str) -> dict[str, Any] | None:
        """Return a tracked legacy export request if one was injected in memory."""
        return self.active_exports.get(export_id)

    def get_user_exports(self, user_id: str) -> list[dict[str, Any]]:
        """Return tracked exports for one user; normally empty because creation is closed."""
        return [request for request in self.active_exports.values() if request.get("user_id") == user_id]

    def cleanup_expired_exports(self) -> None:
        """Reject legacy cleanup because no server artifact lifecycle exists."""
        self._fail_closed("cleanup")

    def get_statistics(self) -> dict[str, Any]:
        """Report truthful zeroed statistics plus the quarantine boundary."""
        return {
            "quarantined": True,
            "active_exports": len(self.active_exports),
            "active_imports": len(self.active_imports),
            "total_exports": 0,
            "completed_exports": 0,
            "total_imports": 0,
            "completed_imports": 0,
            "exported_documents": 0,
            "imported_documents": 0,
            "server_side_export_artifacts": False,
            "server_side_import_storage": False,
            "export_retention_days": 0,
            "canonical_document_export": CANONICAL_DOCUMENT_EXPORT,
        }


_export_import_manager: DataExportImportManager | None = None


def get_export_import_manager() -> DataExportImportManager:
    """Get the process-local fail-closed manager."""
    global _export_import_manager

    if _export_import_manager is None:
        _export_import_manager = DataExportImportManager()

    return _export_import_manager


def create_export_request(
    user_id: str, export_type: Any, format: Any, filters: dict[str, Any] | None = None
) -> str:
    """Fail closed for legacy callers."""
    return get_export_import_manager().create_export_request(user_id, export_type, format, filters)


def create_import_request(
    user_id: str, import_type: str, format: Any, validation_required: bool = True
) -> str:
    """Fail closed for legacy callers."""
    return get_export_import_manager().create_import_request(user_id, import_type, format, validation_required)


async def process_export_request(export_id: str) -> bool:
    """Fail closed for legacy callers."""
    return await get_export_import_manager().process_export_request(export_id)


def get_export_request(export_id: str) -> dict[str, Any] | None:
    """Return a tracked export request, normally None because creation is closed."""
    return get_export_import_manager().get_export_request(export_id)


def get_user_exports(user_id: str) -> list[dict[str, Any]]:
    """Return tracked exports for a user, normally empty because creation is closed."""
    return get_export_import_manager().get_user_exports(user_id)


def cleanup_expired_exports() -> None:
    """Fail closed for legacy cleanup callers."""
    get_export_import_manager().cleanup_expired_exports()


def get_export_statistics() -> dict[str, Any]:
    """Return truthful quarantine statistics."""
    return get_export_import_manager().get_statistics()
