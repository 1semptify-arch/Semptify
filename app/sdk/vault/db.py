"""Per-tenant vault SQLite datastore.

The vault database is a single SQLite file stored in the tenant's own
connected storage at ``VAULT_DB_FILE`` (``Semptify5.0/.semptify/vault.db``).
SQLite owns live reads/writes for journal, calendar/timeline, and
composer/preview pilot domains; JSON overlays remain export/provenance
output, not the live store.

Remote providers can't open SQLite in place. The runtime pattern is:

    local path -> open_local()  (pragmas + pending migrations on every open)
              -> work
              -> checkpoint_and_close()  (WAL truncated into the main file)
              -> upload the single .db file back

WAL sidecar files (``-wal``/``-shm``) never leave the local temp dir.

Migrations are embedded, numbered SQL files in ``migrations/`` applied in
order on open and gated by ``vault_meta.schema_version`` — there is no
shared server to run them centrally.

Encryption at rest is an open decision — no SQLCipher assumed.

Dependency envelope follows client.py's isolation rule: stdlib + lightweight
``app.core`` path/log-redaction utilities + the storage provider. No FastAPI,
SQLAlchemy, middleware, navigation, or app config.
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.log_redaction import safe_exception_log_details
from app.core.vault_paths import SYSTEM_FOLDER, VAULT_DB_FILE
from app.sdk.vault.errors import VaultError

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
VAULT_DB_FILENAME = "vault.db"
VAULT_DB_MIME = "application/octet-stream"

_MIGRATION_RE = re.compile(r"^(\d+)_.*\.sql$")


class VaultDbError(VaultError):
    """Vault SQLite file could not be created, opened, or synced."""


class VaultDbConflictError(VaultDbError):
    """Remote vault.db changed while a local write was being prepared or uploaded."""


_MUTATION_VERSION_KEY = "mutation_version"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mutation_version(conn: sqlite3.Connection) -> int:
    """Committed remote-mutation generation; legacy vaults without the key are 0."""
    row = conn.execute(
        "SELECT value FROM vault_meta WHERE key = ?",
        (_MUTATION_VERSION_KEY,),
    ).fetchone()
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError) as exc:
        raise VaultDbError("vault.db mutation_version is corrupt") from exc


def _write_mutation_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO vault_meta (key, value) VALUES (?, ?)",
        (_MUTATION_VERSION_KEY, str(version)),
    )


def _advance_mutation_version(conn: sqlite3.Connection) -> int:
    version = _mutation_version(conn) + 1
    _write_mutation_version(conn, version)
    return version


def _migration_files() -> list[tuple[int, Path]]:
    """Numbered migration files, ascending. ``NNNN_name.sql`` -> N."""
    files: list[tuple[int, Path]] = []
    for path in MIGRATIONS_DIR.glob("*.sql"):
        match = _MIGRATION_RE.match(path.name)
        if match:
            files.append((int(match.group(1)), path))
    return sorted(files)


def schema_version(conn: sqlite3.Connection) -> int:
    """Current ``vault_meta.schema_version``; 0 if the table does not exist."""
    try:
        row = conn.execute(
            "SELECT value FROM vault_meta WHERE key = 'schema_version'"
        ).fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row[0]) if row else 0


def _apply_pending_migrations(conn: sqlite3.Connection) -> list[int]:
    """Apply every migration above the current schema_version, in order.

    Each migration runs inside an explicit transaction so a failure cannot
    leave half-applied DDL. Returns the list of version numbers applied.
    """
    current = schema_version(conn)
    applied: list[int] = []
    for number, path in _migration_files():
        if number <= current:
            continue
        script = path.read_text(encoding="utf-8")
        # executescript() implicit-commits before running, so the transaction
        # must live INSIDE the script text — a failed migration then rolls
        # back its DDL instead of half-applying. Migration files must never
        # contain their own BEGIN/COMMIT statements.
        # Escape hatch: a first-line `-- @fk_off` marker runs the migration
        # with foreign_keys OFF (table-rebuild migrations only — DROP on a
        # parent table otherwise cascades into child tables). The pragma is
        # toggled outside the transaction; inside one it is a no-op.
        fk_off = script.lstrip().startswith("-- @fk_off")
        # S608 false positive: `number` is int-cast from a ^(\d+) migration
        # filename, never caller-controlled SQL text. Parameter binding cannot
        # participate in the executescript transaction that must contain it.
        version_stmt = (
            f"INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('schema_version', '{number}');"  # noqa: S608
        )
        try:
            if fk_off:
                conn.execute("PRAGMA foreign_keys = OFF")
            conn.executescript(f"BEGIN;\n{script}\n{version_stmt}\nCOMMIT;")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.rollback()
            raise VaultDbError(f"vault.db migration {path.name} failed: {exc}") from exc
        finally:
            if fk_off:
                conn.execute("PRAGMA foreign_keys = ON")
        applied.append(number)
        current = number
    return applied


def open_local(path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) a vault DB file at a local path.

    Sets the locked pragmas on every open and applies any pending embedded
    migrations. Caller owns the connection — finish with
    ``checkpoint_and_close()`` before uploading the file anywhere.
    """
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    _apply_pending_migrations(conn)
    return conn


