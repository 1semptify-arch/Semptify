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
