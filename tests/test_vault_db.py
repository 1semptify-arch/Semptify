"""Vault SQLite datastore — current schema baseline, pragmas, embedded migrations, remote sync."""

import asyncio
import logging
import sqlite3

import pytest

from app.core.vault_paths import VAULT_DB_FILE
from app.sdk.vault import VaultDbConflictError, db as vault_db
from app.sdk.vault.db import VaultDbError


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these are pure SQLite/vault tests."""
    yield

EXPECTED_TABLES = {
    "vault_meta",
    "documents",
    "document_fields",
    "overlays",
    "share_tokens",
    "contacts",
    "appointments",
    "interactions",
    "journal_entries",
    "timeline_events",
    "calendar_events",
    "ledger_entries",
    "dispute_packets",
    "resource_directory",
}

SENSITIVE_TENANT_PATH = "/private/tenant/secret lease.pdf"
SENSITIVE_ENDPOINT = "https://storage-provider.invalid/upload?access_token=RAW-PROVIDER-SECRET"
SENSITIVE_HOST = "storage-provider.invalid"
SENSITIVE_CREDENTIAL = "access_token=RAW-PROVIDER-SECRET"
SENSITIVE_PROVIDER_MESSAGE = (
    "provider failure "
    f"path={SENSITIVE_TENANT_PATH} "
    f"endpoint={SENSITIVE_ENDPOINT} "
    f"host={SENSITIVE_HOST} "
    f"{SENSITIVE_CREDENTIAL}"
)
SENSITIVE_MARKERS = (
    SENSITIVE_TENANT_PATH,
    SENSITIVE_ENDPOINT,
    SENSITIVE_HOST,
    SENSITIVE_CREDENTIAL,
    "RAW-PROVIDER-SECRET",
    SENSITIVE_PROVIDER_MESSAGE,
)


class SensitiveProviderError(RuntimeError):
    """Provider-style failure whose message is deliberately sensitive."""

    def __init__(self, message: str = SENSITIVE_PROVIDER_MESSAGE):
        super().__init__(message)
        self.status_code = 503


class FakeStorageProvider:
    """Dict-backed storage — files keyed by full path."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.uploads = 0
        self.deletes = 0

    async def file_exists(self, path: str) -> bool:
        return path in self.files

    async def download_file(self, path: str) -> bytes:
        return self.files[path]

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        self.files[f"{destination_path}/{filename}"] = file_content
        self.uploads += 1
        from app.core.utc import utc_now
        from app.services.storage.base import StorageFile

        return StorageFile(
            id="fake",
            name=filename,
            path=f"{destination_path}/{filename}",
            size=len(file_content),
            mime_type=mime_type or "application/octet-stream",
            modified_at=utc_now(),
            is_folder=False,
        )

    async def delete_file(self, path: str) -> bool:
        self.deletes += 1
        return self.files.pop(path, None) is not None

    async def create_folder(self, path: str) -> bool:
        self.files.setdefault(path, b"<folder>")
        return True


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r[0] for r in rows}