def checkpoint_and_close(conn: sqlite3.Connection) -> None:
    """Fold the WAL back into the main file and close.

    Required before upload — the remote copy must be a single self-contained
    ``.db`` file with no live ``-wal``/``-shm`` sidecars.
    """
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()


async def _upload(storage, local: Path) -> None:
    await storage.upload_file(
        file_content=local.read_bytes(),
        destination_path=SYSTEM_FOLDER,
        filename=VAULT_DB_FILENAME,
        mime_type=VAULT_DB_MIME,
    )


async def _create_remote_if_missing(storage, local: Path) -> bool:
    """Create remote vault.db only while it still appears to be missing.

    Creation has the same no-compare-and-swap limitation as replacement; the
    post-upload read is the best available check that this writer's bytes are
    the bytes now stored remotely. Returns True when this call uploaded the
    file, False when an identical concurrent create already landed.
    """
    candidate_hash = _sha256(local.read_bytes())
    if await storage.file_exists(VAULT_DB_FILE):
        try:
            existing = await storage.download_file(VAULT_DB_FILE)
        except Exception as exc:
            raise VaultDbError(f"vault.db creation race could not be inspected: {exc}") from exc
        if _sha256(existing) == candidate_hash:
            return False
        raise VaultDbConflictError(
            "vault.db creation conflict: remote copy appeared while the write was being prepared"
        )
    try:
        await _upload(storage, local)
    except Exception as upload_exc:
        try:
            written = await storage.download_file(VAULT_DB_FILE)
        except Exception as exc:
            logger.warning(
                "vault.db creation upload failed and remote state could not be inspected: %s",
                safe_exception_log_details(exc),
            )
            raise upload_exc
        if _sha256(written) == candidate_hash:
            logger.warning(
                "vault.db creation upload raised after the bytes landed; treating it as committed: %s",
                safe_exception_log_details(upload_exc),
            )
            return True
        raise VaultDbConflictError(
            "vault.db creation conflict: remote copy changed during the write"
        ) from upload_exc
    try:
        written = await storage.download_file(VAULT_DB_FILE)
    except Exception as exc:
        logger.warning(
            "vault.db creation was acknowledged but post-write verification failed: %s",
            safe_exception_log_details(exc),
        )
        return True
    if _sha256(written) != candidate_hash:
        raise VaultDbConflictError(
            "vault.db creation conflict: remote copy changed during the write"
        )
    return True


