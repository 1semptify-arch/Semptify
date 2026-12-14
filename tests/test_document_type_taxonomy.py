"""Regression proof for the single tenant-vault document-type vocabulary."""

import re
import sqlite3
from pathlib import Path

import pytest

from app.core.document_types import DOCUMENT_TYPE_KEYS, DOCUMENT_TYPES, document_type_or_unclassified
from app.sdk.vault import db as vault_db


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these are pure SQLite/vault tests."""
    yield


EXPECTED_DOCUMENT_TYPE_KEYS = tuple(
    sorted(
        (
            "lease",
            "eviction_notice",
            "notice_to_vacate",
            "repair_request",
            "payment_record",
            "inspection_report",
            "correspondence",
            "house_rules",
            "rent_receipt",
            "move_in_inspection",
            "court_summons",
            "other",
        )
    )
)
LEGACY_FREEFORM_TYPES = ("notice", "evidence")

_DOC_TYPE_CHECK_RE = re.compile(
    r"doc_type\s+TEXT(?:\s+NOT\s+NULL)?\s+CHECK\s*\("
    r"\s*(?:doc_type\s+IS\s+NULL\s+OR\s+)?doc_type\s+IN\s*\((?P<values>[^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)


def _doc_type_check_values(sql: str, source: str) -> tuple[str, ...]:
    match = _DOC_TYPE_CHECK_RE.search(sql)
    assert match, f"documents.doc_type CHECK not found in {source}"
    return tuple(re.findall(r"'([^']+)'", match.group("values")))


def _insert_document(conn: sqlite3.Connection, doc_id: str, doc_type: str | None) -> None:
    conn.execute(
        "INSERT INTO documents (id, name, doc_type, uploaded_at, storage_ref, created_at, updated_at)"
        " VALUES (?, ?, ?, 't', 'r', 't', 't')",
        (doc_id, f"{doc_id}.pdf", doc_type),
    )


def test_document_type_keys_are_the_single_owned_vocabulary():
    assert DOCUMENT_TYPE_KEYS == EXPECTED_DOCUMENT_TYPE_KEYS
    assert tuple(sorted(DOCUMENT_TYPES)) == DOCUMENT_TYPE_KEYS
    assert len(DOCUMENT_TYPE_KEYS) == len(set(DOCUMENT_TYPE_KEYS))
    assert all(DOCUMENT_TYPES[key]["key"] == key for key in DOCUMENT_TYPE_KEYS)
    assert set(LEGACY_FREEFORM_TYPES).isdisjoint(DOCUMENT_TYPE_KEYS)


def test_document_type_or_unclassified_implements_legacy_zero_possession_policy():
    assert document_type_or_unclassified("lease") == "lease"
    assert document_type_or_unclassified("other") == "other"
    assert document_type_or_unclassified("") is None
    assert document_type_or_unclassified(None) is None
    for legacy_type in LEGACY_FREEFORM_TYPES:
        assert document_type_or_unclassified(legacy_type) is None
    assert document_type_or_unclassified("not_a_type") is None


@pytest.mark.parametrize("filename", ["0002_doc_types_union.sql", "0004_document_index.sql"])
def test_vault_migration_doc_type_checks_match_owned_vocabulary(filename):
    migrations_dir = Path(__file__).parents[1] / "app" / "sdk" / "vault" / "migrations"
    sql = (migrations_dir / filename).read_text(encoding="utf-8")
    values = _doc_type_check_values(sql, filename)

    assert len(values) == len(set(values))
    assert frozenset(values) == frozenset(DOCUMENT_TYPE_KEYS)
    assert set(LEGACY_FREEFORM_TYPES).isdisjoint(values)


def test_final_vault_schema_accepts_canonical_keys_and_null_rejects_legacy_freeform(tmp_path):
    conn = vault_db.open_local(tmp_path / "vault.db")
    assert vault_db.schema_version(conn) == 4

    schema_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='documents'"
    ).fetchone()[0]
    schema_values = _doc_type_check_values(schema_sql, "live documents table")
    assert len(schema_values) == len(set(schema_values))
    assert frozenset(schema_values) == frozenset(DOCUMENT_TYPE_KEYS)

    _insert_document(conn, "doc_unclassified", None)
    for key in DOCUMENT_TYPE_KEYS:
        _insert_document(conn, f"doc_{key}", key)
    conn.commit()
    count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    assert count == len(DOCUMENT_TYPE_KEYS) + 1

    for legacy_type in LEGACY_FREEFORM_TYPES:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_document(conn, f"doc_legacy_{legacy_type}", legacy_type)
        conn.rollback()

    vault_db.checkpoint_and_close(conn)


def test_document_center_validation_uses_owned_vocabulary():
    from app.modules.document_center.router import ALLOWED_DOCUMENT_TYPES

    assert ALLOWED_DOCUMENT_TYPES == frozenset(DOCUMENT_TYPE_KEYS)
    assert set(LEGACY_FREEFORM_TYPES).isdisjoint(ALLOWED_DOCUMENT_TYPES)


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_type", LEGACY_FREEFORM_TYPES)
async def test_document_center_type_endpoint_rejects_legacy_freeform(client, legacy_type):
    from app.core.cookie_auth import sign_user_id
    from app.core.user_id import COOKIE_USER_ID

    client.cookies.set(COOKIE_USER_ID, sign_user_id("GUowner123"))
    rejected = await client.post(
        "/api/dc/document/doc_taxonomy/type",
        json={"document_type": legacy_type},
    )

    assert rejected.status_code == 400
    payload = rejected.json()
    assert payload["error"] == "invalid_document_type"
    assert payload["allowed"] == list(DOCUMENT_TYPE_KEYS)


def test_vault_manifest_type_write_path_uses_same_validation_and_legacy_policy():
    from app.services.vault_upload_service import VaultDocumentIndex

    assert VaultDocumentIndex._canonical_document_type("lease") == "lease"
    for legacy_type in LEGACY_FREEFORM_TYPES:
        assert VaultDocumentIndex._canonical_document_type(legacy_type) is None

    index = VaultDocumentIndex()
    assert index._prepare_update_value("document_type", "lease") == "lease"
    assert index._prepare_update_value("document_type", "") is None
    assert index._prepare_update_value("document_type", None) is None
    for legacy_type in LEGACY_FREEFORM_TYPES:
        with pytest.raises(ValueError, match="Unknown document_type"):
            index._prepare_update_value("document_type", legacy_type)


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_type", LEGACY_FREEFORM_TYPES)
async def test_vault_manifest_insert_lands_legacy_freeform_unclassified(tmp_path, monkeypatch, legacy_type):
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))

    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.vault_upload_service import VaultDocument, VaultDocumentIndex

    owner_user_id = "GUtest1234"
    vault_id = f"vault_legacy_{legacy_type}"
    index = VaultDocumentIndex()
    doc = VaultDocument(
        vault_id=vault_id,
        user_id=owner_user_id,
        filename=f"{legacy_type}.pdf",
        safe_filename=f"{vault_id}.pdf",
        sha256_hash=f"hash-{legacy_type}",
        file_size=10,
        mime_type="application/pdf",
        document_type=legacy_type,
        description=None,
        tags=[],
        storage_path=f"vault/{vault_id}.pdf",
        storage_provider="google_drive",
    )

    await index.add(doc, access_token=DEV_TOKEN)
    stored = await index.get(
        owner_user_id,
        vault_id,
        access_token=DEV_TOKEN,
        storage_provider="google_drive",
    )

    assert stored is not None
    assert stored.document_type is None
