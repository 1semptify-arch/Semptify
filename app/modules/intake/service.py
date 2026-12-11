"""
Document Notarization Service

Provides tamper-proof documentation of document reception, storage, and processing.
Creates timestamped, certified records that prove:
- Document received and authenticated
- Original content hash
- Storage location
- Chain of custody
- Processing history

Uses the document registry for integrity verification.

Privacy boundary: notarization records are process-memory only and retain only
integrity metadata. Tenant-authored filenames, usernames, storage paths,
free-text metadata, IP addresses, and user agents are accepted only for legacy
caller compatibility and are discarded before records are constructed.
"""

import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from app.core.id_gen import make_id
from app.core.utc import utc_now

logger = logging.getLogger(__name__)

PRIVACY_NOT_RETAINED = "not-retained"

_SAFE_STORAGE_PROVIDERS = frozenset(
    {
        "google_drive",
        "googledrive",
        "gdrive",
        "dropbox",
        "onedrive",
        "r2",
        "cloudflare_r2",
        "local",
    }
)

_SAFE_FILE_EXTENSIONS = frozenset(
    {
        "bmp",
        "csv",
        "doc",
        "docx",
        "eml",
        "gif",
        "heic",
        "jpeg",
        "jpg",
        "m4a",
        "mov",
        "mp3",
        "mp4",
        "msg",
        "pdf",
        "png",
        "rtf",
        "tif",
        "tiff",
        "txt",
        "wav",
        "webp",
        "xls",
        "xlsx",
    }
)


def _safe_storage_provider(value: str | None) -> str:
    normalized = (value or "").strip().lower()
    return normalized if normalized in _SAFE_STORAGE_PROVIDERS else "unknown"


def _privacy_safe_registry_filename(filename: str, file_hash: str) -> str:
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    if extension not in _SAFE_FILE_EXTENSIONS:
        extension = "bin"
    return f"notarized-{file_hash[:12]}.{extension}"


def _privacy_safe_registry_event(entry: Any, user_id: str) -> dict[str, Any]:
    timestamp = getattr(entry, "timestamp", "")
    if hasattr(timestamp, "isoformat"):
        timestamp = timestamp.isoformat()

    action = getattr(entry, "action", "recorded")
    action = getattr(action, "value", action)
    action_text = str(action).replace("_", " ")

    actor = getattr(entry, "actor", "system")
    if actor == "system":
        safe_actor = "system"
    elif actor == user_id:
        safe_actor = user_id
    else:
        safe_actor = "user"

    return {
        "event": "registry",
        "timestamp": str(timestamp),
        "actor": safe_actor,
        "action": f"Registry {action_text}",
        "hash": getattr(entry, "integrity_hash", None),
        "location": "registry",
    }

try:
    from app.services.document_registry import (
        DocumentRegistry,
    )

    HAS_REGISTRY = True
except ImportError:
    HAS_REGISTRY = False
    logger.warning("Document Registry not available")


# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class NotarizationRecord:
    """
    Notarization of a document upload event.

    Proves:
    - Document received at specific time
    - Content not tampered with (via hash)
    - Which pseudonymous user uploaded it
    - Which storage provider category received it

    Sensitive caller-supplied metadata is deliberately not retained.
    """

    notarization_id: str  # Unique identifier (SEM-NOT-XXXXX)
    document_id: str  # Vault or system document ID
    user_id: str
    username: str  # Legacy compatibility field; always blank

    # Content verification
    file_hash: str  # SHA-256 of original file
    file_size: int  # Original file size in bytes
    mime_type: str  # Original MIME type

    # Metadata
    original_filename: str  # Legacy compatibility field; always blank
    document_type: str | None  # Legacy compatibility field; never retained
    description: str | None  # Legacy compatibility field; never retained
    tags: list[str]  # Legacy compatibility field; always empty

    # Location
    storage_path: str  # Legacy compatibility field; always blank
    storage_provider: str  # google_drive, dropbox, onedrive, local

    # Timestamp & Source
    notarized_at: str  # ISO 8601 timestamp
    notarized_by: str  # System that created notarization
    ip_address: str | None  # Legacy compatibility field; never retained
    user_agent: str | None  # Legacy compatibility field; never retained

    # Status
    status: str  # notarized, verified, registered, processing

    # Chain of custody
    registry_id: str | None = None  # Reference to document registry
    certificate_hash: str | None = None  # Hash of this notarization itself

    # Metadata tracking
    upload_method: str = "web"  # web, api, file_picker, etc.
    upload_context: dict[str, Any] | None = None  # additional context

    def __post_init__(self):
        self.username = ""
        self.original_filename = ""
        self.document_type = None
        self.description = None
        self.tags = []
        self.storage_path = ""
        self.ip_address = None
        self.user_agent = None
        self.upload_context = None
        self.storage_provider = _safe_storage_provider(self.storage_provider)
        self.notarized_by = "DocumentNotarizationService"

    def to_dict(self) -> dict:
        data = asdict(self)
        data.update(
            username="",
            original_filename="",
            document_type=None,
            description=None,
            tags=[],
            storage_path="",
            ip_address=None,
            user_agent=None,
            upload_context=None,
            storage_provider=_safe_storage_provider(self.storage_provider),
            notarized_by="DocumentNotarizationService",
        )
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "NotarizationRecord":
        return cls(**dict(data))

    def get_notarization_hash(self) -> str:
        """Generate hash of this notarization record for integrity verification."""
        hashable = {
            "schema": "notarization-v2",
            "notarization_id": self.notarization_id,
            "document_id": self.document_id,
            "user_id": self.user_id,
            "file_hash": self.file_hash,
            "file_size": self.file_size,
            "mime_type": self.mime_type,
            "storage_provider": _safe_storage_provider(self.storage_provider),
            "notarized_at": self.notarized_at,
        }
        content = json.dumps(hashable, sort_keys=True)
        return hashlib.sha256(content.encode()).hexdigest()


