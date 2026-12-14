"""Regression tests for task-a82f4a52: deleting a vault document DB row must
invalidate the VaultDocumentIndex process-local memory cache so metadata
endpoints stop returning the deleted document without a process restart.
"""

import importlib

import pytest

from app.core.utc import utc_now
from app.services.vault_upload_service import VaultDocument, VaultDocumentIndex, get_vault_service


def _make_doc(vault_id: str, user_id: str) -> VaultDocument:
    return VaultDocument(
        vault_id=vault_id,
        user_id=user_id,
        filename="lease.pdf",
        safe_filename=f"{vault_id}.pdf",
        sha256_hash="abc123",
        file_size=10,
        mime_type="application/pdf",
        document_type="lease",
        description=None,
        tags=[],
        storage_path=f"vault/documents/{vault_id}.pdf",
        storage_provider="local",
        certificate_id="cert-1",
        uploaded_at=utc_now().isoformat(),
    )


@pytest.mark.anyio
async def test_get_drops_cache_entry_when_db_row_is_gone(tmp_path):
    """A cached document must stop being served once its DB row is deleted
    out-of-band — the vault router deletes rows directly without telling the
    index, and other processes' deletions can never reach this cache."""
    index = VaultDocumentIndex(data_dir=str(tmp_path / "vault_index"))
    doc = _make_doc("doc-cache-unit-1", "GUowner123")
    await index.add(doc)

    # Prime the memory cache.
    cached = await index.get(doc.vault_id)
    assert cached is not None
    assert doc.vault_id in index._documents

    # Simulate the router's deletion path: the row disappears from the DB
    # without the index being told.
    from sqlalchemy import select

    from app.core.database import get_db_session
    from app.models.models import VaultIndexDB

    async with get_db_session() as session:
        result = await session.execute(select(VaultIndexDB).where(VaultIndexDB.vault_id == doc.vault_id))
        row = result.scalar_one()
        await session.delete(row)
        await session.commit()

    assert await index.get(doc.vault_id) is None
    assert doc.vault_id not in index._documents


@pytest.mark.anyio
async def test_cache_eviction_survives_legacy_backup_failure(tmp_path, monkeypatch):
    """Evicting the memory cache must not fail when the redundant disk backup
    cannot be written. The router invalidates post-commit, so a backup I/O
    error must never turn a successful deletion into a 500."""
    index = VaultDocumentIndex(data_dir=str(tmp_path / "vault_index"))
    doc = _make_doc("doc-cache-unit-2", "GUowner123")
    await index.add(doc)

    def broken_save():
        raise OSError("disk full")

    monkeypatch.setattr(index, "_legacy_save", broken_save)

    assert index.delete(doc.vault_id) is True
    assert doc.vault_id not in index._documents
    assert doc.vault_id not in index._loaded_from_db


@pytest.mark.anyio
async def test_delete_endpoint_invalidates_vault_index_cache(
    authenticated_client, mock_storage_provider, tmp_path, monkeypatch
):
    """End-to-end done_means: DELETE /api/vault/{id} evicts the memory cache
    and metadata GETs stop returning the document without process restart."""
    service = get_vault_service()
    monkeypatch.setattr(service, "index", VaultDocumentIndex(data_dir=str(tmp_path / "vault_index")))
    # app.modules.vault.__init__ does `from .router import router`, so the
    # package attribute `router` is the APIRouter instance, not the module —
    # resolve the module through importlib to patch the import-namespace symbol.
    vault_router_module = importlib.import_module("app.modules.vault.router")
    monkeypatch.setattr(vault_router_module, "get_provider", lambda *args, **kwargs: mock_storage_provider)

    doc = _make_doc("doc-cache-e2e-1", "GUowner123")
    await service.index.add(doc)

    # Prime the cache through the real metadata endpoint.
    meta = await authenticated_client.get(f"/api/vault/document/{doc.vault_id}")
    assert meta.status_code == 200, meta.text
    assert doc.vault_id in service.index._documents

    delete = await authenticated_client.delete(f"/api/vault/{doc.vault_id}")
    assert delete.status_code == 204, delete.text

    # Cache must be evicted immediately after the row deletion commits...
    assert doc.vault_id not in service.index._documents

    # ...and metadata must 404 without a process restart.
    gone = await authenticated_client.get(f"/api/vault/document/{doc.vault_id}")
    assert gone.status_code == 404
