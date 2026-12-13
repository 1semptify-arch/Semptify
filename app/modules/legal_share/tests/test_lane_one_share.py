"""Lane-one PR-C/PR-D tests — document-first share behavior.

Service-level, in-memory vault — same pattern as test_legal_share.py.
Spec bullets covered (attack-and-plan 2026-12-10):
  - create without a case -> no case fields on the share
  - a second open within the throttle window makes no update_overlay call
  - document-first shares resolve through the same owner-scoped token path
  - reviewer write routes are off unless the MD2 flag is set
  - PR-D: legal_share is in the render_mvp allow-list (covers both routers)

Endpoint-level verification (201/403/410/calm page) is done live in the
browser pass — see the lane-one verification notes in the PR.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.user_context import StorageProvider, UserContext, UserRole
from app.core.utc import utc_now
from app.modules.legal_share import service
from tests.test_unified_overlay_manager import FakeStorageProvider


def _make_user(user_id: str, token: str) -> UserContext:
    return UserContext(
        user_id=user_id,
        provider=StorageProvider.GOOGLE_DRIVE,
        storage_user_id=f"drv_{user_id}",
        access_token=token,
        role=UserRole.USER,
    )


@pytest.fixture
def storages(monkeypatch):
    stores: dict[str, FakeStorageProvider] = {}

    def fake_get_provider(provider_value: str, access_token: str | None = None):
        _ = provider_value
        return stores.setdefault(access_token or "default", FakeStorageProvider())

    monkeypatch.setattr(service, "get_provider", fake_get_provider)
    return stores


@pytest.fixture
def owner_ctx(monkeypatch):
    contexts: dict[str, UserContext] = {}

    async def fake_build(user_id: str):
        return contexts.get(user_id) or _make_user(user_id, f"tok-{user_id}")

    monkeypatch.setattr(service, "build_context_for_user_id", fake_build)
    return contexts


async def _doc_first_share(user: UserContext, **overrides) -> SimpleNamespace:
    kwargs = {
        "case_id": None,
        "case_title": None,
        "reviewer_label": "Helper",
        "tenant_message": None,
        "documents": [{"id": "doc-001", "name": "lease.txt"}],
        "include_notes": False,
        "deadlines": [],
        "include_summary": False,
        "expires_at": utc_now() + timedelta(days=30),
    }
    kwargs.update(overrides)
    share = await service.create_share(user, **kwargs)
    assert share is not None
    return share


class TestDocumentFirstCreate:
    async def test_create_without_case_has_no_case_fields(self, storages, owner_ctx):
        user = _make_user("GUtest0001", "tok-GUtest0001")
        share = await _doc_first_share(user)
        assert share.case_id is None
        assert share.case_title is None
        assert share.include_notes is False
        assert share.include_summary is False
        assert share.documents[0]["id"] == "doc-001"

    async def test_document_first_token_resolves(self, storages, owner_ctx):
        user = _make_user("GUtest0002", "tok-GUtest0002")
        share = await _doc_first_share(user)
        resolved = await service.resolve_share(share.share_token)
        assert resolved is not None
        assert resolved.id == share.id


class TestAccessThrottle:
    async def test_second_open_within_window_makes_no_write(self, storages, owner_ctx, monkeypatch):
        user = _make_user("GUtest0003", "tok-GUtest0003")
        share = await _doc_first_share(user)

        writes = []
        real_manager = await service._get_manager(user)
        original_update = real_manager.update_overlay

        async def counting_update(*args, **kwargs):
            writes.append(1)
            return await original_update(*args, **kwargs)

        monkeypatch.setattr(real_manager, "update_overlay", counting_update)

        async def fake_manager_factory(u):
            return real_manager

        monkeypatch.setattr(service, "_get_manager", fake_manager_factory)

        await service.record_share_access(share.share_token)
        assert len(writes) == 1, "first access must be recorded"

        await service.record_share_access(share.share_token)
        await service.record_share_access(share.share_token)
        assert len(writes) == 1, "repeats inside the throttle window write nothing"

    async def test_open_after_window_writes_again(self, storages, owner_ctx, monkeypatch):
        user = _make_user("GUtest0004", "tok-GUtest0004")
        share = await _doc_first_share(user)

        real_manager = await service._get_manager(user)
        writes = []
        original_update = real_manager.update_overlay

        async def counting_update(*args, **kwargs):
            writes.append(1)
            return await original_update(*args, **kwargs)

        monkeypatch.setattr(real_manager, "update_overlay", counting_update)

        async def fake_manager_factory(u):
            return real_manager

        monkeypatch.setattr(service, "_get_manager", fake_manager_factory)

        await service.record_share_access(share.share_token)
        assert len(writes) == 1

        # age the recorded access beyond the throttle window
        overlays = await service._list_share_overlays(user)
        for o in overlays:
            if o.overlay_id == share.overlay_id:
                o.payload["accessed_at"] = (
                    utc_now() - timedelta(seconds=service.ACCESS_WRITE_THROTTLE_SECONDS + 60)
                ).isoformat()
                await real_manager.update_overlay(o.overlay_id, payload=o.payload)
        writes.clear()

        await service.record_share_access(share.share_token)
        assert len(writes) == 1, "access after the window must be recorded again"


class TestReviewerWriteFlag:
    def test_writes_off_by_default(self):
        from app.modules.legal_share import router as ls_router

        assert ls_router.REVIEWER_WRITES_ENABLED is False


class TestRenderMvpMount:
    def test_legal_share_in_mvp_allow_list(self):
        from app.core.product_manifest import get_mvp_allowed_modules

        assert "app.modules.legal_share.router" in get_mvp_allowed_modules()

    def test_both_manifest_entries_are_beta_or_better(self):
        from app.core.product_manifest import MANIFEST

        entries = [e for e in MANIFEST.all() if e.module_path == "app.modules.legal_share.router"]
        assert len(entries) == 2, "API router + pages router must both be registered"
        for e in entries:
            assert e.lifecycle != "dev_only", "lane-one mounts legal share for tenants"


# =============================================================================
# Reviewer bundle read boundary (task-dc33c691, 2026-12-13)
#
# The MD1 confirmed-read inclusion goes through document_center.read_summary —
# the canonical descriptive-only boundary. These tests prove end-to-end that a
# legacy overlay carrying urgency/law/action intelligence cannot reach the
# reviewer bundle, while the descriptive content a tenant confirmed still does.
# =============================================================================

# A legacy-shaped overlay payload: canonical descriptive keys mixed with the
# intelligence fields pre-descriptive-era writers (and the still-non-conforming
# /api/documents/process writer) stored at top level and inside entries.
LEGACY_READ_OVERLAY_PAYLOAD = {
    "extraction_status": "complete",
    "document_type": "lease",
    "document_type_confidence": 0.88,
    "summary": "A lease between John Smith and Jane Doe.",
    "dates": [
        {
            "date": "2026-01-15T00:00:00",
            "label": "lease start",
            "source_text": "January 15, 2026",
            "is_deadline": True,
            "days_until": 30,
        }
    ],
    "amounts": [{"amount": 950.0, "label": "rent", "currency": "USD", "period": "monthly", "confidence": 0.9}],
    "parties": [{"name": "John Smith", "role": "landlord", "phone": "555-1234", "email": "j@example.com"}],
    "page_count": 3,
    "word_count": 512,
    "text": "the full extracted text",
    "extracted_at": "2026-01-01T00:00:00+00:00",
    "extraction_method": "documents_process_ephemeral",
    # --- legacy intelligence keys that must never reach a reviewer ---
    "urgency_level": "critical",
    "urgency": {"level": "critical", "reason": "deadline in 3 days"},
    "law_references": ["Minn. Stat. 504B.161"],
    "key_terms": ["holdover"],
    "key_points": ["Pay rent or face eviction"],
    "issues": [{"title": "Illegal clause", "recommended_action": "Contest it", "legal_basis": "504B"}],
    "clauses": [{"clause_type": "late_fee", "legal_reference": "Minn. Stat. 504B", "is_problematic": True}],
    "insights": {"action_items": ["Call a lawyer today"], "legal_insights": ["Notice statute violated"]},
}

BANNED_REVIEWER_KEYS = {
    "urgency",
    "urgency_level",
    "law_references",
    "key_terms",
    "key_points",
    "issues",
    "clauses",
    "insights",
    "action_items",
    "legal_insights",
    "recommended_action",
    "legal_basis",
    "legal_reference",
    "is_deadline",
    "days_until",
    "is_problematic",
}


def _deep_key_hits(value, banned):
    hits = []
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in banned:
                hits.append(key)
            hits.extend(_deep_key_hits(nested, banned))
    elif isinstance(value, list):
        for item in value:
            hits.extend(_deep_key_hits(item, banned))
    return hits


def _install_legacy_read_overlay(monkeypatch, owner_user_id: str, confirmed: bool):
    """Wire the REAL document_center.read_summary to a fake vault holding a
    legacy-shaped extraction overlay. Only the storage seams are faked — the
    boundary itself runs for real."""
    from types import SimpleNamespace as SN

    import app.modules.document_center.public as dc_public
    import app.services.vault_upload_service as vus
    from app.core.overlay_types import OverlayType

    doc = SN(
        vault_id="doc-001",
        user_id=owner_user_id,
        filename="lease.txt",
        safe_filename="lease.txt",
        mime_type="text/plain",
        storage_provider="local",
        review_state_json='{"manual_status": "verified"}' if confirmed else "{}",
    )

    class FakeVaultService:
        def __init__(self):
            self.lookups = []

        async def get_document(self, lookup_owner, requested_vault_id, access_token=None, storage_provider=None):
            self.lookups.append((lookup_owner, requested_vault_id))
            return doc if requested_vault_id == "doc-001" else None

    async def fake_fetch(doc_arg, user_id):
        assert doc_arg is doc
        return [SN(overlay_type=OverlayType.DOCUMENT_EXTRACTION, payload=dict(LEGACY_READ_OVERLAY_PAYLOAD))]

    monkeypatch.setattr(vus, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(dc_public, "fetch_vault_overlays", fake_fetch)


class TestReviewerBundleDescriptiveReads:
    async def test_legacy_overlay_intelligence_never_reaches_reviewer_bundle(
        self, storages, owner_ctx, monkeypatch
    ):
        from types import SimpleNamespace as SN

        import app.modules.document_center.public as dc_public
        from app.modules.legal_share import router as ls_router

        user = _make_user("GUbundle01", "tok-GUbundle01")
        owner_ctx["GUbundle01"] = user
        share = await _doc_first_share(user)
        _install_legacy_read_overlay(monkeypatch, "GUbundle01", confirmed=True)

        request = SN(path_params={"token": share.share_token}, client=SN(host="testclient"))
        bundle = await ls_router.rs_bundle(share.share_token, request)

        assert "doc-001" in bundle["reads"], "a confirmed read must be included"
        read = bundle["reads"]["doc-001"]

        # The boundary held end-to-end: no urgency/law/action key anywhere in
        # the read the reviewer receives, however deep it was nested in the
        # stored legacy payload.
        assert set(read.keys()) <= set(dc_public.DESCRIPTIVE_ALLOWLIST)
        assert _deep_key_hits(read, BANNED_REVIEWER_KEYS) == []
        for entry in read.get("dates") or []:
            assert "is_deadline" not in entry
            assert "days_until" not in entry
        for party in read.get("parties") or []:
            assert set(party.keys()) <= {"name", "role"}

        # The bundle stays lean — the original document is already shared.
        assert "text" not in read

        # The descriptive content the tenant confirmed still reaches the helper.
        assert read["summary"] == "A lease between John Smith and Jane Doe."
        assert read["document_type"] == "lease"
        assert read["dates"][0]["date"] == "2026-01-15T00:00:00"
        assert read["amounts"][0]["amount"] == 950.0

    async def test_unconfirmed_legacy_read_is_never_shared(self, storages, owner_ctx, monkeypatch):
        """The MD1 gate is untouched: unconfirmed reads stay out of the bundle."""
        from types import SimpleNamespace as SN

        from app.modules.legal_share import router as ls_router

        user = _make_user("GUbundle02", "tok-GUbundle02")
        owner_ctx["GUbundle02"] = user
        share = await _doc_first_share(user)
        _install_legacy_read_overlay(monkeypatch, "GUbundle02", confirmed=False)

        request = SN(path_params={"token": share.share_token}, client=SN(host="testclient"))
        bundle = await ls_router.rs_bundle(share.share_token, request)

        assert bundle["reads"] == {}