@dataclass
class DocumentNotarization:
    """Complete notarization event with verification results."""

    notarization: NotarizationRecord
    verification_status: str  # verified, tampered, pending
    registry_status: str | None  # Original, Copy, Superseded, etc.
    created_at: datetime
    verified_at: datetime | None = None


# =============================================================================
# Notarization Service
# =============================================================================


class DocumentNotarizationService:
    """
    Service for creating and verifying document notarizations.

    Usage:
    ```python
    service = DocumentNotarizationService()

    # On upload
    notarization = await service.notarize_upload(
        file_content=file_bytes,
        filename="lease.pdf",
        user_id="user_123",
        username="",
        storage_path="",
        storage_provider="google_drive",
    )

    # Later verification
    status = await service.verify_notarization(notarization_id)
    ```
    """

    def __init__(self):
        self.registry = DocumentRegistry() if HAS_REGISTRY else None
        self._notarizations: dict[str, NotarizationRecord] = {}  # Memory cache

    async def notarize_upload(
        self,
        file_content: bytes,
        filename: str,
        user_id: str,
        username: str,
        storage_path: str,
        storage_provider: str,
        document_type: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        upload_method: str = "web",
        upload_context: dict[str, Any] | None = None,
    ) -> NotarizationRecord:
        """
        Create a notarization record for an uploaded document.

        This proves:
        - Document received at specific time
        - Content integrity (via hash)
        - Pseudonymous uploader linkage
        - Storage provider category

        Args:
            file_content: Raw file bytes
            filename: Original filename, used transiently for MIME detection only
            user_id: Pseudonymous user ID who uploaded
            username: Legacy compatibility input; discarded
            storage_path: Legacy compatibility input; discarded
            storage_provider: Which cloud provider category (google_drive, etc.)
            document_type: Legacy compatibility input; discarded
            description: Legacy compatibility input; discarded
            tags: Legacy compatibility input; discarded
            ip_address: Legacy compatibility input; discarded
            user_agent: Legacy compatibility input; discarded
            upload_method: How document was uploaded
            upload_context: Legacy compatibility input; discarded

        Returns:
            NotarizationRecord with privacy-minimized metadata and hashes
        """
        _ = (
            username,
            storage_path,
            document_type,
            description,
            tags,
            ip_address,
            user_agent,
            upload_context,
        )

        # Generate unique identifiers
        notarization_id = self._generate_notarization_id()
        document_id = make_id("doc")

        # Calculate file hash
        file_hash = hashlib.sha256(file_content).hexdigest()
        file_size = len(file_content)

        # Determine MIME type
        mime_type = self._detect_mime_type(filename)

        # Create notarization record
        notarization = NotarizationRecord(
            notarization_id=notarization_id,
            document_id=document_id,
            user_id=user_id,
            username="",
            file_hash=file_hash,
            file_size=file_size,
            mime_type=mime_type,
            original_filename="",
            document_type=None,
            description=None,
            tags=[],
            storage_path="",
            storage_provider=storage_provider,
            notarized_at=utc_now().isoformat(),
            notarized_by="DocumentNotarizationService",
            ip_address=None,
            user_agent=None,
            status="notarized",
            upload_method=upload_method,
            upload_context=None,
        )

        # Calculate notarization hash
        notarization.certificate_hash = notarization.get_notarization_hash()

        # Register in document registry if available
        if self.registry and HAS_REGISTRY:
            try:
                registry_result = self.registry.register_document(
                    user_id=user_id,
                    content=file_content,
                    filename=_privacy_safe_registry_filename(filename, file_hash),
                    mime_type=mime_type,
                )
                notarization.registry_id = registry_result.document_id
                notarization.status = "registered"
                logger.info(f"Document {document_id} registered in registry: {notarization.registry_id}")
            except Exception as e:
                logger.warning(f"Failed to register document in registry: {e}")

        # Cache in memory
        self._notarizations[notarization_id] = notarization

        logger.info("Document notarized: %s (%d bytes)", notarization_id, file_size)

        return notarization

    async def verify_notarization(
        self,
        notarization_id: str,
        file_content: bytes | None = None,
    ) -> dict[str, Any]:
        """
        Verify a notarization record.

        Checks:
        - Notarization record exists
        - Hash is valid (self-verification)
        - If file provided, verify content matches original hash
        - Registry status if registered

        Returns:
            Verification result with status and details
        """
        # Get notarization
        if notarization_id not in self._notarizations:
            return {
                "status": "not_found",
                "verified": False,
                "error": f"Notarization {notarization_id} not found",
            }

        notarization = self._notarizations[notarization_id]

        # Verify notarization hash
        expected_hash = notarization.get_notarization_hash()
        if notarization.certificate_hash != expected_hash:
            return {
                "status": "tampered",
                "verified": False,
                "error": "Notarization record hash mismatch - record may be tampered",
                "expected_hash": expected_hash,
                "actual_hash": notarization.certificate_hash,
            }

        result = {
            "status": "verified",
            "verified": True,
            "notarization_id": notarization_id,
            "document_id": notarization.document_id,
            "notarized_at": notarization.notarized_at,
            "file_hash": notarization.file_hash,
            "file_size": notarization.file_size,
            "original_filename": PRIVACY_NOT_RETAINED,
            "storage_location": _safe_storage_provider(notarization.storage_provider),
        }

        # If file content provided, verify it matches
        if file_content is not None:
            content_hash = hashlib.sha256(file_content).hexdigest()
            if content_hash != notarization.file_hash:
                result["content_status"] = "tampered"
                result["content_verified"] = False
                result["error"] = "File content does not match original hash"
            else:
                result["content_status"] = "verified"
                result["content_verified"] = True

        # Check registry status
        if notarization.registry_id and self.registry:
            try:
                registry_doc = self.registry.get_document(notarization.registry_id)
                if registry_doc:
                    status = getattr(registry_doc, "status", None)
                    result["registry_status"] = getattr(status, "value", status)
            except Exception as e:
                logger.warning(f"Failed to check registry status: {e}")

        return result

    async def create_chain_of_custody(
        self,
        notarization_id: str,
    ) -> list[dict[str, Any]]:
        """
        Get complete chain of custody for a document from notarization and registry.

        Returns list of events showing:
        - Document upload (notarization)
        - Registrations/copies
        - Modifications/supersedes
        - Processing events
        """
        if notarization_id not in self._notarizations:
            return []

        notarization = self._notarizations[notarization_id]
        chain = [
            {
                "event": "upload",
                "timestamp": notarization.notarized_at,
                "actor": notarization.user_id,
                "action": "Uploaded document",
                "hash": notarization.file_hash,
                "location": _safe_storage_provider(notarization.storage_provider),
            }
        ]

        # Get registry chain if available
        if notarization.registry_id and self.registry:
            try:
                registry_chain = self.registry.get_custody_chain(notarization.registry_id)
                chain.extend(_privacy_safe_registry_event(entry, notarization.user_id) for entry in registry_chain)
            except Exception as e:
                logger.warning(f"Failed to get registry chain: {e}")

        return chain

    def _generate_notarization_id(self) -> str:
        """Generate unique notarization ID."""
        return make_id("not")

    def _detect_mime_type(self, filename: str) -> str:
        """Detect MIME type from filename."""
        import mimetypes

        mime_type, _ = mimetypes.guess_type(filename)
        return mime_type or "application/octet-stream"


# =============================================================================
# Singleton Instance
# =============================================================================

_notarization_service: DocumentNotarizationService | None = None


async def get_notarization_service() -> DocumentNotarizationService:
    """Get or create notarization service singleton."""
    global _notarization_service
    if _notarization_service is None:
        _notarization_service = DocumentNotarizationService()
    return _notarization_service