def _meta_value_from_bytes(tmp_path, data: bytes, key: str, name: str = "copy"):
    path = tmp_path / f"{name}.db"
    path.write_bytes(data)
    conn = sqlite3.connect(str(path))
    row = conn.execute("SELECT value FROM vault_meta WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row[0] if row else None


def _db_bytes_with_meta(tmp_path, source: bytes, key: str, value: str, name: str) -> bytes:
    path = tmp_path / f"{name}.db"
    path.write_bytes(source)
    conn = vault_db.open_local(path)
    conn.execute("INSERT OR REPLACE INTO vault_meta (key, value) VALUES (?, ?)", (key, value))
    conn.commit()
    vault_db.checkpoint_and_close(conn)
    return path.read_bytes()


def _meta_write_work(key: str, value: str):
    def work(conn):
        conn.execute("INSERT OR REPLACE INTO vault_meta (key, value) VALUES (?, ?)", (key, value))
        return value

    return work


def _assert_sensitive_provider_material_absent(log_text: str) -> None:
    for marker in SENSITIVE_MARKERS:
        assert marker not in log_text
    assert "Traceback" not in log_text
    assert "traceback" not in log_text


def _assert_actionable_sensitive_warning(log_text: str, message_fragment: str) -> None:
    assert message_fragment in log_text
    assert "error_id=err_" in log_text
    assert "exception_type=SensitiveProviderError" in log_text
    assert "http_status=503" in log_text


class SwapOnDownloadStorage(FakeStorageProvider):
    """Replace vault.db when a numbered download begins (contention simulator)."""

    def __init__(self, on_download: int):
        super().__init__()
        self.on_download = on_download
        self.replacement: bytes | None = None
        self.downloads = 0

    async def download_file(self, path: str) -> bytes:
        if path == VAULT_DB_FILE:
            self.downloads += 1
            if self.downloads == self.on_download and self.replacement is not None:
                self.files[path] = self.replacement
        return self.files[path]


class FailOnDownloadStorage(FakeStorageProvider):
    """Raise a transport-style error on one numbered vault.db download."""

    def __init__(self, on_download: int, error_factory=None):
        super().__init__()
        self.on_download = on_download
        self.downloads = 0
        self.error_factory = error_factory or (lambda: RuntimeError("simulated provider read failure"))

    async def download_file(self, path: str) -> bytes:
        if path == VAULT_DB_FILE:
            self.downloads += 1
            if self.downloads == self.on_download:
                raise self.error_factory()
        return self.files[path]


class WriteThenFailUploadStorage(FakeStorageProvider):
    """Write the uploaded bytes, then simulate a provider response/transport error."""

    def __init__(self, on_upload: int, error_factory=None):
        super().__init__()
        self.on_upload = on_upload
        self.error_factory = error_factory or (
            lambda: RuntimeError("simulated provider response failure after write")
        )

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        if self.uploads + 1 == self.on_upload:
            self.files[f"{destination_path}/{filename}"] = file_content
            self.uploads += 1
            raise self.error_factory()
        return await super().upload_file(file_content, destination_path, filename, mime_type)


class FailUploadAndDownloadStorage(FakeStorageProvider):
    """Fail one numbered upload before writing and one numbered download."""

    def __init__(self, on_upload: int, on_download: int, error_factory=None):
        super().__init__()
        self.on_upload = on_upload
        self.on_download = on_download
        self.downloads = 0
        self.error_factory = error_factory or (lambda: RuntimeError("simulated provider failure"))

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        if self.uploads + 1 == self.on_upload:
            self.uploads += 1
            raise self.error_factory()
        return await super().upload_file(file_content, destination_path, filename, mime_type)

    async def download_file(self, path: str) -> bytes:
        if path == VAULT_DB_FILE:
            self.downloads += 1
            if self.downloads == self.on_download:
                raise self.error_factory()
        return self.files[path]


class AppearOnSecondExistsStorage(FakeStorageProvider):
    """Simulate another creator landing between the missing check and upload."""

    def __init__(self, replacement: bytes):
        super().__init__()
        self.replacement = replacement
        self.exists_calls = 0

    async def file_exists(self, path: str) -> bool:
        if path == VAULT_DB_FILE:
            self.exists_calls += 1
            if self.exists_calls == 2:
                self.files[path] = self.replacement
                return True
        return path in self.files


class InitialReadGateStorage(FakeStorageProvider):
    """Force two mutate_remote calls to read the same original vault bytes."""

    def __init__(self):
        super().__init__()
        self.initial_reads = 0
        self.armed = False
        self.both_read = asyncio.Event()

    async def download_file(self, path: str) -> bytes:
        if self.armed and path == VAULT_DB_FILE and self.initial_reads < 2:
            self.initial_reads += 1
            data = self.files[path]
            if self.initial_reads == 2:
                self.both_read.set()
            await self.both_read.wait()
            return data
        return self.files[path]


def test_open_local_creates_current_schema(tmp_path):
    conn = vault_db.open_local(tmp_path / "vault.db")
    assert EXPECTED_TABLES <= _table_names(conn)
    assert vault_db.schema_version(conn) == 4
    row = conn.execute(
        "SELECT value FROM vault_meta WHERE key='processed_document_count'"
    ).fetchone()
    assert row == ("0",)
    vault_db.checkpoint_and_close(conn)


def test_open_local_sets_pragmas(tmp_path):
    conn = vault_db.open_local(tmp_path / "vault.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    vault_db.checkpoint_and_close(conn)


def test_open_local_is_idempotent(tmp_path):
    path = tmp_path / "vault.db"
    vault_db.checkpoint_and_close(vault_db.open_local(path))
    conn = vault_db.open_local(path)  # second open: no migrations re-run
    assert vault_db.schema_version(conn) == 4
    vault_db.checkpoint_and_close(conn)


def test_foreign_keys_enforced(tmp_path):
    conn = vault_db.open_local(tmp_path / "vault.db")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO document_fields (id, document_id, label, created_at, updated_at)"
            " VALUES ('f1', 'missing-doc', 'x', '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
        )
    conn.rollback()
    vault_db.checkpoint_and_close(conn)


def test_doc_type_check_constraint(tmp_path):
    conn = vault_db.open_local(tmp_path / "vault.db")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO documents (id, name, doc_type, uploaded_at, storage_ref,"
            " created_at, updated_at) VALUES ('d1','x','bogus','t','ref','t','t')"
        )
    conn.rollback()
    vault_db.checkpoint_and_close(conn)


def test_migration_runner_gates_on_schema_version(tmp_path, monkeypatch):
    migdir = tmp_path / "migrations"
    migdir.mkdir()
    (migdir / "0001_base.sql").write_text(
        "CREATE TABLE vault_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);\n"
        "CREATE TABLE first_t (id TEXT PRIMARY KEY);\n"
        "INSERT INTO vault_meta (key, value) VALUES ('schema_version', '1');",
        encoding="utf-8",
    )
    (migdir / "0002_later.sql").write_text(
        "CREATE TABLE second_t (id TEXT PRIMARY KEY);", encoding="utf-8"
    )
    monkeypatch.setattr(vault_db, "MIGRATIONS_DIR", migdir)

    path = tmp_path / "vault.db"
    conn = vault_db.open_local(path)
    assert vault_db.schema_version(conn) == 2
    assert {"vault_meta", "first_t", "second_t"} <= _table_names(conn)
    vault_db.checkpoint_and_close(conn)

    # Simulate a file already at v2: nothing re-applies on reopen.
    conn = vault_db.open_local(path)
    assert vault_db.schema_version(conn) == 2
    vault_db.checkpoint_and_close(conn)


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    migdir = tmp_path / "migrations"
    migdir.mkdir()
    (migdir / "0001_base.sql").write_text(
        "CREATE TABLE vault_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);\n"
        "INSERT INTO vault_meta (key, value) VALUES ('schema_version', '1');",
        encoding="utf-8",
    )
    (migdir / "0002_broken.sql").write_text("THIS IS NOT SQL;", encoding="utf-8")
    monkeypatch.setattr(vault_db, "MIGRATIONS_DIR", migdir)

    with pytest.raises(VaultDbError):
        vault_db.open_local(tmp_path / "vault.db")

    # version stays at 1 — the broken migration must not half-apply
    conn = sqlite3.connect(str(tmp_path / "vault.db"))
    assert vault_db.schema_version(conn) == 1
    conn.close()


@pytest.mark.anyio
async def test_ensure_remote_creates_and_uploads(tmp_path):
    storage = FakeStorageProvider()
    result = await vault_db.ensure_remote(storage)
    assert result["success"] is True
    assert result["state"] == "created"
    assert result["schema_version"] == 4
    assert VAULT_DB_FILE in storage.files
    assert storage.files[VAULT_DB_FILE].startswith(b"SQLite format 3")


@pytest.mark.anyio
async def test_ensure_remote_verifies_current_file(tmp_path):
    storage = FakeStorageProvider()
    await vault_db.ensure_remote(storage)
    uploads_after_create = storage.uploads

    result = await vault_db.ensure_remote(storage)
    assert result["state"] == "verified"
    assert result["schema_version"] == 4
    assert storage.uploads == uploads_after_create  # no needless re-upload


@pytest.mark.anyio
async def test_ensure_remote_migrates_stale_file(tmp_path, monkeypatch):
    storage = FakeStorageProvider()
    await vault_db.ensure_remote(storage)

    # Ship a new migration after the file already exists at the current baseline.
    real_dir = vault_db.MIGRATIONS_DIR
    migdir = tmp_path / "migrations"
    migdir.mkdir()
    for f in real_dir.glob("*.sql"):
        (migdir / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    next_migration = max(
        int(migration_file.name.split("_", 1)[0])
        for migration_file in real_dir.glob("*.sql")
    ) + 1
    (migdir / f"{next_migration:04d}_extra.sql").write_text(
        "CREATE TABLE extra_t (id TEXT PRIMARY KEY);", encoding="utf-8"
    )
    monkeypatch.setattr(vault_db, "MIGRATIONS_DIR", migdir)

    result = await vault_db.ensure_remote(storage)
    assert result["state"] == "migrated"
    assert result["schema_version"] == next_migration
    assert VAULT_DB_FILE in storage.files

    # The re-uploaded file really is at the probe version.
    local = tmp_path / "roundtrip.db"
    local.write_bytes(storage.files[VAULT_DB_FILE])
    conn = vault_db.open_local(local)
    assert vault_db.schema_version(conn) == next_migration
    assert "extra_t" in _table_names(conn)
    vault_db.checkpoint_and_close(conn)
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "migration-version") == "1"


@pytest.mark.anyio
async def test_ensure_remote_refuses_corrupt_file():
    storage = FakeStorageProvider()
    storage.files[VAULT_DB_FILE] = b"not a sqlite database"
    with pytest.raises(VaultDbError):
        await vault_db.ensure_remote(storage)
    # The corrupt remote copy is left in place — never destroyed.
    assert storage.files[VAULT_DB_FILE] == b"not a sqlite database"


@pytest.mark.anyio
async def test_ensure_remote_creation_conflicts_when_competing_creator_appears(tmp_path):
    competing = tmp_path / "competing-create.db"
    vault_db.checkpoint_and_close(vault_db.open_local(competing))
    storage = AppearOnSecondExistsStorage(competing.read_bytes())

    with pytest.raises(VaultDbConflictError, match="creation conflict"):
        await vault_db.ensure_remote(storage)

    assert storage.uploads == 0
    assert storage.files[VAULT_DB_FILE] == competing.read_bytes()


@pytest.mark.anyio
async def test_ensure_remote_creation_treats_upload_error_after_bytes_landed_as_committed(tmp_path):
    storage = WriteThenFailUploadStorage(on_upload=1)

    result = await vault_db.ensure_remote(storage)

    assert result["state"] == "created"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "ambiguous-create") == "0"


