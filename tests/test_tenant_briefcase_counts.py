"""Regression tests for tenant-home count projections.

The briefcase is a read projection, not a store: document counts must come
from the tenant-owned vault manifest, and journal counts must come from the
canonical journal service. Ephemeral pipeline memory must never overwrite
either count.
"""

from types import SimpleNamespace

from app.core.tenant_briefcase import TenantBriefcase, _load_journal_summary, get_tenant_briefcase
from app.core.utc import utc_now
from app.modules.journal import service as journal_service
from app.services import document_pipeline, timeline_store, vault_upload_service
from app.services.vault_upload_service import VaultDocument

USER_ID = "GUowner123"


def _vault_document(
    vault_id: str,
    *,
    uploaded_at: str,
    document_type: str = "lease",
    file_size: int = 1024,
) -> VaultDocument:
    return VaultDocument(
        vault_id=vault_id,
        user_id=USER_ID,
        filename=f"{vault_id}.pdf",
        safe_filename=f"safe-{vault_id}.pdf",
        sha256_hash="a" * 64,
        file_size=file_size,
        mime_type="application/pdf",
        document_type=document_type,
        description=None,
        tags=[],
        storage_path=f"/documents/{vault_id}.pdf",
        storage_provider="local",
        uploaded_at=uploaded_at,
        verification_state="unverified",
    )


def _journal_overlay(
    entry_id: str,
    *,
    occurred_at: str,
    entry_type: str = "note",
    is_urgent: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        overlay_id=entry_id,
        payload={
            "entry_type": entry_type,
            "title": f"Title {entry_id}",
            "content": f"Content {entry_id}",
            "occurred_at": occurred_at,
            "is_urgent": is_urgent,
            "document_link": None,
        },
    )


async def test_briefcase_counts_read_vault_manifest_and_canonical_journal(monkeypatch):
    now_iso = utc_now().isoformat()
    old_iso = "2020-01-01T00:00:00+00:00"
    docs = [
        _vault_document("doc_new", uploaded_at=now_iso, document_type="lease", file_size=1024),
        _vault_document("doc_notice", uploaded_at=now_iso, document_type="eviction_notice", file_size=2048),
        _vault_document("doc_old", uploaded_at=old_iso, document_type="lease", file_size=4096),
    ]
    journal_entries = [
        _journal_overlay("jrn_new", occurred_at=now_iso, entry_type="incident", is_urgent=True),
        _journal_overlay("jrn_old", occurred_at=old_iso, entry_type="note"),
    ]

    class FakeVaultService:
        async def get_user_documents(self, user_id, *args, **kwargs):
            assert user_id == USER_ID
            return docs

    async def fake_list_entries_for_user_id(user_id, **kwargs):
        assert user_id == USER_ID
        assert kwargs["limit"] == 500
        return journal_entries, len(journal_entries)

    async def fake_list_events_for_user_id(user_id):
        assert user_id == USER_ID
        return []

    def broken_document_pipeline():
        raise AssertionError("ephemeral DocumentPipeline must not feed tenant-home counts")

    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(journal_service, "list_entries_for_user_id", fake_list_entries_for_user_id)
    monkeypatch.setattr(timeline_store, "list_events_for_user_id", fake_list_events_for_user_id)
    monkeypatch.setattr(document_pipeline, "get_document_pipeline", broken_document_pipeline)
    monkeypatch.setattr(TenantBriefcase, "update_freshness_indicators", lambda self: None)

    briefcase = await get_tenant_briefcase(USER_ID)

    assert briefcase.vault.total_documents == 3
    assert briefcase.vault.recent_documents == 2
    assert briefcase.vault.by_type == {"lease": 2, "eviction_notice": 1}
    assert [doc["id"] for doc in briefcase.vault.documents] == ["doc_new", "doc_notice", "doc_old"]

    assert briefcase.journal.total_entries == 2
    assert briefcase.journal.entries_this_month == 1
    assert briefcase.journal.urgent_entries == 1
    assert [entry.id for entry in briefcase.journal.recent_entries] == ["jrn_new", "jrn_old"]
    assert all(entry.entry_type != "document_upload" for entry in briefcase.journal.recent_entries)


async def test_journal_summary_uses_service_total_not_page_size(monkeypatch):
    entry = _journal_overlay("jrn_page_one", occurred_at=utc_now().isoformat())

    async def fake_list_entries_for_user_id(user_id, **kwargs):
        assert user_id == USER_ID
        return [entry], 7

    monkeypatch.setattr(journal_service, "list_entries_for_user_id", fake_list_entries_for_user_id)

    summary = await _load_journal_summary(USER_ID)

    assert summary.total_entries == 7
    assert len(summary.recent_entries) == 1
    assert summary.recent_entries[0].id == "jrn_page_one"
