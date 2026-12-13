"""
Semptify SDK - Document Client

Handles document upload, management, and analysis.
"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from .base import BaseClient
from .exceptions import UnsupportedOperationError

VAULT_UPLOAD_PATH = "/api/vault/upload"
DC_INTAKE_UPLOAD_AUTO_PATH = "/api/dc/intake/upload/auto"
DOCUMENTS_PROCESS_PATH = "/api/documents/process"
DOCUMENTS_LIST_PATH = "/api/documents/"


def _parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse an API ISO timestamp without inventing a replacement time."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _document_from_response(
    response: dict,
    fallback_filename: str = "",
    fallback_document_type: str | None = None,
    fallback_description: str | None = None,
    fallback_tags: list[str] | None = None,
) -> "Document":
    """Map the real vault/documents response shapes onto the SDK document model."""
    tags_value = response.get("tags")
    if isinstance(tags_value, str):
        tags = [tag for tag in tags_value.split(",") if tag]
    elif isinstance(tags_value, list):
        tags = tags_value
    else:
        tags = fallback_tags or []

    filename = response.get("filename") or fallback_filename
    return Document(
        id=response.get("id", ""),
        filename=filename,
        original_filename=response.get("original_filename") or filename,
        file_size=response.get("file_size", 0),
        mime_type=response.get("mime_type") or response.get("content_type", ""),
        document_type=response.get("document_type") or response.get("doc_type") or fallback_document_type,
        description=response.get("description") or fallback_description,
        tags=tags,
        uploaded_at=_parse_iso_datetime(response.get("uploaded_at") or response.get("created_at")),
        sha256_hash=response.get("sha256_hash"),
    )


@dataclass
class Document:
    """Document information."""

    id: str
    filename: str
    original_filename: str
    file_size: int
    mime_type: str
    document_type: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    uploaded_at: datetime | None = None
    sha256_hash: str | None = None

    def __post_init__(self):
        if self.tags is None:
            self.tags = []


@dataclass
class IntakeDocument:
    """Canonical vault-first intake result normalized for SDK callers.

    The upload/auto endpoint returns extraction counts in ``extracted_data``
    and issue counts in ``issues_found``, not detailed server-side issue lists.
    """

    id: str
    filename: str
    status: str
    document_type: str | None = None
    vault_id: str | None = None
    extracted_data: dict | None = None
    segments: list[dict] | None = None
    timeline_events: int = 0
    issues_found: int = 0
    message: str | None = None

    def __post_init__(self):
        if self.extracted_data is None:
            self.extracted_data = {}
        if self.segments is None:
            self.segments = []


class DocumentClient(BaseClient):
    """Client for document operations."""

    def upload(
        self,
        file: str | Path | BinaryIO,
        filename: str | None = None,
        document_type: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        access_token: str | None = None,
    ) -> Document:
        """
        Upload a document to the tenant vault without running analysis.

        This uses the service-level vault upload route. Use ``intake_upload``
        for the canonical one-step tenant upload+read flow, or call
        ``process_vault_document`` with the returned vault id when the full
        documents pipeline is needed.

        Args:
            file: File path, Path object, or file-like object
            filename: Override filename (optional)
            document_type: Document type classification
            description: Document description
            tags: List of tags
            access_token: Storage token, or ``auto`` to resolve the authenticated session token

        Returns:
            Uploaded vault document information
        """
        # Handle file input
        if isinstance(file, (str, Path)):
            file_path = Path(file)
            filename = filename or file_path.name
            with open(file_path, "rb") as f:
                content = f.read()
        else:
            content = file.read()
            filename = filename or getattr(file, "name", "document")

        # Prepare form data
        files = {"file": (filename, content)}
        data = {"access_token": access_token or "auto"}

        if document_type:
            data["document_type"] = document_type
        if description:
            data["description"] = description
        if tags:
            data["tags"] = ",".join(tags)

        response = self.post(VAULT_UPLOAD_PATH, files=files, data=data)
        return _document_from_response(
            response,
            fallback_filename=filename,
            fallback_document_type=document_type,
            fallback_description=description,
            fallback_tags=tags,
        )

    def intake_upload(
        self,
        file: str | Path | BinaryIO,
        filename: str | None = None,
    ) -> IntakeDocument:
        """
        Upload a document through the canonical vault-first intake route.

        Args:
            file: File path, Path object, or file-like object
            filename: Override filename (optional)

        Returns:
            Intake document with extraction results
        """
        # Handle file input
        if isinstance(file, (str, Path)):
            file_path = Path(file)
            filename = filename or file_path.name
            with open(file_path, "rb") as f:
                content = f.read()
        else:
            content = file.read()
            filename = filename or getattr(file, "name", "document")

        files = {"file": (filename, content)}
        response = self.post(DC_INTAKE_UPLOAD_AUTO_PATH, files=files)

        return IntakeDocument(
            id=response.get("id", ""),
            filename=response.get("filename", filename),
            status=response.get("status", "received"),
            document_type=response.get("document_type") or response.get("doc_type"),
            vault_id=response.get("vault_id"),
            extracted_data=response.get("extracted_data") or {},
            segments=response.get("segments") or [],
            timeline_events=response.get("timeline_events", 0),
            issues_found=response.get("issues_found", 0),
            message=response.get("message"),
        )

    def process_vault_document(self, vault_id: str, case_number: str | None = None) -> dict[str, Any]:
        """
        Process an already-vaulted document through the documents pipeline.

        Args:
            vault_id: Vault document id returned by ``upload`` or vault intake
            case_number: Optional ephemeral case-number hint for this processing pass

        Returns:
            Raw processing response, including the process-local document id,
            classification, extraction counts, and overlay-write status.
        """
        data = {"vault_id": vault_id}
        if case_number:
            data["case_number"] = case_number
        return self.post(DOCUMENTS_PROCESS_PATH, data=data)

    def get_document(self, doc_id: str) -> Document:
        """
        Get a process-local pipeline document by ID.

        ``doc_id`` is the ephemeral processing id returned by ``process_vault_document``,
        not a durable vault record id. Process-local detail disappears when the
        server restarts; durable document metadata remains in the tenant vault.

        Args:
            doc_id: Process-local document ID

        Returns:
            Document information
        """
        response = self.get(f"/api/documents/{doc_id}")
        return _document_from_response(response)

    def list_documents(
        self,
        document_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Document]:
        """
        List documents.

        Args:
            document_type: Filter by document type
            limit: Maximum number of documents to return
            offset: Number of documents to skip

        Returns:
            List of documents
        """
        params = {}
        if document_type:
            params["doc_type"] = document_type

        response = self.get(DOCUMENTS_LIST_PATH, params=params)
        documents = response if isinstance(response, list) else response.get("documents", [])
        documents = documents[offset : offset + limit]

        return [_document_from_response(doc) for doc in documents]

    def delete_document(self, doc_id: str) -> bool:
        """
        Delete a durable vault document.

        ``/api/documents`` has no delete route. Deletion is owned by the vault
        API and restricted server-side to the tenant who owns the document.

        Args:
            doc_id: Durable vault document ID (not a process-local pipeline id)

        Returns:
            True if deleted successfully
        """
        BaseClient.delete(self, f"/api/vault/{doc_id}")
        return True

    def download(self, doc_id: str, output_path: str | Path | None = None) -> bytes:
        """
        Download original bytes for a durable vault document.

        Args:
            doc_id: Durable vault document ID (not a process-local pipeline id)
            output_path: Optional path to save the file

        Returns:
            Document content as bytes
        """
        response = self.client.get(f"/api/documents/{doc_id}/download")
        content = self._handle_binary_response(response)

        if output_path:
            Path(output_path).write_bytes(content)

        return content

    def get_intake_status(self, doc_id: str) -> dict[str, Any]:
        """Legacy process-memory intake status is not a vault-first API."""
        raise UnsupportedOperationError(
            "get_intake_status is unsupported: /api/intake/status/{id} belongs "
            "to the legacy process-memory intake surface, not the vault-first "
            "document contract. Use intake_upload() or process_vault_document() "
            "and keep the returned ids/status from those real responses."
        )

    def get_critical_issues(self) -> list[dict[str, Any]]:
        """Legacy aggregate critical issues have no vault-first equivalent."""
        raise UnsupportedOperationError(
            "get_critical_issues is unsupported: there is no vault-first "
            "aggregate critical-issues endpoint. Process documents through "
            "process_vault_document() and use their per-document intelligence "
            "responses instead of the legacy process-memory aggregate."
        )

    def get_upcoming_deadlines(self, days: int = 14) -> list[dict[str, Any]]:
        """Legacy aggregate intake deadlines have no vault-first equivalent."""
        raise UnsupportedOperationError(
            "get_upcoming_deadlines is unsupported: there is no vault-first "
            "aggregate intake-deadlines endpoint. Deadline data must come from "
            "the canonical timeline/calendar surfaces, not /api/intake/deadlines."
        )