@pytest.mark.anyio
async def test_mutate_remote_versions_write_and_uploads_without_delete(tmp_path):
    storage = FakeStorageProvider()
    await vault_db.ensure_remote(storage)
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "created") == "0"
    uploads_after_create = storage.uploads

    result = await vault_db.mutate_remote(storage, _meta_write_work("write_marker", "written"))

    assert result == "written"
    assert storage.uploads == uploads_after_create + 1
    assert storage.deletes == 0
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "write_marker", "mutated") == "written"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "versioned") == "1"

    await vault_db.mutate_remote(storage, _meta_write_work("second_marker", "written"))
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "write_marker", "first-preserved") == "written"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "second_marker", "second-preserved") == "written"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "versioned-again") == "2"


@pytest.mark.anyio
async def test_mutate_remote_work_error_leaves_remote_bytes_unchanged(tmp_path):
    storage = FakeStorageProvider()
    await vault_db.ensure_remote(storage)
    original = storage.files[VAULT_DB_FILE]
    uploads_after_create = storage.uploads

    def broken_work(conn):
        conn.execute("INSERT OR REPLACE INTO vault_meta (key, value) VALUES ('broken_write', 'rolled-back')")
        raise RuntimeError("work failed")

    with pytest.raises(RuntimeError, match="work failed"):
        await vault_db.mutate_remote(storage, broken_work)

    assert storage.files[VAULT_DB_FILE] == original
    assert storage.uploads == uploads_after_create


