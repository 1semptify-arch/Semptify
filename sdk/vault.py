"""
Semptify SDK - Vault Client

Client for the live vault document API. The server-side vault stores certified
documents in the tenant's own cloud storage; it has no item-permission,
client-side encryption, lock/unlock, or vault-wide audit API.
"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from .base import BaseClient

VAULT_UPLOAD_PATH = "/api/vault/upload"
VAULT_LIST_PATH = "/api/vault/"


def _vault_document_path(document_id: str) -> str:
    return f"/api/vault/{document_id}"


def _parse_iso_datetime(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


def _vault_document_from_response(response: dict, fallback_filename: str = "") -> "VaultDocument":
    filename = response.get("filename") or response.get("original_filename") or fallback_filename
    return VaultDocument(
        id=response.get("id") or response.get("vault_id") or "",
        filename=filename,
        original_filename=response.get("original_filename") or filename,
        file_size=response.get("file_size", 0),
        mime_type=response.get("mime_type") or response.get("content_type", ""),
        sha256_hash=response.get("sha256_hash"),
        certificate_id=response.get("certificate_id"),
        uploaded_at=_parse_iso_datetime(response.get("uploaded_at") or response.get("created_at")),
        event_date=_parse_iso_datetime(response.get("event_date")),
        received_date=_parse_iso_datetime(response.get("received_date")),
        document_type=response.get("document_type") or response.get("doc_type"),
        storage_provider=response.get("storage_provider", ""),
        storage_path=response.get("storage_path", ""),
        processed=response.get("processed", False),
    )


@dataclass
class VaultDocument:
    """A certified document in the tenant-owned vault."""

    id: str
    filename: str
    original_filename: str
    file_size: int
    mime_type: str
    sha256_hash: str | None = None
    certificate_id: str | None = None
    uploaded_at: datetime | None = None
    event_date: datetime | None = None
    received_date: datetime | None = None
    document_type: str | None = None
    storage_provider: str = ""
    storage_path: str = ""
    processed: bool = False


class VaultClient(BaseClient):
    """Client for live vault document operations."""

    def upload(
        self,
        file: str | Path | BinaryIO,
        filename: str | None = None,
        document_type: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        access_token: str | None = None,
    ) -> VaultDocument:
        """
        Upload a document to the tenant-owned vault.

        This is the service-level storage operation: it stores and certifies
        bytes but does not run the document-intelligence pipeline. Use
        ``DocumentClient.intake_upload()`` for the canonical upload+read flow,
        then ``DocumentClient.process_vault_document()`` when full processing
        is needed.
        """
        if isinstance(file, (str, Path)):
            file_path = Path(file)
            filename = filename or file_path.name
            content = file_path.read_bytes()
        else:
            content = file.read()
            filename = filename or getattr(file, "name", "document")

        files = {"file": (filename, content)}
        data = {"access_token": access_token or "auto"}
        if document_type:
            data["document_type"] = document_type
        if description:
            data["description"] = description
        if tags:
            data["tags"] = ",".join(tags)

        response = self.post(VAULT_UPLOAD_PATH, files=files, data=data)
        return _vault_document_from_response(response, fallback_filename=filename)

    def list_files(
        self,
        document_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[VaultDocument]:
        """
        List certified user-visible vault documents.

        This lists document metadata under the tenant's Vault document store.
        It does not enumerate hidden ``.semptify`` system folders or arbitrary
        cloud-storage paths. ``limit``/``offset`` are client-side slices
        because the live route returns the filtered vault document list.
        """
        params = {}
        if document_type:
            params["document_type"] = document_type

        response = self.get(VAULT_LIST_PATH, params=params)
        rows = response.get("documents", []) if isinstance(response, dict) else []
        return [_vault_document_from_response(row) for row in rows[offset : offset + limit]]

    def download(self, document_id: str, output_path: str | Path | None = None) -> bytes:
        """
        Download original bytes for a vault document.

        Args:
            document_id: Durable vault document id (not a process-local id)
            output_path: Optional local path to write the bytes
        """
        response = self.client.get(f"{_vault_document_path(document_id)}/download")
        content = self._handle_binary_response(response)
        if output_path:
            Path(output_path).write_bytes(content)
        return content

    def delete(self, document_id: str) -> bool:
        """
        Delete a vault document through the live destructive vault route.

        The server restricts this operation to tenant-owned documents and
        requires RED/high-assurance access. Certificates are retained for the
        audit trail according to the vault route contract.
        """
        BaseClient.delete(self, _vault_document_path(document_id))
        return True