async def _replace_remote_if_unchanged(storage, local: Path, original: bytes, operation: str) -> None:
    """Replace remote vault.db only while its bytes still match ``original``.

    The storage-provider interface has no compare-and-swap/etag operation, so
    this is best-effort optimistic concurrency rather than a closed race: the
    pre-upload read proves the writer is current at that instant, and a
    successful post-upload read catches an overlapping write that committed
    during the upload. A write that commits only after the verification read
    remains a documented cross-instance limit. Because the provider already
    acknowledged the upload, a verification transport failure is logged but
    does not convert the committed mutation into a false failure.
    """
    original_hash = _sha256(original)
    candidate_hash = _sha256(local.read_bytes())
    try:
        current = await storage.download_file(VAULT_DB_FILE)
    except Exception as exc:
        raise VaultDbError(
            f"vault.db {operation} aborted: remote state could not be verified before write: {exc}"
        ) from exc
    if _sha256(current) != original_hash:
        raise VaultDbConflictError(
            f"vault.db {operation} conflict: remote copy changed while the write was being prepared"
        )

    try:
        await _upload(storage, local)
    except Exception as upload_exc:
        try:
            written = await storage.download_file(VAULT_DB_FILE)
        except Exception as exc:
            logger.warning(
                "vault.db %s upload failed and remote state could not be inspected: %s",
                operation,
                safe_exception_log_details(exc),
            )
            raise upload_exc
        written_hash = _sha256(written)
        if written_hash == candidate_hash:
            logger.warning(
                "vault.db %s upload raised after the bytes landed; treating it as committed: %s",
                operation,
                safe_exception_log_details(upload_exc),
            )
            return
        if written_hash != original_hash:
            raise VaultDbConflictError(
                f"vault.db {operation} conflict: remote copy changed during the write"
            ) from upload_exc
        raise upload_exc

    try:
        written = await storage.download_file(VAULT_DB_FILE)
    except Exception as exc:
        logger.warning(
            "vault.db %s was acknowledged but post-write verification failed: %s",
            operation,
            safe_exception_log_details(exc),
        )
        return
    if _sha256(written) != candidate_hash:
        raise VaultDbConflictError(
            f"vault.db {operation} conflict: remote copy changed during the write"
        )