@pytest.mark.anyio
async def test_mutate_remote_ensured_provisions_then_versions_first_write(tmp_path):
    storage = FakeStorageProvider()

    result = await vault_db.mutate_remote_ensured(storage, _meta_write_work("first_write", "ok"))

    assert result == "ok"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "first_write", "ensured-write") == "ok"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "ensured-version") == "1"


@pytest.mark.anyio
async def test_mutate_remote_post_write_verification_failure_preserves_acknowledged_write(tmp_path):
    storage = FailOnDownloadStorage(on_download=3)
    await vault_db.ensure_remote(storage)
    storage.downloads = 0

    result = await vault_db.mutate_remote(storage, _meta_write_work("verified_write", "committed"))

    assert result == "committed"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "verified_write", "committed-check") == "committed"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "committed-version") == "1"


@pytest.mark.anyio
async def test_mutate_remote_treats_upload_error_after_bytes_landed_as_committed(tmp_path):
    storage = WriteThenFailUploadStorage(on_upload=2)
    await vault_db.ensure_remote(storage)

    result = await vault_db.mutate_remote(storage, _meta_write_work("ambiguous_write", "committed"))

    assert result == "committed"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "ambiguous_write", "ambiguous-check") == "committed"
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "mutation_version", "ambiguous-version") == "1"


