# =============================================================================
# SSOT: app/services/vault_upload_service.py — CANONICAL UPLOAD SERVICE
# AI RULES — READ BEFORE EDITING:
#   1. This is the ONE upload handler. Never create vault_upload_service_v2.py
#      or any parallel upload service.
#   2. Put ALL implementation edits in _vault_upload_service_impl.py if using
#      the shim pattern; otherwise edit this file directly.
#   3. NEVER implement document upload logic in any router, module, or service
#      other than this file.
#   4. All folder paths come from app/core/vault_paths.py — never hardcode.
#   5. Gate marking is done by app/modules/onboarding/gates.py — never here.
# =============================================================================
"""
Vault Upload Service - Centralized Document Upload Handler

ALL document uploads from ANY module go through this service.
Documents are stored in the user's vault first, then modules access them from vault.

Flow:
1. Any module calls vault_upload_service.upload()
2. Document is stored in user's cloud storage vault (Semptify5.0/Vault/)
3. Document metadata is indexed in database for fast queries
4. Modules access documents via vault_id reference

This ensures:
- Single source of truth for all documents
- User owns their data in their cloud storage
- Modules can reference documents without storing duplicates
- Consistent security and certification across all uploads
- Metadata persists across server restarts (DB-backed)
"""

import asyncio
import functools
import hashlib
import json
import logging
import sqlite3
from collections import OrderedDict
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.document_types import DOCUMENT_TYPES, document_type_or_unclassified
from app.core.event_bus import EventType, event_bus
from app.core.id_gen import make_id
from app.core.log_redaction import safe_exception_log_details
from app.core.overlay_types import OverlayType
from app.core.user_id import parse_user_id
from app.core.utc import utc_now
from app.core.vault_paths import CANONICAL_VAULT_FOLDERS, VAULT_CERTIFICATES, VAULT_DOCUMENTS, VAULT_ROOT
from app.models.unified_overlay_models import CreateOverlayRequest
from app.sdk.vault.db import VaultDbError, mutate_remote_ensured, read_remote
from app.services.storage import canonical_file_id_reference, get_provider
from app.services.unified_overlay_manager import get_unified_overlay_manager

logger = logging.getLogger(__name__)

# Note: document_registry and DB certification models are imported lazily at
# call time (inside _certify_and_register) to avoid import-order issues where
# this module is loaded before the DB/app startup completes.


# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class VaultDocument:
    """A document stored in user's vault.

    Every VaultDocument is automatically registered in the Document Registry
    upon upload, ensuring chain of custody and tamper-proof identification.
    A VaultDocument without registry_id is considered 'uncertified' and
    should not be processed by downstream modules.
    """

    vault_id: str  # Primary identifier (Semptify internal)
    user_id: str
    filename: str  # Original filename
    safe_filename: str  # Safe filename in vault (uuid.ext)
    sha256_hash: str
    file_size: int
    mime_type: str
    document_type: str | None  # canonical key from app.core.document_types, or None when unclassified
    description: str | None
    tags: list[str]
    storage_path: str  # Path in cloud storage
    storage_provider: str  # google_drive, dropbox, onedrive, local
    provider_file_id: str | None = None
    certificate_id: str | None = None
    # Date fields. uploaded_at is immutable; event_date and received_date are
    # tenant-editable and may be null until the tenant sets them.
    uploaded_at: str | None = None
    event_date: str | None = None
    received_date: str | None = None
    # Registration - every vault doc auto-registers for chain of custody
    registry_id: str | None = None  # SEM-YYYY-NNNNNN-XXXX format
    integrity_status: str = "unverified"  # verified, tampered, unverified
    # Processing/review state (stored in the tenant's vault.db manifest)
    processed: bool = False
    verification_state: str = "unverified"  # unverified, in_review, verified, mismatched
    has_text_layer: bool | None = None
    # Document Center review state JSON (field confirmations/corrections + manual status)
    review_state_json: str | None = None
    # Source tracking
    source_module: str = "direct"  # Which module initiated upload

    @property
    def is_certified(self) -> bool:
        """Check if document has completed registration and has chain of custody."""
        return self.registry_id is not None and self.integrity_status == "verified"

    @property
    def sem_id(self) -> str:
        """Get Semptify document ID (registry_id if available, else vault_id)."""
        return self.registry_id or self.vault_id

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "VaultDocument":
        return cls(**data)


@dataclass(frozen=True)
class VaultDocumentDeletionResult:
    """Result of an owner-checked vault document deletion attempt."""

    vault_id: str
    deleted: bool
    storage_deleted: bool = False
    index_deleted: bool = False
    filename: str | None = None
    error_code: str | None = None
    error: str | None = None


# =============================================================================
# Vault Document Index (DB-backed with local cache for fast queries)
# =============================================================================


# Module-level write locks are shared across every VaultUploadService instance.
# Many callers instantiate the service directly; an instance-local lock would not
# serialize writes to the same tenant vault. Cross-instance locking remains the
# documented vault.db hardening follow-up — this only preserves the current
# single-process safety posture.
_WRITE_LOCKS: dict[str, asyncio.Lock] = {}
_OWNER_HINT_LIMIT = 512


