"""Quarantined legacy export/import API.

The pre-teardown implementation wrote export bundles and import uploads to
server temporary storage. Those endpoints now fail closed with HTTP 410 before
request data is used. The canonical tenant-owned document export is
``/api/vault/export``.
"""

from typing import NoReturn

from fastapi import APIRouter, HTTPException

from app.core.data_export_import import CANONICAL_DOCUMENT_EXPORT, QUARANTINE_MESSAGE, quarantine_detail

router = APIRouter()


def _raise_legacy_quarantined() -> NoReturn:
    raise HTTPException(status_code=410, detail=quarantine_detail())


# =============================================================================
# Quarantined export endpoints
# =============================================================================


@router.post("/export/request")
async def create_export_request_endpoint():
    """Legacy server-side export requests are disabled."""
    _raise_legacy_quarantined()


@router.post("/export/{export_id}/process")
async def process_export_endpoint(export_id: str):
    """Legacy export processing is disabled; no server artifact exists."""
    _raise_legacy_quarantined()


@router.get("/export/statistics")
async def get_export_statistics_endpoint():
    """Legacy export statistics are disabled with the artifact lifecycle."""
    _raise_legacy_quarantined()


@router.get("/export/{export_id}")
async def get_export_status_endpoint(export_id: str):
    """Legacy export status lookup is disabled."""
    _raise_legacy_quarantined()


@router.get("/export/{export_id}/download")
async def download_export_endpoint(export_id: str):
    """Legacy downloads are disabled; use the canonical vault export."""
    _raise_legacy_quarantined()


@router.get("/exports")
async def get_user_exports_endpoint():
    """Legacy export history is not retained server-side."""
    _raise_legacy_quarantined()


@router.delete("/export/{export_id}")
async def delete_export_endpoint(export_id: str):
    """Legacy export deletion is disabled because no artifact lifecycle exists."""
    _raise_legacy_quarantined()


# =============================================================================
# Quarantined import endpoints
# =============================================================================


@router.post("/import/prepare")
async def prepare_import_endpoint():
    """Server-side import preparation is disabled."""
    _raise_legacy_quarantined()


@router.post("/import/upload/{import_id}")
async def upload_import_file_endpoint(import_id: str):
    """Reject import uploads before multipart content is parsed or stored."""
    _raise_legacy_quarantined()


@router.post("/import/{import_id}/process")
async def process_import_endpoint(import_id: str):
    """Server-side import processing is disabled."""
    _raise_legacy_quarantined()


# =============================================================================
# Truthful discovery endpoint
# =============================================================================


@router.get("/supported-formats")
async def get_supported_formats_endpoint():
    """Describe the quarantine instead of advertising unsupported formats."""
    return {
        "status": "quarantined",
        "message": QUARANTINE_MESSAGE,
        "export_formats": [],
        "import_formats": [],
        "import_supported": False,
        "server_side_export_artifacts": False,
        "server_side_import_storage": False,
        "export_retention_days": 0,
        "canonical_document_export": CANONICAL_DOCUMENT_EXPORT,
        "notes": [
            "Legacy export/import job endpoints return HTTP 410 before request data is used.",
            "The tenant-owned document archive is available at /api/vault/export.",
            "A broader record-export surface requires an approved vault-native design.",
        ],
    }


@router.post("/cleanup")
async def cleanup_exports_endpoint():
    """Legacy artifact cleanup is disabled because artifacts are never created."""
    _raise_legacy_quarantined()