@pytest.mark.anyio
async def test_mutate_remote_stale_writer_conflicts_before_upload(tmp_path):
    storage = SwapOnDownloadStorage(on_download=2)
    await vault_db.ensure_remote(storage)
    original = storage.files[VAULT_DB_FILE]
    storage.replacement = _db_bytes_with_meta(tmp_path, original, "competing_writer", "landed", "competing")
    uploads_after_create = storage.uploads
    storage.downloads = 0

    with pytest.raises(VaultDbConflictError, match="while the write was being prepared"):
        await vault_db.mutate_remote(storage, _meta_write_work("stale_writer", "rejected"))

    assert storage.uploads == uploads_after_create  # stale writer never overwrote the newer copy
    assert storage.deletes == 0
    assert storage.files[VAULT_DB_FILE] == storage.replacement
    assert _meta_value_from_bytes(tmp_path, storage.files[VAULT_DB_FILE], "stale_writer", "stale-check") is None


@pytest.mark.anyio
async def test_mutate_remote_detects_overwrite_during_upload(tmp_path):
    storage = SwapOnDownloadStorage(on_download=3)
    await vault_db.ensure_remote(storage)
    original = storage.files[VAULT_DB_FILE]
    storage.replacement = _db_bytes_with_meta(tmp_path, original, "competing_writer", "landed", "competing")
    uploads_after_create = storage.uploads
    storage.downloads = 0

    with pytest.raises(VaultDbConflictError, match="during the write"):
        await vault_db.mutate_remote(storage, _meta_write_work("verified_write", "rejected"))

    assert storage.uploads == uploads_after_create + 1
    assert storage.deletes == 0
    assert storage.files[VAULT_DB_FILE] == storage.replacement