class VaultDocumentIndex:
    """Tenant-owned vault.db document manifest.

    This class intentionally keeps the historical ``VaultDocumentIndex`` name
    because ``VaultUploadService.index`` is an existing internal surface, but
    the backing store is no longer PostgreSQL or disk. Every method is scoped
    by owner_user_id, opens that tenant's own vault.db through the Vault SDK,
    and never writes user_id into a row. There is no server-side manifest to
    query: when the owner's vault is unavailable, reads behave as empty and
    writes fail rather than falling back to Semptify-owned storage.

    ``_owner_hints`` is a small process-memory compatibility map from vault_id
    to owner_user_id. It exists so onboarding's ownerless legacy reads can keep
    working immediately after that same process uploaded or listed the owner's
    documents. It is never persisted, never used for cross-tenant resolution,
    and is not a document cache.
    """

    IMMUTABLE_FIELDS = {
        "vault_id",
        "user_id",
        "filename",
        "safe_filename",
        "sha256_hash",
        "file_size",
        "mime_type",
        "storage_path",
        "storage_provider",
        "certificate_id",
        "uploaded_at",
    }

    _UPDATE_COLUMNS = {
        "document_type": "doc_type",
        "description": "description",
        "tags": "tags_json",
        "event_date": "event_date",
        "received_date": "received_date",
        "registry_id": "registry_id",
        "integrity_status": "integrity_status",
        "processed": "processed",
        "verification_state": "verification_state",
        "has_text_layer": "has_text_layer",
        "review_state_json": "review_state_json",
        "source_module": "source_module",
    }

    _VERIFICATION_STATES = {"unverified", "in_review", "verified", "mismatched"}

    def __init__(self, data_dir: str | None = None, local_root_getter=None):
        # data_dir is accepted only so old construction call sites do not fail;
        # the server-disk index it used to point at has been deleted by design.
        self._local_root_getter = local_root_getter
        self._owner_hints: OrderedDict[str, str] = OrderedDict()

    # ------------------------------------------------------------------
    # Owner/storage resolution
    # ------------------------------------------------------------------

    def _remember_owner(self, vault_id: str, owner_user_id: str) -> None:
        if not vault_id or not owner_user_id:
            return
        self._owner_hints[vault_id] = owner_user_id
        self._owner_hints.move_to_end(vault_id)
        while len(self._owner_hints) > _OWNER_HINT_LIMIT:
            self._owner_hints.popitem(last=False)

    def owner_hint(self, vault_id: str) -> str | None:
        owner = self._owner_hints.get(vault_id)
        if owner:
            self._owner_hints.move_to_end(vault_id)
        return owner

    def _local_root(self) -> Path:
        if self._local_root_getter is not None:
            return Path(self._local_root_getter())
        return Path(get_settings().vault_dir)

    def _local_storage(self):
        """StorageProvider-shaped local filesystem rooted at the dev/test vault."""
        from app.services.storage.local_disk import LocalDiskProvider

        storage = LocalDiskProvider()
        storage.root = self._local_root()
        storage.root.mkdir(parents=True, exist_ok=True)
        return storage

    @staticmethod
    def _provider_name(storage_provider: str | None) -> str | None:
        if storage_provider is None:
            return None
        return getattr(storage_provider, "value", str(storage_provider))

    async def _storage_for_owner(
        self,
        owner_user_id: str,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ):
        """Resolve the owner's storage without ever consulting a server manifest."""
        explicit_provider = self._provider_name(storage_provider)
        if explicit_provider == "local":
            return self._local_storage()

        provider_name = explicit_provider or parse_user_id(owner_user_id)[0]
        token = access_token

        if not token:
            try:
                from app.core.user_context import build_context_for_user_id

                user = await build_context_for_user_id(owner_user_id)
            except Exception as exc:
                logger.debug(
                    "vault manifest token resolution failed for owner %s***: %s",
                    owner_user_id[:6],
                    safe_exception_log_details(exc),
                )
                user = None
            if user is not None:
                token = user.access_token
                provider_name = provider_name or self._provider_name(user.provider)

        if token and provider_name:
            try:
                return get_provider(provider_name, access_token=token)
            except Exception as exc:
                logger.debug(
                    "vault manifest provider resolution failed for owner %s*** provider=%s: %s",
                    owner_user_id[:6],
                    provider_name,
                    safe_exception_log_details(exc),
                )

        # Dev/test explicit-local users often predate signed provider user ids.
        # They may use the server-local test vault only outside enforced mode.
        # A parseable cloud user NEVER falls back here: a missing token means
        # the tenant vault is unavailable, not that the server may substitute one.
        if get_settings().security_mode != "enforced":
            if token:
                from app.services.storage.local_disk import DEV_TOKEN, LocalDiskProvider

                if token == DEV_TOKEN:
                    return LocalDiskProvider()
            if parse_user_id(owner_user_id)[0] is None:
                return self._local_storage()
        return None

    # ------------------------------------------------------------------
    # Row conversion and validation
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_dict(row) -> dict:
        if row is None:
            return {}
        if isinstance(row, sqlite3.Row):
            return {key: row[key] for key in row.keys()}
        return dict(row)

    @staticmethod
    def _canonical_document_type(document_type: str | None) -> str | None:
        return document_type_or_unclassified(document_type)

    def _doc_from_row(self, row, owner_user_id: str) -> VaultDocument | None:
        data = self._row_to_dict(row)
        if not data:
            return None
        try:
            tags = json.loads(data.get("tags_json") or "[]")
            if not isinstance(tags, list):
                tags = []
        except (json.JSONDecodeError, TypeError):
            tags = []
        has_text_layer = data.get("has_text_layer")
        doc = VaultDocument(
            vault_id=data["id"],
            user_id=owner_user_id,
            filename=data.get("name") or "",
            safe_filename=data.get("safe_filename") or data.get("name") or data["id"],
            sha256_hash=data.get("sha256_hash") or "",
            file_size=int(data.get("file_size") or 0),
            mime_type=data.get("mime_type") or "application/octet-stream",
            document_type=data.get("doc_type"),
            description=data.get("description"),
            tags=[str(tag) for tag in tags],
            storage_path=data.get("storage_ref") or "",
            storage_provider=data.get("storage_provider") or "local",
            provider_file_id=data.get("provider_file_id"),
            certificate_id=data.get("certificate_id"),
            uploaded_at=data.get("uploaded_at"),
            event_date=data.get("event_date"),
            received_date=data.get("received_date"),
            registry_id=data.get("registry_id"),
            integrity_status=data.get("integrity_status") or "unverified",
            processed=bool(data.get("processed")),
            verification_state=data.get("verification_state") or "unverified",
            has_text_layer=None if has_text_layer is None else bool(has_text_layer),
            review_state_json=data.get("review_state_json"),
            source_module=data.get("source_module") or "direct",
        )
        self._remember_owner(doc.vault_id, owner_user_id)
        return doc

    def _prepare_update_value(self, key: str, value):
        if key == "tags":
            return json.dumps([str(tag) for tag in (value or [])])
        if key == "document_type":
            if value in (None, ""):
                return None
            if value not in DOCUMENT_TYPES:
                raise ValueError(f"Unknown document_type: {value}")
            return value
        if key == "verification_state":
            if value not in self._VERIFICATION_STATES:
                raise ValueError(f"Unknown verification_state: {value}")
            return value
        if key == "processed":
            return 1 if value else 0
        if key == "has_text_layer":
            return None if value is None else (1 if value else 0)
        if key in {"event_date", "received_date"} and value is not None and hasattr(value, "isoformat"):
            return value.isoformat()
        return value

    async def _read(self, owner_user_id: str, work, default, *, access_token=None, storage_provider=None):
        storage = await self._storage_for_owner(
            owner_user_id,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if storage is None:
            return default
        return await read_remote(storage, work, default=default)

    async def _mutate(self, owner_user_id: str, work, *, access_token=None, storage_provider=None):
        storage = await self._storage_for_owner(
            owner_user_id,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if storage is None:
            raise VaultDbError(f"tenant vault unavailable for owner {owner_user_id[:6]}***")
        lock = _WRITE_LOCKS.setdefault(owner_user_id, asyncio.Lock())
        async with lock:
            return await mutate_remote_ensured(storage, work)

    # ------------------------------------------------------------------
    # Manifest operations
    # ------------------------------------------------------------------

    async def add(self, doc: VaultDocument, *, access_token: str | None = None) -> None:
        """Insert one manifest row into the owner's vault.db."""
        doc.document_type = self._canonical_document_type(doc.document_type)
        now = utc_now().isoformat()
        uploaded_at = doc.uploaded_at or now
        tags_json = json.dumps([str(tag) for tag in (doc.tags or [])])

        def work(conn):
            conn.execute(
                """
                INSERT INTO documents (
                  id, name, doc_type, verification_state, event_date, received_date,
                  uploaded_at, storage_ref, has_text_layer, safe_filename, file_size,
                  mime_type, sha256_hash, provider_file_id, storage_provider,
                  certificate_id, registry_id, integrity_status, processed,
                  source_module, description, tags_json, review_state_json,
                  created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    doc.vault_id,
                    doc.filename,
                    doc.document_type,
                    doc.verification_state or "unverified",
                    doc.event_date,
                    doc.received_date,
                    uploaded_at,
                    doc.storage_path,
                    None if doc.has_text_layer is None else (1 if doc.has_text_layer else 0),
                    doc.safe_filename,
                    doc.file_size,
                    doc.mime_type,
                    doc.sha256_hash,
                    doc.provider_file_id,
                    doc.storage_provider,
                    doc.certificate_id,
                    doc.registry_id,
                    doc.integrity_status or "unverified",
                    1 if doc.processed else 0,
                    doc.source_module or "direct",
                    doc.description,
                    tags_json,
                    doc.review_state_json,
                    now,
                    now,
                ),
            )

        await self._mutate(
            doc.user_id,
            work,
            access_token=access_token,
            storage_provider=doc.storage_provider,
        )
        self._remember_owner(doc.vault_id, doc.user_id)

    async def get(
        self,
        owner_user_id: str,
        vault_id: str,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> VaultDocument | None:
        """Get one document from the owner's vault.db manifest."""

        def work(conn):
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT * FROM documents WHERE id = ?", (vault_id,)).fetchone()

        row = await self._read(
            owner_user_id,
            work,
            None,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        return self._doc_from_row(row, owner_user_id) if row else None

    async def get_by_hash(
        self,
        owner_user_id: str,
        sha256_hash: str,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> VaultDocument | None:
        """Find a duplicate inside one tenant's vault only — never cross-tenant."""

        def work(conn):
            conn.row_factory = sqlite3.Row
            return conn.execute(
                "SELECT * FROM documents WHERE sha256_hash = ? ORDER BY uploaded_at DESC LIMIT 1",
                (sha256_hash,),
            ).fetchone()

        row = await self._read(
            owner_user_id,
            work,
            None,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        return self._doc_from_row(row, owner_user_id) if row else None

    async def get_user_documents(
        self,
        user_id: str,
        document_type: str | None = None,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> list[VaultDocument]:
        """List documents from the owner's vault.db, newest first."""

        def work(conn):
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT * FROM documents ORDER BY uploaded_at DESC").fetchall()

        rows = await self._read(
            user_id,
            work,
            [],
            access_token=access_token,
            storage_provider=storage_provider,
        )
        docs = [doc for doc in (self._doc_from_row(row, user_id) for row in rows or []) if doc is not None]
        if document_type:
            docs = [doc for doc in docs if doc.document_type == document_type]
        return docs

    async def get_processed_count(
        self,
        owner_user_id: str,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> int:
        """Read the monotonic processed-document counter from vault_meta."""

        def work(conn):
            row = conn.execute(
                "SELECT value FROM vault_meta WHERE key = 'processed_document_count'"
            ).fetchone()
            try:
                return int(row[0]) if row and row[0] else 0
            except (TypeError, ValueError):
                return 0

        return int(
            await self._read(
                owner_user_id,
                work,
                0,
                access_token=access_token,
                storage_provider=storage_provider,
            )
            or 0
        )

    async def update(
        self,
        owner_user_id: str,
        vault_id: str,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
        **kwargs,
    ) -> VaultDocument | None:
        """Update mutable manifest fields inside one vault.db transaction."""
        attempted_immutable = set(kwargs.keys()) & self.IMMUTABLE_FIELDS
        if attempted_immutable:
            fields = ", ".join(sorted(attempted_immutable))
            raise ValueError(f"Immutable vault fields cannot be modified: {fields}")
        unknown = set(kwargs.keys()) - set(self._UPDATE_COLUMNS)
        if unknown:
            fields = ", ".join(sorted(unknown))
            raise ValueError(f"Unknown vault manifest fields: {fields}")

        now = utc_now().isoformat()

        def work(conn):
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (vault_id,)).fetchone()
            if row is None:
                return None
            old_state = row["verification_state"] or "unverified"

            assignments: list[str] = []
            values: list = []
            for key, value in kwargs.items():
                column = self._UPDATE_COLUMNS[key]
                assignments.append(f"{column} = ?")
                values.append(self._prepare_update_value(key, value))
            if assignments:
                assignments.append("updated_at = ?")
                values.append(now)
                values.append(vault_id)
                conn.execute(
                    f"UPDATE documents SET {', '.join(assignments)} WHERE id = ?",  # nosec B608 — assignments contain only whitelisted _UPDATE_COLUMNS keys as `key = ?`; values are parameterized
                    tuple(values),
                )

            new_state = kwargs.get("verification_state")
            if old_state == "unverified" and new_state and new_state != "unverified":
                conn.execute(
                    "UPDATE vault_meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
                    " WHERE key = 'processed_document_count'"
                )

            updated = conn.execute("SELECT * FROM documents WHERE id = ?", (vault_id,)).fetchone()
            return updated

        row = await self._mutate(
            owner_user_id,
            work,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        return self._doc_from_row(row, owner_user_id) if row else None

    async def delete(
        self,
        owner_user_id: str,
        vault_id: str,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> bool:
        """Delete the manifest row after the caller verifies file deletion."""

        def work(conn):
            cur = conn.execute("DELETE FROM documents WHERE id = ?", (vault_id,))
            return cur.rowcount > 0

        deleted = await self._mutate(
            owner_user_id,
            work,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if deleted:
            self._owner_hints.pop(vault_id, None)
        return bool(deleted)

# =============================================================================
# Vault Upload Service
# =============================================================================


class VaultUploadService:
    """
    Centralized service for all document uploads.
    Routes uploads to user's vault, then modules access from there.
    """

    VAULT_ROOT_FOLDER = VAULT_ROOT
    VAULT_FOLDER = VAULT_DOCUMENTS
    CERTS_FOLDER = VAULT_CERTIFICATES

    def __init__(self):
        # Local-dev / test storage root. Cloud uploads ignore this.
        self._local_dir = Path(get_settings().vault_dir)
        self.index = VaultDocumentIndex(local_root_getter=lambda: self._local_dir)

    def _compute_sha256(self, content: bytes) -> str:
        """Compute SHA-256 hash of file content."""
        return hashlib.sha256(content).hexdigest()

    def _get_safe_filename(self, vault_id: str, original_filename: str) -> str:
        """Generate safe filename for storage."""
        ext = original_filename.rsplit(".", 1)[-1].lower() if "." in original_filename else "bin"
        return f"{vault_id}.{ext}"

    def _local_file_path(self, destination_path: str, filename: str) -> Path:
        """Resolve a local storage file path for testing or local provider support."""
        if not hasattr(self, "_local_dir") or self._local_dir is None:
            raise RuntimeError("local storage directory not configured")
        local_dir = Path(self._local_dir)
        relative_path = destination_path.strip("/").replace("\\", "/")
        file_path = local_dir / relative_path / filename
        file_path.parent.mkdir(parents=True, exist_ok=True)
        return file_path

    async def _local_upload_file(
        self,
        file_content: bytes,
        destination_path: str,
        filename: str,
    ) -> None:
        path = self._local_file_path(destination_path, filename)
        path.write_bytes(file_content)

    def _local_read_file(self, storage_path: str) -> bytes | None:
        if not hasattr(self, "_local_dir") or self._local_dir is None:
            return None
        file_path = Path(self._local_dir) / storage_path.strip("/")
        if not file_path.exists():
            return None
        return file_path.read_bytes()

    def _local_delete_file(self, storage_path: str) -> bool:
        if not hasattr(self, "_local_dir") or self._local_dir is None:
            return False
        root = Path(self._local_dir).resolve()
        file_path = (root / storage_path.strip("/")).resolve()
        if file_path != root and root not in file_path.parents:
            raise RuntimeError("local storage path escapes vault root")
        if not file_path.is_file():
            return False
        file_path.unlink()
        return True

    def _ensure_local_storage_allowed(self, storage_provider: str) -> None:
        """Reject local document writes when production storage enforcement is active."""
        if storage_provider == "local" and get_settings().security_mode == "enforced":
            raise RuntimeError(
                "local storage is disabled when SECURITY_MODE=enforced; caller must supply a cloud storage_provider"
            )

    def _validate_upload_input(self, filename: str, content: bytes, mime_type: str) -> None:
        """Validate upload size and extension before storing immutable artifacts."""
        if not filename or not filename.strip():
            raise ValueError("filename is required")
        if not content:
            raise ValueError("file content cannot be empty")

        settings = get_settings()
        max_size_bytes = int(settings.max_upload_size_mb) * 1024 * 1024
        if len(content) > max_size_bytes:
            raise ValueError(f"file too large: max {settings.max_upload_size_mb}MB")

        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        allowed_extensions = {
            item.strip().lower() for item in str(settings.allowed_extensions).split(",") if item.strip()
        }
        if ext and ext not in allowed_extensions:
            raise ValueError(f"file extension not allowed: {ext}")
        if not mime_type:
            raise ValueError("mime_type is required")

    async def _create_unified_overlay(
        self,
        doc: VaultDocument,
        overlay_type: OverlayType,
        payload: dict,
        metadata: dict | None = None,
        access_token: str | None = None,
        storage_provider: str = "google_drive",
    ) -> None:
        """
        Create cloud-only overlay record using unified overlay manager.

        All overlays are stored in user's cloud storage, not locally.
        """
        try:
            if not access_token:
                logger.debug("Storage unavailable, skipping overlay creation for %s", doc.vault_id)
                return

            storage = get_provider(storage_provider, access_token=access_token)
            manager = await get_unified_overlay_manager(storage, doc.user_id)

            request = CreateOverlayRequest(
                overlay_type=overlay_type,
                document_id=doc.safe_filename,
                vault_path=doc.storage_path,
                payload=payload,
                metadata=metadata or {},
                ephemeral=False,
            )

            result = await manager.create_overlay(request)
            if result.success:
                logger.debug("Created %s overlay for %s: %s", overlay_type.value, doc.vault_id, result.overlay_id)
            else:
                logger.warning("Failed to create overlay for %s", doc.vault_id)

        except Exception as ex:
            logger.debug("Overlay creation skipped for %s: %s", doc.vault_id, safe_exception_log_details(ex))

    async def _ensure_folders(self, storage) -> None:
        """Ensure vault folders exist in storage."""
        from app.core.path_utils import normalize_cloud_path

        try:
            for folder_path in CANONICAL_VAULT_FOLDERS:
                await storage.create_folder(normalize_cloud_path(folder_path))
        except Exception as e:
            logger.warning("Could not create folders: %s", safe_exception_log_details(e))

    async def upload(
        self,
        user_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
        document_type: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        source_module: str = "direct",
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> VaultDocument:
        """
        Upload a document to user's vault.

        This is THE method all modules should call to store documents.

        Args:
            user_id: User ID
            filename: Original filename
            content: File content bytes
            mime_type: MIME type
            document_type: Canonical tenant-vault type key; unknown/legacy values become unclassified
            description: Optional description
            tags: Optional tags list
            source_module: Which module initiated upload (intake, briefcase, etc.)
            access_token: Cloud storage access token (if using cloud storage)
            storage_provider: Storage provider (google_drive, dropbox, onedrive, local).
                Defaults to local storage only in development mode.

        Returns:
            VaultDocument with vault_id and storage details
        """
        if storage_provider is None or storage_provider == "local":
            if get_settings().security_mode == "enforced":
                raise RuntimeError(
                    "local storage is disabled when SECURITY_MODE=enforced; caller must supply a cloud storage_provider"
                )
            if storage_provider is None:
                logger.warning(
                    "No storage_provider supplied; falling back to local storage in dev mode (source_module=%s)",
                    source_module,
                )
                storage_provider = "local"

        self._validate_upload_input(filename=filename, content=content, mime_type=mime_type)

        # Compute hash for deduplication
        sha256_hash = self._compute_sha256(content)

        # Check for duplicate inside this tenant's vault only. There is no
        # cross-tenant hash index or global dedupe oracle.
        existing = await self.index.get_by_hash(
            user_id,
            sha256_hash,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if existing:
            if await self._verify_existing_document(existing, access_token):
                logger.info("Document already in vault: %s", existing.vault_id)
                return existing
            logger.warning(
                "Stale vault manifest entry detected for %s: storage file missing, uploading new copy",
                existing.vault_id,
            )

        # Generate IDs
        vault_id = make_id("doc")
        safe_filename = self._get_safe_filename(vault_id, filename)
        file_size = len(content)
        now = utc_now().isoformat()

        # Notify connected clients that the upload was received.
        await event_bus.publish(
            EventType.DOCUMENT_UPLOAD_RECEIVED,
            {
                "vault_id": vault_id,
                "user_id": user_id,
                "mime_type": mime_type,
            },
            source="vault_upload_service",
            user_id=user_id,
        )

        # Store document (returns storage path and provider file id)
        storage_path, provider_file_id = await self._store_document(
            user_id=user_id,
            safe_filename=safe_filename,
            content=content,
            mime_type=mime_type,
            access_token=access_token,
            storage_provider=storage_provider,
        )

        # Create certificate
        certificate_id = await self._create_certificate(
            vault_id=vault_id,
            user_id=user_id,
            original_filename=filename,
            sha256_hash=sha256_hash,
            file_size=file_size,
            mime_type=mime_type,
            document_type=document_type,
            storage_path=storage_path,
            storage_provider=storage_provider,
            access_token=access_token,
            provider_file_id=provider_file_id,
        )

        # Create vault document record
        doc = VaultDocument(
            vault_id=vault_id,
            user_id=user_id,
            filename=filename,
            safe_filename=safe_filename,
            sha256_hash=sha256_hash,
            file_size=file_size,
            mime_type=mime_type,
            document_type=document_type,
            description=description,
            tags=tags or [],
            storage_path=storage_path,
            provider_file_id=provider_file_id,
            storage_provider=storage_provider,
            certificate_id=certificate_id,
            uploaded_at=now,
            source_module=source_module,
        )

        # =========================================================================
        # CERTIFICATION: Every vault document must be registered for chain of custody.
        # The in-memory registry generates the SEM-YYYY-NNNNNN-XXXX ID and computes
        # tamper-proof hashes. The cert info is then written as a VAULT_UPLOAD_MANIFEST
        # overlay in the user's cloud storage — no DB certification tables.
        # =========================================================================
        from app.services.document_registry import get_document_registry

        try:
            registry = get_document_registry()
            loop = asyncio.get_event_loop()
            reg_doc = await loop.run_in_executor(
                None,
                functools.partial(
                    registry.register_document,
                    user_id=user_id,
                    content=content,
                    filename=filename,
                    mime_type=mime_type,
                    ip_address=None,
                ),
            )
            doc.registry_id = reg_doc.document_id
            doc.integrity_status = reg_doc.integrity_status.value

            # Write cert info as VAULT_UPLOAD_MANIFEST overlay in user's cloud.
            # Best-effort — if overlay creation fails, the doc is still indexed
            # with registry_id and integrity_status. The overlay is the SSOT for
            # cert details (hashes, forgery score, duplicate tracking).
            try:
                await event_bus.publish(
                    EventType.OVERLAY_BUILD_STARTED,
                    {
                        "vault_id": vault_id,
                        "user_id": user_id,
                        "overlay_type": OverlayType.VAULT_UPLOAD_MANIFEST.value,
                    },
                    source="vault_upload_service",
                    user_id=user_id,
                )
                await self._create_unified_overlay(
                    doc,
                    overlay_type=OverlayType.VAULT_UPLOAD_MANIFEST,
                    payload={
                        "document_id": reg_doc.document_id,
                        "original_filename": filename,
                        "file_size": len(content),
                        "mime_type": mime_type,
                        "content_hash": reg_doc.content_hash,
                        "metadata_hash": reg_doc.metadata_hash,
                        "combined_hash": reg_doc.combined_hash,
                        "status": reg_doc.status.value,
                        "integrity_status": reg_doc.integrity_status.value,
                        "is_duplicate": reg_doc.is_duplicate,
                        "original_document_id": reg_doc.original_document_id,
                        "forgery_score": reg_doc.forgery_score,
                        "requires_review": reg_doc.requires_review,
                        "source_module": source_module,
                    },
                    metadata={"stage": "certification"},
                    access_token=access_token,
                    storage_provider=storage_provider,
                )
                await event_bus.publish(
                    EventType.OVERLAY_BUILD_COMPLETED,
                    {
                        "vault_id": vault_id,
                        "user_id": user_id,
                        "overlay_type": OverlayType.VAULT_UPLOAD_MANIFEST.value,
                    },
                    source="vault_upload_service",
                    user_id=user_id,
                )
            except Exception as overlay_err:
                logger.warning(
                    "VAULT_UPLOAD_MANIFEST overlay creation failed for %s: %s — "
                    "doc is indexed with registry_id but cert overlay is missing",
                    vault_id,
                    safe_exception_log_details(overlay_err),
                )

            logger.info(f"✅ Document certified: {reg_doc.document_id} for vault {vault_id}")

        except Exception as e:
            logger.error("Certification failed for %s: %s", vault_id, safe_exception_log_details(e))
            raise RuntimeError(f"Document certification failed for {vault_id}. Please retry or contact support.") from e

        # Add to the tenant-owned vault.db manifest (now with registry info).
        await self.index.add(doc, access_token=access_token)

        # Overlays are created on-demand by the requesting process — NOT here.
        # Upload stores the document, certifies it, and indexes it. That is all.
        # Any module that needs an overlay calls UnifiedOverlayManager directly.

        logger.info("📁 Document uploaded to vault: %s (%s) via %s", vault_id, safe_filename, source_module)

        # Emit event for other modules
        await self._emit_upload_event(doc)

        return doc

    async def _verify_existing_document(
        self,
        existing: VaultDocument,
        access_token: str | None,
    ) -> bool:
        """Verify that an existing indexed document still exists in storage."""
        if existing.storage_provider == "local":
            try:
                return self._local_read_file(existing.storage_path) is not None
            except Exception as exc:
                logger.warning(
                    "Existing local document verification failed for %s: %s",
                    existing.vault_id,
                    safe_exception_log_details(exc),
                )
                return False

        if not access_token:
            logger.warning(
                "Cannot verify existing cloud document %s: missing storage access",
                existing.vault_id,
            )
            return False

        try:
            storage = get_provider(existing.storage_provider, access_token=access_token)
            return await storage.file_exists(existing.storage_path)
        except Exception as exc:
            logger.warning(
                "Existing cloud document verification failed for %s: %s",
                existing.vault_id,
                safe_exception_log_details(exc),
            )
            return False

    async def _store_document(
        self,
        user_id: str,
        safe_filename: str,
        content: bytes,
        mime_type: str,
        access_token: str | None,
        storage_provider: str,
    ) -> str:
        """Store document in user's connected cloud storage or local test storage."""

        if storage_provider == "local":
            self._ensure_local_storage_allowed(storage_provider)
            await self._local_upload_file(
                file_content=content,
                destination_path=self.VAULT_FOLDER,
                filename=safe_filename,
            )
            return (f"{self.VAULT_FOLDER}/{safe_filename}", None)

        if not access_token:
            raise RuntimeError("missing storage access token")

        storage = get_provider(storage_provider, access_token=access_token)
        await self._ensure_folders(storage)
        storage_file = await storage.upload_file(
            file_content=content,
            destination_path=self.VAULT_FOLDER,
            filename=safe_filename,
            mime_type=mime_type,
        )
        # storage_file.path is the cloud path; storage_file.id is provider-specific file id
        return (f"{self.VAULT_FOLDER}/{safe_filename}", getattr(storage_file, "id", None))

    async def _create_certificate(
        self,
        vault_id: str,
        user_id: str,
        original_filename: str,
        sha256_hash: str,
        file_size: int,
        mime_type: str,
        document_type: str | None,
        storage_path: str,
        storage_provider: str,
        access_token: str | None,
        provider_file_id: str | None = None,
    ) -> str | None:
        """Create certification record for document.

        Includes an independent RFC 3161 timestamp from a third-party TSA so the
        certificate is court-admissible and independently verifiable. If the TSA is
        unavailable, a clearly-marked HMAC fallback timestamp is stored instead.
        """
        certificate_id = make_id("cert")

        timestamp_iso = utc_now().isoformat()

        from app.services.storage.tsa import stamp_document_hash

        tsa_result = await stamp_document_hash(sha256_hash, timestamp_iso)

        certificate = {
            "certificate_id": certificate_id,
            "vault_id": vault_id,
            "sha256": sha256_hash,
            "original_filename": original_filename,
            "file_size": file_size,
            "mime_type": mime_type,
            "document_type": document_type,
            "certified_at": timestamp_iso,
            "storage_path": storage_path,
            "storage_provider": storage_provider,
            "provider_file_id": provider_file_id,
            "user_id": user_id,
            "version": "5.0",
            "platform": "Semptify Vault Service",
            "timestamp": {
                "tsa_backed": tsa_result.tsa_backed,
                "tsa_url": tsa_result.tsa_url,
                "tsa_token_b64": tsa_result.token_b64,
                "tsa_error": tsa_result.error,
                "timestamp_iso": tsa_result.timestamp_iso,
                "document_hash": tsa_result.document_hash,
            },
        }

        cert_content = json.dumps(certificate, indent=2).encode("utf-8")

        if storage_provider == "local":
            self._ensure_local_storage_allowed(storage_provider)
            await self._local_upload_file(
                file_content=cert_content,
                destination_path=self.CERTS_FOLDER,
                filename=f"{certificate_id}.json",
            )
            return certificate_id

        if not access_token:
            raise RuntimeError("missing storage access token")

        storage = get_provider(storage_provider, access_token=access_token)
        await storage.upload_file(
            file_content=cert_content,
            destination_path=self.CERTS_FOLDER,
            filename=f"{certificate_id}.json",
            mime_type="application/json",
        )
        return certificate_id

    async def _emit_upload_event(self, doc: VaultDocument) -> None:
        """Emit event for document upload so other modules can react."""
        try:
            from app.core.event_bus import EventType, event_bus

            await event_bus.publish(
                EventType.DOCUMENT_ADDED,
                {
                    "vault_id": doc.vault_id,
                    "user_id": doc.user_id,
                    "document_type": doc.document_type,
                    "source_module": doc.source_module,
                },
                user_id=doc.user_id,
            )
        except Exception as e:
            logger.debug("Event emission failed: %s", safe_exception_log_details(e))

    # =========================================================================
    # Document Access Methods (for modules to use)
    # =========================================================================

    def _resolve_owner_and_vault(
        self,
        owner_user_id: str | None,
        vault_id: str | None,
        *,
        user_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Resolve owner-scoped calls while tolerating the pre-teardown shape.

        Canonical form is ``(owner_user_id, vault_id)``. The old ownerless form
        ``(vault_id)`` still resolves only through this process's ephemeral
        owner hint — never through a server-side index. That narrow shim keeps
        the NO-TOUCH onboarding module working after its own upload/list call.
        """
        if vault_id is None:
            vid = owner_user_id
            owner = user_id or (self.index.owner_hint(vid) if vid else None)
        else:
            vid = vault_id
            owner = user_id or owner_user_id
        return owner, vid

    async def _token_for_owner(self, owner_user_id: str, access_token: str | None) -> str | None:
        if access_token:
            return access_token
        try:
            from app.core.user_context import build_context_for_user_id

            user = await build_context_for_user_id(owner_user_id)
            return user.access_token if user else None
        except Exception:
            return None

    async def get_document(
        self,
        owner_user_id: str | None = None,
        vault_id: str | None = None,
        *,
        user_id: str | None = None,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> VaultDocument | None:
        """Get document metadata by owner user ID and vault ID.

        Canonical call: ``get_document(owner_user_id, vault_id)``. A foreign
        vault_id simply does not exist in the caller's tenant vault.
        """
        owner, vid = self._resolve_owner_and_vault(owner_user_id, vault_id, user_id=user_id)
        if not owner or not vid:
            return None
        return await self.index.get(
            owner,
            vid,
            access_token=access_token,
            storage_provider=storage_provider,
        )

    async def get_user_documents(
        self,
        user_id: str,
        document_type: str | None = None,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> list[VaultDocument]:
        """Get all documents for a user from that user's own vault.db."""
        return await self.index.get_user_documents(
            user_id,
            document_type,
            access_token=access_token,
            storage_provider=storage_provider,
        )

    async def get_processed_count(
        self,
        user_id: str,
        *,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> int:
        """Read the tenant vault's processed-document counter."""
        return await self.index.get_processed_count(
            user_id,
            access_token=access_token,
            storage_provider=storage_provider,
        )

    async def _get_owned_document(
        self,
        vault_id: str,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> VaultDocument | None:
        from sqlalchemy import select

        async def _lookup(session: AsyncSession) -> VaultDocument | None:
            result = await session.execute(
                select(VaultIndexDB).where(
                    VaultIndexDB.vault_id == vault_id,
                    VaultIndexDB.user_id == user_id,
                )
            )
            db_doc = result.scalar_one_or_none()
            return self.index._doc_from_db_model(db_doc) if db_doc else None

        if db is not None:
            return await _lookup(db)
        async with get_db_session() as session:
            return await _lookup(session)

    async def delete_document(
        self,
        vault_id: str,
        user_id: str,
        access_token: str | None = None,
        db: AsyncSession | None = None,
    ) -> VaultDocumentDeletionResult:
        """Delete one owned document only after storage deletion is confirmed."""
        doc = await self._get_owned_document(vault_id, user_id, db=db)
        if not doc:
            return VaultDocumentDeletionResult(
                vault_id=vault_id,
                deleted=False,
                error_code="not_found_or_forbidden",
                error="document is missing or does not belong to the requesting user",
            )

        if not doc.storage_path:
            return VaultDocumentDeletionResult(
                vault_id=vault_id,
                deleted=False,
                filename=doc.filename,
                error_code="missing_storage_path",
                error="document has no storage path",
            )

        provider_name = (doc.storage_provider or "").lower()
        try:
            if provider_name == "local":
                storage_confirmed = await asyncio.to_thread(self._local_delete_file, doc.storage_path)
            else:
                if not access_token:
                    return VaultDocumentDeletionResult(
                        vault_id=vault_id,
                        deleted=False,
                        filename=doc.filename,
                        error_code="missing_access_token",
                        error="no valid storage access token is available",
                    )
                storage = get_provider(provider_name, access_token=access_token)
                storage_confirmed = await storage.delete_file(doc.storage_path)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning("Storage deletion failed for vault document %s: %s", vault_id, detail)
            return VaultDocumentDeletionResult(
                vault_id=vault_id,
                deleted=False,
                filename=doc.filename,
                error_code="storage_delete_error",
                error=detail,
            )

        if not storage_confirmed:
            return VaultDocumentDeletionResult(
                vault_id=vault_id,
                deleted=False,
                filename=doc.filename,
                error_code="storage_delete_unconfirmed",
                error="storage provider did not confirm deletion",
            )

        try:
            index_deleted = await self.index.delete(vault_id, user_id=user_id, db=db)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"[:300]
            logger.error("Vault index deletion failed for %s after storage deletion: %s", vault_id, detail)
            return VaultDocumentDeletionResult(
                vault_id=vault_id,
                deleted=False,
                storage_deleted=True,
                filename=doc.filename,
                error_code="index_delete_error",
                error=detail,
            )

        if not index_deleted:
            return VaultDocumentDeletionResult(
                vault_id=vault_id,
                deleted=False,
                storage_deleted=True,
                index_deleted=False,
                filename=doc.filename,
                error_code="index_delete_unconfirmed",
                error="storage deletion was confirmed but the vault index row was not removed",
            )

        return VaultDocumentDeletionResult(
            vault_id=vault_id,
            deleted=True,
            storage_deleted=True,
            index_deleted=True,
            filename=doc.filename,
        )

    async def get_document_content(
        self,
        owner_user_id: str | None = None,
        vault_id: str | None = None,
        access_token: str | None = None,
        *,
        user_id: str | None = None,
        storage_provider: str | None = None,
    ) -> bytes | None:
        """Get document bytes from the owner's storage.

        Canonical call: ``get_document_content(owner_user_id, vault_id, access_token)``.
        The old positional ``(vault_id, access_token)`` shape is detected by the
        ``doc_`` prefix and remains ownerless only through the ephemeral hint shim.
        """
        legacy_token = None
        if (
            owner_user_id
            and vault_id
            and str(owner_user_id).startswith("doc_")
            and not str(vault_id).startswith("doc_")
        ):
            legacy_token = str(vault_id)
            vault_id = None
        if legacy_token and not access_token:
            access_token = legacy_token

        owner, vid = self._resolve_owner_and_vault(owner_user_id, vault_id, user_id=user_id)
        if not owner or not vid:
            return None
        doc = await self.index.get(
            owner,
            vid,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if not doc:
            return None

        if doc.storage_provider == "local":
            return self._local_read_file(doc.storage_path)

        access_token = await self._token_for_owner(owner, access_token)
        if not access_token:
            logger.debug("Storage provider unavailable or missing access token for vault_id=%s", vid)
            return None

        storage = get_provider(doc.storage_provider, access_token=access_token)

        # Prefer provider file id if available — avoids fragile name-based lookups.
        attempts = []
        if getattr(doc, "provider_file_id", None) and getattr(storage, "supports_file_id_download", False):
            id_reference = canonical_file_id_reference(doc.provider_file_id)
            if id_reference:
                attempts.append((id_reference, "by_id"))
        attempts.append((doc.storage_path, "by_path"))

        for path, why in attempts:
            try:
                result = await storage.download_file(path)
                if result:
                    logger.debug("Downloaded document %s via %s", vid, why)
                    return result
            except Exception as e:
                logger.warning(
                    "Download attempt failed for vault_id=%s method=%s: %s",
                    vid,
                    why,
                    safe_exception_log_details(e),
                )

        logger.error("All download attempts failed for vault_id=%s", vid)
        return None

    async def update_document(
        self,
        owner_user_id: str | None = None,
        vault_id: str | None = None,
        *,
        user_id: str | None = None,
        access_token: str | None = None,
        storage_provider: str | None = None,
        **updates,
    ) -> VaultDocument | None:
        """Update mutable manifest fields in the owner's vault.db."""
        owner, vid = self._resolve_owner_and_vault(owner_user_id, vault_id, user_id=user_id)
        if not owner or not vid:
            return None

        # verification_state is the canonical state column. review_state_json
        # still carries DC field details; when a caller writes manual_status
        # there, mirror it into the column in the same transaction unless the
        # caller explicitly supplied a state.
        if "review_state_json" in updates and "verification_state" not in updates:
            try:
                state = json.loads(updates.get("review_state_json") or "{}").get("manual_status")
                state = {"new": "unverified", "review": "in_review"}.get(state, state)
                if state in self.index._VERIFICATION_STATES:
                    updates["verification_state"] = state
            except (json.JSONDecodeError, TypeError, AttributeError):
                pass

        return await self.index.update(
            owner,
            vid,
            access_token=access_token,
            storage_provider=storage_provider,
            **updates,
        )

    def _local_delete_file(self, storage_path: str) -> bool:
        path = Path(self._local_dir) / storage_path.strip("/")
        if not path.exists() or not path.is_file():
            return False
        path.unlink()
        return not path.exists()

    async def delete_document(
        self,
        owner_user_id: str | None = None,
        vault_id: str | None = None,
        *,
        user_id: str | None = None,
        access_token: str | None = None,
        storage_provider: str | None = None,
    ) -> bool:
        """Delete the stored file, verify the delete, then remove its manifest row.

        The manifest row is removed only after storage deletion is verified. If
        the cloud delete fails, the row stays so the tenant can still see and
        retry the document instead of silently losing track of it.
        """
        owner, vid = self._resolve_owner_and_vault(owner_user_id, vault_id, user_id=user_id)
        if not owner or not vid:
            return False
        doc = await self.index.get(
            owner,
            vid,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if not doc:
            return False

        if doc.storage_provider == "local":
            if not self._local_delete_file(doc.storage_path):
                return False
        else:
            access_token = await self._token_for_owner(owner, access_token)
            if not access_token:
                return False
            storage = get_provider(doc.storage_provider, access_token=access_token)
            try:
                deleted = await storage.delete_file(doc.storage_path)
            except Exception as exc:
                logger.warning("cloud delete failed for vault_id=%s: %s", vid, safe_exception_log_details(exc))
                return False
            if not deleted:
                return False
            try:
                if await storage.file_exists(doc.storage_path):
                    logger.warning("cloud delete verification failed for vault_id=%s", vid)
                    return False
            except Exception as exc:
                logger.warning(
                    "cloud delete verification errored for vault_id=%s: %s",
                    vid,
                    safe_exception_log_details(exc),
                )
                return False

        return await self.index.delete(
            owner,
            vid,
            access_token=access_token,
            storage_provider=storage_provider or doc.storage_provider,
        )

    async def mark_processed(
        self,
        owner_user_id: str | None = None,
        vault_id: str | None = None,
        extracted_data: dict | None = None,
        parties: list | None = None,
        timeline_events: list | None = None,
        access_token: str | None = None,
        storage_provider: str = "google_drive",
        *,
        user_id: str | None = None,
    ) -> VaultDocument | None:
        """Mark document processed; extraction results stay in tenant overlays."""
        owner, vid = self._resolve_owner_and_vault(owner_user_id, vault_id, user_id=user_id)
        if not owner or not vid:
            return None
        doc = await self.index.update(
            owner,
            vid,
            processed=True,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if doc:
            if extracted_data is not None:
                await self._create_unified_overlay(
                    doc,
                    overlay_type=OverlayType.DOCUMENT_EXTRACTION,
                    payload=extracted_data,
                    metadata={"stage": "extraction"},
                    access_token=access_token,
                    storage_provider=storage_provider,
                )
            if parties:
                await self._create_unified_overlay(
                    doc,
                    overlay_type=OverlayType.PARTY_EXTRACTION,
                    payload={"parties": parties},
                    metadata={"stage": "party_extraction"},
                    access_token=access_token,
                    storage_provider=storage_provider,
                )
            if timeline_events:
                await self._create_unified_overlay(
                    doc,
                    overlay_type=OverlayType.TIMELINE_EXTRACTION,
                    payload={"events": timeline_events},
                    metadata={"stage": "timeline_extraction"},
                    access_token=access_token,
                    storage_provider=storage_provider,
                )
        return doc

    async def update_document_type(
        self,
        owner_user_id: str | None = None,
        vault_id: str | None = None,
        document_type: str | None = None,
        access_token: str | None = None,
        storage_provider: str = "google_drive",
        *,
        user_id: str | None = None,
    ) -> VaultDocument | None:
        """Update document type after classification in the owner's manifest."""
        owner, vid = self._resolve_owner_and_vault(owner_user_id, vault_id, user_id=user_id)
        if not owner or not vid or document_type is None:
            return None
        doc = await self.index.update(
            owner,
            vid,
            document_type=document_type,
            access_token=access_token,
            storage_provider=storage_provider,
        )
        if doc:
            await self._create_unified_overlay(
                doc,
                overlay_type=OverlayType.DOCUMENT_CLASSIFICATION,
                payload={"document_type": document_type},
                metadata={"stage": "classification"},
                access_token=access_token,
                storage_provider=storage_provider,
            )
        return doc


# =============================================================================
# Module-level singleton
# =============================================================================

_vault_service: VaultUploadService | None = None


# Global service instance
_vault_service: VaultUploadService | None = None


def get_vault_service() -> VaultUploadService:
    """Get or create the vault upload service singleton."""
    if _vault_service is None:
        # Use global assignment instead of global statement
        globals()["_vault_service"] = VaultUploadService()
    return _vault_service


try:
    from app.core.module_contracts import FunctionGroupContract, register_function_group

    register_function_group(
        FunctionGroupContract(
            module="vault_service",
            group_name="vault_service_delete_document",
            title="Vault Service Document Deletion (SSOT)",
            description=(
                "CANONICAL service deletion for one vault document. Signature: "
                "await VaultUploadService.delete_document(vault_id, user_id, access_token=None, db=None) "
                "-> VaultDocumentDeletionResult. The vault_id must belong to user_id. HTTP callers must "
                "gate this destructive operation behind RED access. Cloud/local storage deletion must be "
                "confirmed before vault index rows are removed; false or exceptional provider results "
                "leave the index intact and return a precise error_code."
            ),
            inputs=("vault_id", "user_id", "access_token?", "db?"),
            outputs=("deleted", "storage_deleted", "index_deleted", "filename", "error_code", "error"),
            dependencies=("app.services.vault_upload_service.VaultUploadService",),
            deterministic=False,
        )
    )
except Exception:
    pass