async def ensure_remote(storage) -> dict:
    """Create or verify+migrate the vault DB in the tenant's storage.

    Idempotent: an existing file is downloaded, opened (running any pending
    migrations), and re-uploaded only if its schema_version advanced. A
    missing file is created at the current schema version and uploaded. An
    existing file that fails to open raises ``VaultDbError`` — the remote
    copy is never overwritten or destroyed. Creation and migration use the
    same optimistic remote-byte checks as ``mutate_remote`` and raise
    ``VaultDbConflictError`` when a competing remote write is detected.

    Returns ``{"success": True, "state": ..., "schema_version": int,
    "path": VAULT_DB_FILE}`` where state is ``created`` | ``verified`` |
    ``migrated``.
    """
    workdir = Path(tempfile.mkdtemp(prefix="semptify_vaultdb_"))
    local = workdir / VAULT_DB_FILENAME
    try:
        if await storage.file_exists(VAULT_DB_FILE):
            original = await storage.download_file(VAULT_DB_FILE)
            local.write_bytes(original)
            try:
                probe = sqlite3.connect(str(local))
                before = schema_version(probe)
                probe.close()
                conn = open_local(local)
            except sqlite3.Error as exc:
                raise VaultDbError(
                    f"Existing vault.db failed to open: {exc}"
                ) from exc
            after = schema_version(conn)
            if after > before:
                try:
                    _advance_mutation_version(conn)
                    conn.commit()
                except (sqlite3.Error, VaultDbError) as exc:
                    conn.rollback()
                    checkpoint_and_close(conn)
                    if isinstance(exc, VaultDbError):
                        raise
                    raise VaultDbError(
                        f"vault.db migration version update failed: {exc}"
                    ) from exc
            checkpoint_and_close(conn)
            if after > before:
                await _replace_remote_if_unchanged(storage, local, original, "migration")
                state = "migrated"
            else:
                state = "verified"
            return {
                "success": True,
                "state": state,
                "schema_version": after,
                "path": VAULT_DB_FILE,
            }

        conn = open_local(local)
        version = schema_version(conn)
        _write_mutation_version(conn, 0)
        conn.commit()
        checkpoint_and_close(conn)
        from app.sdk.vault.folders import ensure_vault_folders

        if not await ensure_vault_folders(storage, [SYSTEM_FOLDER]):
            raise VaultDbError(f"Failed to create vault system folder {SYSTEM_FOLDER}")
        created = await _create_remote_if_missing(storage, local)
        return {
            "success": True,
            "state": "created" if created else "verified",
            "schema_version": version,
            "path": VAULT_DB_FILE,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def read_remote(storage, work: Callable[[sqlite3.Connection], Any], default: Any = None) -> Any:
    """Download vault.db, run ``work(conn)``, close — no upload.

    The read counterpart to ``mutate_remote``: the file is pulled, opened
    (pending migrations apply to the local copy only — they persist on the
    next write), read, and discarded. Returns ``default`` when the file
    does not exist (provisioning has not run — callers treat the domain
    as simply empty, matching legacy failure semantics). A file that
    exists but fails to open raises ``VaultDbError``.
    """
    workdir = Path(tempfile.mkdtemp(prefix="semptify_vaultdb_"))
    local = workdir / VAULT_DB_FILENAME
    try:
        if not await storage.file_exists(VAULT_DB_FILE):
            return default
        local.write_bytes(await storage.download_file(VAULT_DB_FILE))
        try:
            conn = open_local(local)
        except sqlite3.Error as exc:
            raise VaultDbError(f"vault.db failed to open: {exc}") from exc
        try:
            return work(conn)
        finally:
            checkpoint_and_close(conn)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def mutate_remote(storage, work: Callable[[sqlite3.Connection], Any]) -> Any:
    """Download vault.db, run ``work(conn)``, checkpoint, re-upload.

    The single write path for live vault data: pull the file, open it
    (pending migrations apply on open), mutate inside one commit, fold the
    WAL, and upload the self-contained file back. Every committed mutation
    advances ``vault_meta.mutation_version`` in the same transaction as
    ``work``. Before upload, the remote file's SHA-256 must still match the
    bytes this writer downloaded; after upload, a successful verification
    read must match this writer's result. A mismatch raises
    ``VaultDbConflictError`` instead of silently reporting a stale
    last-write-wins overwrite as success. If ``work`` raises, the remote
    file is left untouched.

    This is optimistic detection, not atomic compare-and-swap: the provider
    interface does not expose etags or conditional writes, so an overlapping
    writer that commits only after this writer's post-upload verification can
    still overwrite it. Closing that cross-instance race requires
    provider-native conditional-write support and is deliberately out of
    scope for this minimal SDK hardening. If the verification read itself
    fails after the provider acknowledged the upload, the mutation is treated
    as committed and the verification failure is logged rather than falsely
    reporting a write failure. If the upload call raises after the candidate
    bytes landed, the post-failure read recognizes those bytes and treats the
    write as committed rather than inviting a duplicate retry.

    Requires the file to already exist — provisioning (ensure_remote)
    creates it. Per-call cost is three downloads + one upload (initial,
    pre-write freshness, post-write verification), so callers should batch
    mutations rather than call this per row.
    """
    workdir = Path(tempfile.mkdtemp(prefix="semptify_vaultdb_"))
    local = workdir / VAULT_DB_FILENAME
    try:
        if not await storage.file_exists(VAULT_DB_FILE):
            raise VaultDbError(
                f"vault.db not found at {VAULT_DB_FILE} — provisioning has not run"
            )
        original = await storage.download_file(VAULT_DB_FILE)
        local.write_bytes(original)
        try:
            conn = open_local(local)
        except sqlite3.Error as exc:
            raise VaultDbError(f"vault.db failed to open: {exc}") from exc
        try:
            base_version = _mutation_version(conn)
            result = work(conn)
            _write_mutation_version(conn, base_version + 1)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            checkpoint_and_close(conn)
        await _replace_remote_if_unchanged(storage, local, original, "mutation")
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def mutate_remote_ensured(storage, work: Callable[[sqlite3.Connection], Any]) -> Any:
    """``mutate_remote`` that first provisions vault.db when missing.

    Live stores must keep working for users whose vault predates the
    SQLite provisioning step — the first write lazily creates the file
    via ``ensure_remote`` (idempotent verify-or-create), then mutates.
    """
    if not await storage.file_exists(VAULT_DB_FILE):
        await ensure_remote(storage)
    return await mutate_remote(storage, work)
