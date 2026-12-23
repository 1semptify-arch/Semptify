"""
Document Registry & Chain of Custody System

Provides:
- Unique Document IDs with timestamp encoding
- Tamper-proof hashing (SHA-256 + metadata hash)
- Per-user duplicate detection with copy marking
- Forgery/alteration detection with privacy-safe alert metadata
- Ephemeral chain of custody records

Privacy boundary:
- The registry is process-memory only. It never reads or writes server-side files.
- Original filenames, case numbers, IP addresses, device information, free-text
  tenant-authored details, and document-derived alert evidence are not retained
  in registry records.
- Durable certification metadata belongs in the tenant's own vault overlay.

Every document gets:
1. Unique SEMPTIFY Document ID (SEM-YYYY-NNNNNN-XXXX)
2. Intake timestamp (UTC, ISO 8601)
3. Content hash (SHA-256) - tamper detection
4. Metadata hash - tracks privacy-safe registration metadata
5. Chain of custody record for the current process lifetime
6. Integrity verification while the process-memory record exists
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from app.core.config import get_settings
from app.core.utc import utc_now

# =============================================================================
# ENUMS
# =============================================================================


class DocumentStatus(StrEnum):
    """Document registry status."""

    ORIGINAL = "original"  # First instance of this document
    COPY = "copy"  # Duplicate of existing document
    MODIFIED_COPY = "modified_copy"  # Copy with detected modifications
    SUPERSEDED = "superseded"  # Replaced by newer version
    ARCHIVED = "archived"  # No longer active but preserved
    FLAGGED = "flagged"  # Flagged for review
    QUARANTINED = "quarantined"  # Suspected tampering/forgery


class IntegrityStatus(StrEnum):
    """Document integrity verification status."""

    VERIFIED = "verified"  # Hash matches, no tampering detected
    TAMPERED = "tampered"  # Content hash mismatch - file modified
    METADATA_CHANGED = "metadata_changed"  # Metadata altered
    CORRUPTED = "corrupted"  # File corrupted or unreadable
    UNVERIFIED = "unverified"  # Not yet verified


class ForgeryIndicator(StrEnum):
    """Types of forgery/alteration indicators."""

    NONE = "none"
    DATE_INCONSISTENCY = "date_inconsistency"
    SIGNATURE_ANOMALY = "signature_anomaly"
    FONT_MISMATCH = "font_mismatch"
    METADATA_TAMPERING = "metadata_tampering"
    COPY_PASTE_ARTIFACTS = "copy_paste_artifacts"
    IMAGE_MANIPULATION = "image_manipulation"
    TEXT_OVERLAY = "text_overlay"
    WHITE_OUT_DETECTED = "white_out_detected"
    DIGITAL_ALTERATION = "digital_alteration"
    TIMELINE_IMPOSSIBILITY = "timeline_impossibility"
    DUPLICATE_WITH_CHANGES = "duplicate_with_changes"


class CustodyAction(StrEnum):
    """Chain of custody actions."""

    RECEIVED = "received"
    VERIFIED = "verified"
    PROCESSED = "processed"
    ACCESSED = "accessed"
    MODIFIED = "modified"
    EXPORTED = "exported"
    SHARED = "shared"
    FLAGGED = "flagged"
    ARCHIVED = "archived"
    INTEGRITY_CHECK = "integrity_check"


# =============================================================================
# PRIVACY-SAFE RECORD HELPERS
# =============================================================================

SAFE_CUSTODY_DETAILS = frozenset(
    {
        "Document registered",
        "Document retrieved via API",
        "Document flagged for review",
        "TAMPER DETECTED: Content hash mismatch",
        "Integrity hash mismatch: Stored combined hash invalid",
        "Integrity verified: All hashes match",
    }
)

SAFE_VERSION_CHANGES = frozenset({"Initial registration"})

SAFE_FORGERY_DESCRIPTIONS = {
    ForgeryIndicator.NONE: "Integrity review requested",
    ForgeryIndicator.DATE_INCONSISTENCY: "Date inconsistency detected",
    ForgeryIndicator.SIGNATURE_ANOMALY: "Signature anomaly detected",
    ForgeryIndicator.FONT_MISMATCH: "Font mismatch detected",
    ForgeryIndicator.METADATA_TAMPERING: "Metadata inconsistency detected",
    ForgeryIndicator.COPY_PASTE_ARTIFACTS: "Copy/paste artifacts detected",
    ForgeryIndicator.IMAGE_MANIPULATION: "Image manipulation indicators detected",
    ForgeryIndicator.TEXT_OVERLAY: "Text alteration indicators detected",
    ForgeryIndicator.WHITE_OUT_DETECTED: "Redaction/overwrite indicators detected",
    ForgeryIndicator.DIGITAL_ALTERATION: "Digital alteration indicators detected",
    ForgeryIndicator.TIMELINE_IMPOSSIBILITY: "Impossible date detected",
    ForgeryIndicator.DUPLICATE_WITH_CHANGES: "Modified duplicate detected",
}


def _safe_custody_details(details: str) -> str:
    """Return only fixed, non-authored custody detail strings."""
    return details if details in SAFE_CUSTODY_DETAILS else ""


def _safe_version_changes(changes: str) -> str:
    """Return only fixed, non-authored version detail strings."""
    return changes if changes in SAFE_VERSION_CHANGES else ""


def _safe_forgery_description(indicator: ForgeryIndicator) -> str:
    """Return a non-authored description for a forgery indicator."""
    return SAFE_FORGERY_DESCRIPTIONS.get(indicator, "Potential document integrity concern detected")


def _safe_actor(actor: str) -> str:
    """Remove legacy ``@ip``/domain suffixes from custody actor identifiers."""
    return actor.split("@", 1)[0] if "@" in actor else actor


def _integrity_metadata(document_id: str, file_size: int, mime_type: str, registered_at: datetime) -> dict:
    """Build the privacy-safe metadata preimage used for integrity hashes."""
    return {
        "schema": "registry-metadata-v2",
        "document_id": document_id,
        "file_size": file_size,
        "mime_type": mime_type,
        "registered_at": registered_at.isoformat(),
    }


# =============================================================================
# DATA CLASSES
# =============================================================================


@dataclass
class CustodyRecord:
    """Single privacy-minimized entry in chain of custody."""

    timestamp: datetime
    action: CustodyAction
    actor: str  # opaque user_id or "system"
    details: str = ""
    ip_address: str | None = None
    device_info: str | None = None
    integrity_hash: str | None = None  # Hash at time of action

    def __post_init__(self):
        self.actor = _safe_actor(self.actor)
        self.details = _safe_custody_details(self.details)
        self.ip_address = None
        self.device_info = None

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp.isoformat(),
            "action": self.action.value,
            "actor": _safe_actor(self.actor),
            "details": _safe_custody_details(self.details),
            "ip_address": None,
            "device_info": None,
            "integrity_hash": self.integrity_hash,
        }


@dataclass
class ForgeryAlert:
    """Privacy-safe alert for suspected forgery or alteration."""

    indicator: ForgeryIndicator
    severity: str  # critical, high, medium, low
    description: str
    affected_area: str | None = None
    evidence: str | None = None
    detected_at: datetime = field(default_factory=utc_now)

    def __post_init__(self):
        self.description = _safe_forgery_description(self.indicator)
        self.affected_area = None
        self.evidence = None

    def to_dict(self) -> dict:
        return {
            "indicator": self.indicator.value,
            "severity": self.severity,
            "description": _safe_forgery_description(self.indicator),
            "affected_area": None,
            "evidence": None,
            "detected_at": self.detected_at.isoformat(),
        }


@dataclass
class DocumentVersion:
    """Version record for document changes."""

    version: int
    timestamp: datetime
    content_hash: str
    changes: str
    changed_by: str

    def __post_init__(self):
        self.changes = _safe_version_changes(self.changes)
        self.changed_by = _safe_actor(self.changed_by)

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "timestamp": self.timestamp.isoformat(),
            "content_hash": self.content_hash,
            "changes": _safe_version_changes(self.changes),
            "changed_by": _safe_actor(self.changed_by),
        }


@dataclass
class RegisteredDocument:
    """A document in the registry with full tracking."""

    # Core identifiers
    document_id: str  # SEM-YYYY-NNNNNN-XXXX format
    user_id: str
    case_number: str | None = None

    # Original file info
    original_filename: str = ""
    file_size: int = 0
    mime_type: str = ""

    # Hashes for tamper-proofing
    content_hash: str = ""  # SHA-256 of file content
    metadata_hash: str = ""  # SHA-256 of metadata
    combined_hash: str = ""  # Combined verification hash

    # Status tracking
    status: DocumentStatus = DocumentStatus.ORIGINAL
    integrity_status: IntegrityStatus = IntegrityStatus.UNVERIFIED

    # Duplicate tracking
    is_duplicate: bool = False
    original_document_id: str | None = None  # If this is a copy
    duplicate_ids: list[str] = field(default_factory=list)  # IDs of copies
    duplicate_count: int = 0

    # Forgery detection
    forgery_alerts: list[ForgeryAlert] = field(default_factory=list)
    forgery_score: float = 0.0  # 0.0 = clean, 1.0 = definitely forged
    requires_review: bool = False

    # Timestamps
    registered_at: datetime = field(default_factory=utc_now)
    last_verified_at: datetime | None = None
    last_accessed_at: datetime | None = None

    # Chain of custody
    custody_chain: list[CustodyRecord] = field(default_factory=list)

    # Version history
    versions: list[DocumentVersion] = field(default_factory=list)
    current_version: int = 1

    # Storage
    storage_path: str | None = None

    # Linked intake document
    intake_document_id: str | None = None

    def __post_init__(self):
        self.case_number = None
        self.original_filename = ""
        self.storage_path = None
        self.intake_document_id = None

    def to_dict(self) -> dict:
        return {
            "document_id": self.document_id,
            "user_id": self.user_id,
            "case_number": None,
            "original_filename": "",
            "file_size": self.file_size,
            "mime_type": self.mime_type,
            "content_hash": self.content_hash,
            "metadata_hash": self.metadata_hash,
            "combined_hash": self.combined_hash,
            "status": self.status.value,
            "integrity_status": self.integrity_status.value,
            "is_duplicate": self.is_duplicate,
            "original_document_id": self.original_document_id,
            "duplicate_ids": self.duplicate_ids,
            "duplicate_count": self.duplicate_count,
            "forgery_alerts": [a.to_dict() for a in self.forgery_alerts],
            "forgery_score": self.forgery_score,
            "requires_review": self.requires_review,
            "registered_at": self.registered_at.isoformat(),
            "last_verified_at": self.last_verified_at.isoformat() if self.last_verified_at else None,
            "last_accessed_at": self.last_accessed_at.isoformat() if self.last_accessed_at else None,
            "custody_chain": [c.to_dict() for c in self.custody_chain],
            "versions": [v.to_dict() for v in self.versions],
            "current_version": self.current_version,
            "storage_path": None,
            "intake_document_id": None,
        }


# =============================================================================
# DOCUMENT ID GENERATOR
# =============================================================================


class DocumentIDGenerator:
    """Generate unique, timestamped document IDs."""

    _counter = 0
    _last_date = ""

    @classmethod
    def generate(cls) -> str:
        """
        Generate a unique document ID in format: SEM-YYYY-NNNNNN-XXXX

        SEM = Semptify prefix
        YYYY = Year
        NNNNNN = Sequential counter (resets yearly)
        XXXX = Random suffix for uniqueness
        """
        now = utc_now()
        date_part = now.strftime("%Y")

        # Reset counter for new year
        if date_part != cls._last_date:
            cls._counter = 0
            cls._last_date = date_part

        cls._counter += 1

        # Random suffix for additional uniqueness
        random_suffix = secrets.token_hex(2).upper()

        return f"SEM-{date_part}-{cls._counter:06d}-{random_suffix}"

    @classmethod
    def parse(cls, doc_id: str) -> dict | None:
        """Parse a document ID to extract components."""
        pattern = r"^SEM-(\d{4})-(\d{6})-([A-Z0-9]{4})$"
        match = re.match(pattern, doc_id)
        if match:
            return {
                "year": match.group(1),
                "sequence": int(match.group(2)),
                "suffix": match.group(3),
            }
        return None

    @classmethod
    def is_valid(cls, doc_id: str) -> bool:
        """Check if a document ID is valid format."""
        return cls.parse(doc_id) is not None


# =============================================================================
# HASH GENERATOR
# =============================================================================


class HashGenerator:
    """Generate and verify tamper-proof hashes."""

    @classmethod
    def _get_secret_key(cls) -> bytes:
        """Load the HMAC secret key from settings."""
        settings = get_settings()
        secret = getattr(settings, "secret_key", None) or getattr(settings, "SECRET_KEY", "")
        if not secret:
            raise ValueError("SECRET_KEY must be configured for document registry integrity.")
        return secret.encode()

    @classmethod
    def content_hash(cls, content: bytes) -> str:
        """Generate SHA-256 hash of file content."""
        return hashlib.sha256(content).hexdigest()

    @classmethod
    def metadata_hash(cls, metadata: dict) -> str:
        """Generate hash of document metadata."""
        # Sort keys for consistent hashing
        serialized = json.dumps(metadata, sort_keys=True, default=str)
        return hashlib.sha256(serialized.encode()).hexdigest()

    @classmethod
    def combined_hash(cls, content_hash: str, metadata_hash: str, doc_id: str) -> str:
        """Generate HMAC-based combined hash for tamper detection.
        Signs with the current key via the canonical helper."""
        from app.core.key_derivation import hmac_sign

        message = f"{doc_id}:{content_hash}:{metadata_hash}"
        return hmac_sign(message)

    @classmethod
    def verify_integrity(cls, content: bytes, metadata: dict, doc_id: str, stored_combined_hash: str) -> bool:
        """Verify document hasn't been tampered with.

        Registry hashes are long-lived — verify against the current key plus
        SECRET_KEY_HISTORY (including verify_forever entries)."""
        from app.core.key_derivation import hmac_verify

        current_content_hash = cls.content_hash(content)
        current_metadata_hash = cls.metadata_hash(metadata)
        message = f"{doc_id}:{current_content_hash}:{current_metadata_hash}"
        return hmac_verify(message, stored_combined_hash, verify_forever=True)

    @classmethod
    def generate_verification_token(cls, doc_id: str, timestamp: datetime) -> str:
        """Generate a verification token for document access."""
        message = f"{doc_id}:{timestamp.isoformat()}".encode()
        signature = hmac.new(cls._get_secret_key(), message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(signature).decode()[:32]


# =============================================================================
# FORGERY DETECTOR
# =============================================================================


class ForgeryDetector:
    """Detect potential forgery or document alterations."""

    @classmethod
    def analyze(
        cls, content: bytes, text: str, metadata: dict, filename: str, existing_docs: list[RegisteredDocument]
    ) -> tuple[list[ForgeryAlert], float]:
        """
        Analyze document for forgery indicators.

        Returns:
            tuple: (list of alerts, forgery score 0.0-1.0)
        """
        alerts = []
        score = 0.0

        # Check for date inconsistencies
        date_alerts = cls._check_date_inconsistencies(text, metadata)
        alerts.extend(date_alerts)
        score += len(date_alerts) * 0.15

        # Check for metadata tampering signs
        metadata_alerts = cls._check_metadata_tampering(metadata, filename)
        alerts.extend(metadata_alerts)
        score += len(metadata_alerts) * 0.2

        # Check for duplicate with changes
        dup_alerts = cls._check_duplicate_changes(content, text, existing_docs)
        alerts.extend(dup_alerts)
        score += len(dup_alerts) * 0.25

        # Check for timeline impossibilities
        timeline_alerts = cls._check_timeline_impossibilities(text, metadata)
        alerts.extend(timeline_alerts)
        score += len(timeline_alerts) * 0.3

        # Check for suspicious text patterns
        pattern_alerts = cls._check_suspicious_patterns(text)
        alerts.extend(pattern_alerts)
        score += len(pattern_alerts) * 0.1

        # Cap score at 1.0
        score = min(score, 1.0)

        return alerts, score

    @classmethod
    def _check_date_inconsistencies(cls, text: str, metadata: dict) -> list[ForgeryAlert]:
        """Check for inconsistent dates in document."""
        alerts = []

        # Find all dates in text
        date_patterns = [
            r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b",
            r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2})\b",
        ]

        dates_found = []
        for pattern in date_patterns:
            for match in re.finditer(pattern, text):
                try:
                    month, day, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
                    if year < 100:
                        year += 2000
                    if 1 <= month <= 12 and 1 <= day <= 31:
                        dates_found.append(datetime(year, month, day, tzinfo=UTC))
                except ValueError:
                    continue

        # Check for future dates (suspicious for historical documents)
        now = utc_now()
        for d in dates_found:
            if d > now + timedelta(days=365):  # More than a year in future
                alerts.append(
                    ForgeryAlert(
                        indicator=ForgeryIndicator.DATE_INCONSISTENCY,
                        severity="high",
                        description=f"Future date detected: {d.strftime('%Y-%m-%d')}",
                        evidence=f"Date {d.strftime('%m/%d/%Y')} is suspiciously far in the future",
                    )
                )

        # Check for very old dates in recent documents
        # (e.g., a 2020 eviction notice created in 2025)

        return alerts

    @classmethod
    def _check_metadata_tampering(cls, metadata: dict, filename: str) -> list[ForgeryAlert]:
        """Check for signs of metadata tampering."""
        alerts = []

        # Check for suspicious file properties
        if metadata.get("creation_date") and metadata.get("modification_date"):
            created = metadata.get("creation_date")
            modified = metadata.get("modification_date")

            if isinstance(created, str):
                try:
                    created = datetime.fromisoformat(created.replace("Z", "+00:00"))
                except ValueError:
                    created = None

            if isinstance(modified, str):
                try:
                    modified = datetime.fromisoformat(modified.replace("Z", "+00:00"))
                except ValueError:
                    modified = None

            if created and modified and modified < created:
                alerts.append(
                    ForgeryAlert(
                        indicator=ForgeryIndicator.METADATA_TAMPERING,
                        severity="high",
                        description="Modification date is before creation date",
                        evidence=f"Created: {created}, Modified: {modified}",
                    )
                )

        # Check for generic/suspicious software signatures
        producer = metadata.get("producer", "").lower()
        suspicious_tools = ["photoshop", "acrobat editor", "pdf editor", "nitro"]
        for tool in suspicious_tools:
            if tool in producer:
                alerts.append(
                    ForgeryAlert(
                        indicator=ForgeryIndicator.DIGITAL_ALTERATION,
                        severity="medium",
                        description=f"Document may have been edited with {tool}",
                        evidence=f"Producer: {metadata.get('producer')}",
                    )
                )

        return alerts

    @classmethod
    def _check_duplicate_changes(
        cls, content: bytes, text: str, existing_docs: list[RegisteredDocument]
    ) -> list[ForgeryAlert]:
        """Check if document is a modified copy of existing document."""
        alerts = []
        content_hash = hashlib.sha256(content).hexdigest()

        for doc in existing_docs:
            if doc.content_hash == content_hash:
                # Exact duplicate - handled elsewhere
                continue

            # Check for similar but not identical (potential modification)
            # This would need more sophisticated comparison in production
            # For now, flag if filename suggests it's related

        return alerts

    @classmethod
    def _check_timeline_impossibilities(cls, text: str, metadata: dict) -> list[ForgeryAlert]:
        """Check for timeline impossibilities in document."""
        alerts = []

        # Example: Eviction notice dated before lease start
        # Example: Court filing dated on a weekend/holiday

        # Check for dates that are impossible (Feb 30, etc.)
        impossible_dates = [
            r"\b(02|2)[/-](30|31)[/-]\d{4}\b",  # Feb 30/31
            r"\b(04|4|06|6|09|9|11)[/-]31[/-]\d{4}\b",  # Apr/Jun/Sep/Nov 31
        ]

        for pattern in impossible_dates:
            if re.search(pattern, text):
                alerts.append(
                    ForgeryAlert(
                        indicator=ForgeryIndicator.TIMELINE_IMPOSSIBILITY,
                        severity="critical",
                        description="Document contains an impossible date",
                        evidence=f"Pattern matched: {pattern}",
                    )
                )

        return alerts

    @classmethod
    def _check_suspicious_patterns(cls, text: str) -> list[ForgeryAlert]:
        """Check for suspicious text patterns indicating manipulation."""
        alerts = []
        text_lower = text.lower()

        # Check for obviously altered amounts (crossed out, changed)
        if re.search(r"\$\d+.*(?:crossed out|changed to|was \$)", text_lower):
            alerts.append(
                ForgeryAlert(
                    indicator=ForgeryIndicator.TEXT_OVERLAY,
                    severity="high",
                    description="Document shows signs of amount alteration",
                )
            )

        # Check for inconsistent formatting (different fonts mentioned or visible)
        # In production, this would analyze actual font metadata

        return alerts


# =============================================================================
# DOCUMENT REGISTRY
# =============================================================================


class DocumentRegistry:
    """
    Central registry for all documents with full tracking.

    Features:
    - Unique document ID generation
    - Tamper-proof hashing
    - Tenant-scoped duplicate detection
    - Forgery detection
    - Privacy-minimized transient custody records
    """

    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self, storage_dir: str = "data/registry"):
        if self._initialized:
            return

        # Backward-compatible constructor argument only. The registry is
        # deliberately memory-only; this path is never opened, created, read,
        # or written because server-side persistence violates zero-possession.
        self.storage_dir = Path(storage_dir)

        self._documents: dict[str, RegisteredDocument] = {}
        self._hash_index: dict[tuple[str, str], str] = {}  # (user_id, content_hash) -> document_id
        self._case_index: dict[str, list[str]] = {}  # retained as an empty compatibility surface
        self._user_index: dict[str, list[str]] = {}  # user_id -> document_ids

        self._initialized = True

    @staticmethod
    def _hash_key(user_id: str, content_hash: str) -> tuple[str, str]:
        """Scope duplicate detection to the owning tenant."""
        return (user_id, content_hash)

    # stub-detector: ignore -- zero-possession design never loads server-side registry files
    def _load_registry(self):
        """Server-side registry persistence is disabled; never load legacy files."""
        return

    # stub-detector: ignore -- zero-possession design never writes server-side registry files
    def _save_registry(self):
        """Server-side registry persistence is disabled; never write registry files."""
        return

    def register_document(
        self,
        user_id: str,
        content: bytes,
        filename: str,
        mime_type: str,
        case_number: str | None = None,
        intake_document_id: str | None = None,
        ip_address: str | None = None,
        device_info: str | None = None,
    ) -> RegisteredDocument:
        """
        Register a new document in the system.

        Returns RegisteredDocument with:
        - Unique document ID
        - Tamper-proof hashes
        - Duplicate detection results
        - Forgery analysis results
        - Initial custody record
        """
        # Compatibility inputs accepted by the historical API but never retained.
        # They may be present in the request for the caller's own processing;
        # zero-possession records must not store them server-side.
        _ = (case_number, intake_document_id, ip_address, device_info)

        # Generate hashes
        content_hash = HashGenerator.content_hash(content)
        hash_key = self._hash_key(user_id, content_hash)

        # Check for a duplicate belonging to the same tenant only. A global
        # content index would be a cross-tenant possession oracle.
        is_duplicate = False
        original_doc_id = None
        status = DocumentStatus.ORIGINAL

        if hash_key in self._hash_index:
            is_duplicate = True
            original_doc_id = self._hash_index[hash_key]
            status = DocumentStatus.COPY

            # Update original's duplicate tracking
            if original_doc_id in self._documents:
                original = self._documents[original_doc_id]
                original.duplicate_count += 1

        # Generate document ID
        doc_id = DocumentIDGenerator.generate()
        registered_at = utc_now()

        # Build privacy-safe metadata for hashing. Filenames, case numbers,
        # and user-supplied free text are deliberately outside the preimage.
        metadata = _integrity_metadata(doc_id, len(content), mime_type, registered_at)

        metadata_hash = HashGenerator.metadata_hash(metadata)
        combined_hash = HashGenerator.combined_hash(content_hash, metadata_hash, doc_id)

        # Run forgery detection using only same-tenant records for comparison.
        existing_docs = self.get_documents_by_user(user_id)
        forgery_alerts, forgery_score = ForgeryDetector.analyze(
            content=content,
            text=content.decode("utf-8", errors="ignore"),
            metadata=metadata,
            filename=filename,
            existing_docs=existing_docs,
        )

        # Determine if review is required
        requires_review = forgery_score > 0.3 or len(forgery_alerts) > 0

        # If significant forgery detected, quarantine
        if forgery_score > 0.7:
            status = DocumentStatus.QUARANTINED
        elif forgery_score > 0.4:
            status = DocumentStatus.FLAGGED

        # Create registered document. RegisteredDocument enforces the privacy
        # boundary as well; these omissions are deliberate rather than lost data.
        doc = RegisteredDocument(
            document_id=doc_id,
            user_id=user_id,
            file_size=len(content),
            mime_type=mime_type,
            content_hash=content_hash,
            metadata_hash=metadata_hash,
            combined_hash=combined_hash,
            status=status,
            integrity_status=IntegrityStatus.VERIFIED,
            is_duplicate=is_duplicate,
            original_document_id=original_doc_id,
            forgery_alerts=forgery_alerts,
            forgery_score=forgery_score,
            requires_review=requires_review,
            registered_at=registered_at,
        )

        # Add initial custody record
        doc.custody_chain.append(
            CustodyRecord(
                timestamp=utc_now(),
                action=CustodyAction.RECEIVED,
                actor=user_id,
                details="Document registered",
                integrity_hash=combined_hash,
            )
        )

        # Add initial version
        doc.versions.append(
            DocumentVersion(
                version=1,
                timestamp=utc_now(),
                content_hash=content_hash,
                changes="Initial registration",
                changed_by=user_id,
            )
        )

        # Store in process memory only. Case numbers are not indexed server-side.
        self._documents[doc_id] = doc
        if not is_duplicate:
            self._hash_index[hash_key] = doc_id

        if user_id not in self._user_index:
            self._user_index[user_id] = []
        self._user_index[user_id].append(doc_id)

        # Update original if this is a duplicate
        if is_duplicate and original_doc_id:
            original = self._documents.get(original_doc_id)
            if original:
                original.duplicate_ids.append(doc_id)

        self._save_registry()

        return doc

    def verify_integrity(self, doc_id: str, content: bytes) -> IntegrityStatus:
        """Verify document hasn't been tampered with."""
        doc = self._documents.get(doc_id)
        if not doc:
            return IntegrityStatus.UNVERIFIED

        # Verify content hash
        current_hash = HashGenerator.content_hash(content)

        if current_hash != doc.content_hash:
            doc.integrity_status = IntegrityStatus.TAMPERED
            doc.custody_chain.append(
                CustodyRecord(
                    timestamp=utc_now(),
                    action=CustodyAction.INTEGRITY_CHECK,
                    actor="system",
                    details="TAMPER DETECTED: Content hash mismatch",
                    integrity_hash=current_hash,
                )
            )
            self._save_registry()
            return IntegrityStatus.TAMPERED

        # Verify combined hash using the same privacy-safe registration preimage.
        metadata = _integrity_metadata(doc.document_id, doc.file_size, doc.mime_type, doc.registered_at)

        current_metadata_hash = HashGenerator.metadata_hash(metadata)
        if current_metadata_hash != doc.metadata_hash:
            doc.integrity_status = IntegrityStatus.METADATA_CHANGED
            self._save_registry()
            return IntegrityStatus.METADATA_CHANGED

        # Verify combined HMAC-based integrity hash
        if not HashGenerator.verify_integrity(content, metadata, doc.document_id, doc.combined_hash):
            doc.integrity_status = IntegrityStatus.CORRUPTED
            doc.custody_chain.append(
                CustodyRecord(
                    timestamp=utc_now(),
                    action=CustodyAction.INTEGRITY_CHECK,
                    actor="system",
                    details="Integrity hash mismatch: Stored combined hash invalid",
                    integrity_hash=doc.combined_hash,
                )
            )
            self._save_registry()
            return IntegrityStatus.CORRUPTED

        # All checks passed
        doc.integrity_status = IntegrityStatus.VERIFIED
        doc.last_verified_at = utc_now()
        doc.custody_chain.append(
            CustodyRecord(
                timestamp=utc_now(),
                action=CustodyAction.INTEGRITY_CHECK,
                actor="system",
                details="Integrity verified: All hashes match",
                integrity_hash=doc.combined_hash,
            )
        )
        self._save_registry()

        return IntegrityStatus.VERIFIED

    def get_document(self, doc_id: str) -> RegisteredDocument | None:
        """Get a document by ID without recording access."""
        return self._documents.get(doc_id)

    def enrich_document(
        self,
        document_id: str,
        case_number: str | None = None,
        ip_address: str | None = None,
        vault_metadata: dict | None = None,
    ) -> bool:
        """Compatibility no-op for legacy enrichment callers.

        Case numbers, network metadata, and vault metadata are tenant/vault
        data and must not be copied into server-side registry records.
        """
        _ = (case_number, ip_address, vault_metadata)
        return document_id in self._documents

    def enrich_document(
        self,
        document_id: str,
        case_number: str | None = None,
        ip_address: str | None = None,
        vault_metadata: dict | None = None,
    ) -> bool:
        """Compatibility no-op for legacy enrichment callers.

        Case numbers, network metadata, and vault metadata are tenant/vault
        data and must not be copied into server-side registry records.
        """
        _ = (case_number, ip_address, vault_metadata)
        return document_id in self._documents

    def get_documents_by_case(self, case_number: str) -> list[RegisteredDocument]:
        """Server-side case indexes are disabled; always return empty."""
        _ = case_number
        return []

    def get_documents_by_user(self, user_id: str) -> list[RegisteredDocument]:
        """Get all documents for a user."""
        doc_ids = self._user_index.get(user_id, [])
        return [self._documents[did] for did in doc_ids if did in self._documents]

    def get_duplicates(self, doc_id: str) -> list[RegisteredDocument]:
        """Get all duplicates of a document."""
        doc = self._documents.get(doc_id)
        if not doc:
            return []
        return [self._documents[did] for did in doc.duplicate_ids if did in self._documents]

    def get_flagged_documents(self) -> list[RegisteredDocument]:
        """Get all documents flagged for review."""
        return [
            doc
            for doc in self._documents.values()
            if doc.requires_review or doc.status in [DocumentStatus.FLAGGED, DocumentStatus.QUARANTINED]
        ]

    def associate_case(self, doc_id: str, case_number: str, actor: str) -> bool:
        """Server-side case association is disabled because case details are vault-only."""
        _ = (doc_id, case_number, actor)
        return False

    def flag_document(
        self, doc_id: str, reason: str, actor: str, indicator: ForgeryIndicator = ForgeryIndicator.NONE
    ) -> bool:
        """Flag a document for review."""
        doc = self._documents.get(doc_id)
        if not doc:
            return False

        doc.status = DocumentStatus.FLAGGED
        doc.requires_review = True

        if indicator != ForgeryIndicator.NONE:
            doc.forgery_alerts.append(
                ForgeryAlert(
                    indicator=indicator,
                    severity="high",
                    description=reason,
                )
            )

        doc.custody_chain.append(
            CustodyRecord(
                timestamp=utc_now(),
                action=CustodyAction.FLAGGED,
                actor=actor,
                details="Document flagged for review",
            )
        )

        self._save_registry()
        return True

    def record_access(
        self, doc_id: str, actor: str, action: CustodyAction, details: str = "", ip_address: str | None = None
    ):
        """Record a privacy-minimized custody event in process memory."""
        _ = ip_address  # accepted for backward compatibility; never retained
        doc = self._documents.get(doc_id)
        if not doc:
            return

        doc.last_accessed_at = utc_now()
        doc.custody_chain.append(
            CustodyRecord(
                timestamp=utc_now(),
                action=action,
                actor=actor,
                details=details,
                integrity_hash=doc.combined_hash,
            )
        )

        self._save_registry()

    def remove_document(self, doc_id: str) -> bool:
        """Remove a document from the process-memory registry."""
        doc = self._documents.pop(doc_id, None)
        if doc is None:
            return False

        hash_key = self._hash_key(doc.user_id, doc.content_hash)
        if self._hash_index.get(hash_key) == doc_id:
            self._hash_index.pop(hash_key, None)

        user_doc_ids = self._user_index.get(doc.user_id, [])
        remaining_ids = [existing_id for existing_id in user_doc_ids if existing_id != doc_id]
        if remaining_ids:
            self._user_index[doc.user_id] = remaining_ids
        else:
            self._user_index.pop(doc.user_id, None)

        for other in self._documents.values():
            if doc_id in other.duplicate_ids:
                other.duplicate_ids = [existing_id for existing_id in other.duplicate_ids if existing_id != doc_id]
                other.duplicate_count = len(other.duplicate_ids)
            if other.original_document_id == doc_id:
                other.original_document_id = None

        return True

    def remove_documents_for_user(self, user_id: str) -> int:
        """Remove all process-memory registry records belonging to one user."""
        removed = 0
        for doc in list(self.get_documents_by_user(user_id)):
            if self.remove_document(doc.document_id):
                removed += 1
        return removed

    def get_custody_chain(self, doc_id: str) -> list[CustodyRecord]:
        """Get full custody chain for a document."""
        doc = self._documents.get(doc_id)
        if not doc:
            return []
        return doc.custody_chain

    def get_statistics(self) -> dict:
        """Get registry statistics."""
        total = len(self._documents)
        statuses = {}
        for doc in self._documents.values():
            status = doc.status.value
            statuses[status] = statuses.get(status, 0) + 1

        return {
            "total_documents": total,
            "total_cases": len(self._case_index),
            "total_users": len(self._user_index),
            "by_status": statuses,
            "flagged_count": len(self.get_flagged_documents()),
            "duplicate_count": sum(1 for d in self._documents.values() if d.is_duplicate),
        }


# =============================================================================
# SINGLETON ACCESS
# =============================================================================

_registry_instance: DocumentRegistry | None = None


def get_document_registry() -> DocumentRegistry:
    """Get the document registry singleton."""
    global _registry_instance
    if _registry_instance is None:
        _registry_instance = DocumentRegistry()
    return _registry_instance