@pytest.mark.anyio
async def test_concurrent_mutate_remote_rejects_one_stale_writer(tmp_path):
    storage = InitialReadGateStorage()
    await vault_db.ensure_remote(storage)
    storage.armed = True

    results = await asyncio.gather(
        vault_db.mutate_remote(storage, _meta_write_work("race_a", "a")),
        vault_db.mutate_remote(storage, _meta_write_work("race_b", "b")),
        return_exceptions=True,
    )

    successes = [r for r in results if r in {"a", "b"}]
    conflicts = [r for r in results if isinstance(r, VaultDbConflictError)]
    assert len(successes) == 1, repr(results)
    assert len(conflicts) == 1, repr(results)

    final = storage.files[VAULT_DB_FILE]
    race_values = {
        _meta_value_from_bytes(tmp_path, final, "race_a", "final-a"),
        _meta_value_from_bytes(tmp_path, final, "race_b", "final-b"),
    }
    assert race_values in ({"a", None}, {None, "b"})
    assert _meta_value_from_bytes(tmp_path, final, "mutation_version", "final-version") == "1"


@pytest.mark.anyio
async def test_ensure_remote_migration_conflicts_instead_of_clobbering(tmp_path, monkeypatch):
    storage = SwapOnDownloadStorage(on_download=2)
    await vault_db.ensure_remote(storage)
    original = storage.files[VAULT_DB_FILE]

    real_dir = vault_db.MIGRATIONS_DIR
    migdir = tmp_path / "migrations"
    migdir.mkdir()
    for f in real_dir.glob("*.sql"):
        (migdir / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    next_migration = max(
        int(migration_file.name.split("_", 1)[0])
        for migration_file in real_dir.glob("*.sql")
    ) + 1
    (migdir / f"{next_migration:04d}_extra.sql").write_text(
        "CREATE TABLE extra_t (id TEXT PRIMARY KEY);", encoding="utf-8"
    )
    monkeypatch.setattr(vault_db, "MIGRATIONS_DIR", migdir)

    storage.replacement = _db_bytes_with_meta(tmp_path, original, "competing_writer", "landed", "migration-race")
    uploads_after_create = storage.uploads
    storage.downloads = 0

    with pytest.raises(VaultDbConflictError, match="migration conflict"):
        await vault_db.ensure_remote(storage)

    assert storage.uploads == uploads_after_create
    assert storage.files[VAULT_DB_FILE] == storage.replacement


@pytest.mark.anyio
async def test_ensure_remote_creation_upload_inspection_failure_log_is_sanitized(caplog):
    storage = FailUploadAndDownloadStorage(
        on_upload=1,
        on_download=1,
        error_factory=SensitiveProviderError,
    )

    with caplog.at_level(logging.WARNING, logger="app.sdk.vault.db"):
        with pytest.raises(SensitiveProviderError):
            await vault_db.ensure_remote(storage)

    log_text = caplog.text
    _assert_sensitive_provider_material_absent(log_text)
    _assert_actionable_sensitive_warning(
        log_text,
        "vault.db creation upload failed and remote state could not be inspected",
    )


@pytest.mark.anyio
async def test_ensure_remote_creation_ambiguous_upload_log_is_sanitized(caplog):
    storage = WriteThenFailUploadStorage(on_upload=1, error_factory=SensitiveProviderError)

    with caplog.at_level(logging.WARNING, logger="app.sdk.vault.db"):
        result = await vault_db.ensure_remote(storage)

    assert result["state"] == "created"
    log_text = caplog.text
    _assert_sensitive_provider_material_absent(log_text)
    _assert_actionable_sensitive_warning(
        log_text,
        "vault.db creation upload raised after the bytes landed; treating it as committed",
    )


@pytest.mark.anyio
async def test_ensure_remote_creation_post_write_verification_failure_log_is_sanitized(caplog):
    storage = FailOnDownloadStorage(on_download=1, error_factory=SensitiveProviderError)

    with caplog.at_level(logging.WARNING, logger="app.sdk.vault.db"):
        result = await vault_db.ensure_remote(storage)

    assert result["state"] == "created"
    log_text = caplog.text
    _assert_sensitive_provider_material_absent(log_text)
    _assert_actionable_sensitive_warning(
        log_text,
        "vault.db creation was acknowledged but post-write verification failed",
    )


@pytest.mark.anyio
async def test_mutate_remote_upload_inspection_failure_log_is_sanitized(caplog):
    storage = FailUploadAndDownloadStorage(
        on_upload=2,
        on_download=3,
        error_factory=SensitiveProviderError,
    )
    await vault_db.ensure_remote(storage)
    storage.downloads = 0

    with caplog.at_level(logging.WARNING, logger="app.sdk.vault.db"):
        with pytest.raises(SensitiveProviderError):
            await vault_db.mutate_remote(storage, _meta_write_work("rejected_write", "rejected"))

    log_text = caplog.text
    _assert_sensitive_provider_material_absent(log_text)
    _assert_actionable_sensitive_warning(
        log_text,
        "vault.db mutation upload failed and remote state could not be inspected",
    )


@pytest.mark.anyio
async def test_mutate_remote_ambiguous_upload_log_is_sanitized(caplog):
    storage = WriteThenFailUploadStorage(on_upload=2, error_factory=SensitiveProviderError)
    await vault_db.ensure_remote(storage)

    with caplog.at_level(logging.WARNING, logger="app.sdk.vault.db"):
        result = await vault_db.mutate_remote(storage, _meta_write_work("ambiguous_write", "committed"))

    assert result == "committed"
    log_text = caplog.text
    _assert_sensitive_provider_material_absent(log_text)
    _assert_actionable_sensitive_warning(
        log_text,
        "vault.db mutation upload raised after the bytes landed; treating it as committed",
    )


@pytest.mark.anyio
async def test_mutate_remote_post_write_verification_failure_log_is_sanitized(caplog):
    storage = FailOnDownloadStorage(on_download=3, error_factory=SensitiveProviderError)
    await vault_db.ensure_remote(storage)
    storage.downloads = 0

    with caplog.at_level(logging.WARNING, logger="app.sdk.vault.db"):
        result = await vault_db.mutate_remote(storage, _meta_write_work("verified_write", "committed"))

    assert result == "committed"
    log_text = caplog.text
    _assert_sensitive_provider_material_absent(log_text)
    _assert_actionable_sensitive_warning(
        log_text,
        "vault.db mutation was acknowledged but post-write verification failed",
    )


@pytest.mark.anyio
async def test_ensure_remote_migration_post_write_verification_failure_log_is_sanitized(
    tmp_path,
    monkeypatch,
    caplog,
):
    storage = FailOnDownloadStorage(on_download=3, error_factory=SensitiveProviderError)
    await vault_db.ensure_remote(storage)

    real_dir = vault_db.MIGRATIONS_DIR
    migdir = tmp_path / "migrations"
    migdir.mkdir()
    for migration_file in real_dir.glob("*.sql"):
        (migdir / migration_file.name).write_text(
            migration_file.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    next_migration = max(
        int(migration_file.name.split("_", 1)[0])
        for migration_file in real_dir.glob("*.sql")
    ) + 1
    (migdir / f"{next_migration:04d}_extra.sql").write_text(
        "CREATE TABLE extra_t (id TEXT PRIMARY KEY);",
        encoding="utf-8",
    )
    monkeypatch.setattr(vault_db, "MIGRATIONS_DIR", migdir)
    storage.downloads = 0

    with caplog.at_level(logging.WARNING, logger="app.sdk.vault.db"):
        result = await vault_db.ensure_remote(storage)

    assert result["state"] == "migrated"
    log_text = caplog.text
    _assert_sensitive_provider_material_absent(log_text)
    _assert_actionable_sensitive_warning(
        log_text,
        "vault.db migration was acknowledged but post-write verification failed",
    )
