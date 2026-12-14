"""Document Center smoke tests — Forge-compatible test suite.

Run via Forge UI: POST /dev/lab/app.modules.document_center.router/test
Run locally:     python -m pytest app/modules/document_center/tests/ -v

These tests validate module integrity without requiring a live server or DB.
All network/vault calls are intentionally excluded at this stage.
"""


def test_dc_module_imports():
    """DC module imports cleanly and exposes router."""
    from app.modules.document_center import router

    assert router is not None, "router must be exported from __init__.py"


def test_dc_router_is_fastapi_router():
    """DC router is an APIRouter instance."""
    from fastapi import APIRouter

    from app.modules.document_center.router import router

    assert isinstance(router, APIRouter), "router must be a FastAPI APIRouter"


def test_dc_router_prefix():
    """DC router routes are mounted at /api/dc via product_manifest prefix."""
    from app.modules.document_center.router import router

    # Prefix is applied by product_manifest at registration time, not on router itself
    # Verify routes have relative paths (no leading /api/dc)
    paths = [r.path for r in router.routes]
    assert all(not p.startswith("/api/dc") for p in paths), (
        f"Routes should not have /api/dc prefix (manifest adds it): {paths}"
    )
    assert "/list" in paths, f"Expected /list route, found: {paths}"


def test_dc_router_has_list_endpoint():
    """DC router exposes GET /list (manifest adds /api/dc prefix)."""
    from app.modules.document_center.router import router

    paths = [r.path for r in router.routes]
    assert "/list" in paths, f"Missing /list. Found: {paths}"


def test_dc_router_has_set_type_endpoint():
    """DC router exposes POST /api/dc/document/{vault_id}/type."""
    from app.modules.document_center.router import router

    paths = [r.path for r in router.routes]
    assert any(p.endswith("/type") for p in paths), f"Missing set_type endpoint in: {paths}"


def test_dc_allowed_types_non_empty():
    """ALLOWED_DOCUMENT_TYPES is defined and contains expected values."""
    from app.modules.document_center.router import ALLOWED_DOCUMENT_TYPES

    assert isinstance(ALLOWED_DOCUMENT_TYPES, frozenset)
    assert len(ALLOWED_DOCUMENT_TYPES) >= 5
    assert "lease" in ALLOWED_DOCUMENT_TYPES
    assert "notice_to_vacate" in ALLOWED_DOCUMENT_TYPES
    assert "court_summons" in ALLOWED_DOCUMENT_TYPES


def test_dc_contracts_registered():
    """DC FunctionGroupContracts are registered after importing register module."""
    import app.modules.document_center.register  # noqa: F401 — triggers registration
    from app.core.module_contracts import contract_registry

    dc_list = contract_registry.get("document_center", "dc_list")
    dc_set = contract_registry.get("document_center", "dc_set_type")
    assert dc_list is not None, "dc_list contract must be registered"
    assert dc_set is not None, "dc_set_type contract must be registered"


def test_dc_list_contract_outputs():
    """dc_list contract declares expected outputs."""
    import app.modules.document_center.register  # noqa: F401
    from app.core.module_contracts import contract_registry

    contract = contract_registry.get("document_center", "dc_list")
    assert "documents" in contract.outputs
    assert "total" in contract.outputs
    assert "pending_documents" in contract.outputs
    assert "processed_document_count" in contract.outputs


# ---------------------------------------------------------------------------
# Layer 1 — locked 4-state verification vocabulary (F1.2), ingest-gated list
# bucketing (F1.4), processed_document_count plumbing (F1.5)
# ---------------------------------------------------------------------------


def test_dc_verification_states_locked_vocabulary():
    """VERIFICATION_STATES is exactly the 4 states locked in the schema handoff."""
    from app.modules.document_center.router import VERIFICATION_STATES

    assert VERIFICATION_STATES == frozenset(
        {"unverified", "in_review", "verified", "mismatched"}
    )


def test_dc_normalize_verification_state_maps_legacy():
    """Legacy 'new'/'review' values normalize onto the locked vocabulary."""
    from app.modules.document_center.router import _normalize_verification_state

    assert _normalize_verification_state("new") == "unverified"
    assert _normalize_verification_state("review") == "in_review"
    assert _normalize_verification_state("verified") == "verified"
    assert _normalize_verification_state("mismatched") == "mismatched"
    assert _normalize_verification_state(None) is None
    assert _normalize_verification_state("bogus") == "bogus"


def test_dc_verification_status_for_doc_emits_locked_names():
    """Manual state, vault.db state, and legacy fallback emit locked names."""
    import json
    from unittest.mock import MagicMock

    from app.modules.document_center.router import _verification_status_for_doc

    doc = MagicMock()
    doc.review_state_json = json.dumps({"manual_status": "review"})
    doc.verification_state = "verified"
    doc.registry_id = "SEM-2026-000001-ABCD"
    doc.processed = True
    assert _verification_status_for_doc(doc) == "in_review"

    doc.review_state_json = json.dumps({"manual_status": "new"})
    assert _verification_status_for_doc(doc) == "unverified"

    doc.review_state_json = "{}"
    assert _verification_status_for_doc(doc) == "verified"

    doc.verification_state = "mismatched"
    assert _verification_status_for_doc(doc) == "mismatched"

    doc.verification_state = "unverified"
    assert _verification_status_for_doc(doc) == "unverified"

    doc.verification_state = "bogus"
    assert _verification_status_for_doc(doc) == "in_review"

    doc.verification_state = None
    assert _verification_status_for_doc(doc) == "in_review"

    doc.processed = False
    assert _verification_status_for_doc(doc) == "unverified"


def _mock_doc(
    vault_id,
    review_state_json="{}",
    registry_id=None,
    processed=False,
    verification_state="unverified",
):
    from unittest.mock import MagicMock

    doc = MagicMock()
    doc.vault_id = vault_id
    doc.filename = f"{vault_id}.pdf"
    doc.uploaded_at = "2026-09-20T00:00:00"
    doc.document_type = "lease"
    doc.review_state_json = review_state_json
    doc.registry_id = registry_id
    doc.processed = processed
    doc.verification_state = verification_state
    return doc


def test_dc_list_item_prefers_vault_db_state():
    """F1.4: the vault.db verification_state column is canonical for the rail."""
    from app.modules.document_center.router import _list_item_for_doc

    doc = _mock_doc("v1", registry_id="SEM-1", verification_state="in_review")
    item = _list_item_for_doc(doc)
    assert item["verification_state"] == "in_review"
    assert item["id"] == "v1"


def test_dc_list_item_manual_status_beats_vault_state():
    """The tenant's explicit manual status wins over the vault.db column."""
    import json

    from app.modules.document_center.router import _list_item_for_doc

    doc = _mock_doc(
        "v1",
        review_state_json=json.dumps({"manual_status": "verified"}),
        verification_state="unverified",
    )
    item = _list_item_for_doc(doc)
    assert item["verification_state"] == "verified"


def test_dc_list_item_certification_does_not_verify_document():
    """A certified upload is still pending until its content is reviewed."""
    from app.modules.document_center.router import _list_item_for_doc

    doc = _mock_doc("v9", registry_id="SEM-9", processed=True, verification_state="unverified")
    item = _list_item_for_doc(doc)
    assert item["verification_state"] == "unverified"


def test_dc_list_item_processed_fallback_when_state_missing():
    """Only a missing/invalid vault.db state uses the legacy processed fallback."""
    from app.modules.document_center.router import _list_item_for_doc

    doc = _mock_doc("v2", registry_id="SEM-2", processed=True, verification_state=None)
    item = _list_item_for_doc(doc)
    assert item["verification_state"] == "in_review"

    doc2 = _mock_doc("v3", verification_state=None)
    item2 = _list_item_for_doc(doc2)
    assert item2["verification_state"] == "unverified"


def test_dc_list_item_shape_from_vault_manifest_doc():
    """A vault.db manifest document renders the current rail-item shape."""
    from app.modules.document_center.router import _list_item_for_doc

    doc = _mock_doc("v5", verification_state="verified")
    item = _list_item_for_doc(doc)
    assert item == {
        "id": "v5",
        "filename": "v5.pdf",
        "uploaded_at": "2026-09-20T00:00:00",
        "document_type": "lease",
        "overlay_count": None,
        "verification_state": "verified",
    }


def test_dc_list_endpoint_buckets_vault_db_states(monkeypatch):
    """GET /list uses vault.db state directly for the filed and pending lanes."""
    import asyncio
    import importlib
    import json

    from starlette.requests import Request

    dc_router = importlib.import_module("app.modules.document_center.router")
    vault_upload_service = importlib.import_module("app.services.vault_upload_service")
    docs = [
        _mock_doc("v-filed", verification_state="verified"),
        _mock_doc("v-pending", registry_id="SEM-9", processed=True, verification_state="unverified"),
    ]

    class FakeVaultService:
        async def get_user_documents(self, user_id):
            assert user_id == "user1"
            return docs

        async def get_processed_count(self, user_id):
            assert user_id == "user1"
            return 7

    monkeypatch.setattr(dc_router, "_auth", lambda request: "user1")
    monkeypatch.setattr(vault_upload_service, "get_vault_service", lambda: FakeVaultService())
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/list",
        "headers": [],
        "query_string": b"",
        "server": ("testserver", 80),
        "scheme": "http",
    }

    response = asyncio.run(dc_router.dc_list_documents(Request(scope)))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert [item["id"] for item in payload["documents"]] == ["v-filed"]
    assert [item["id"] for item in payload["pending_documents"]] == ["v-pending"]
    assert payload["processed_document_count"] == 7
    assert payload["total"] == 2


def test_dc_router_has_overlays_endpoint():
    """DC router exposes GET /api/dc/document/{vault_id}/overlays."""
    from app.modules.document_center.router import router

    paths = [r.path for r in router.routes]
    assert any("{vault_id}" in p and p.endswith("/overlays") for p in paths), f"Missing overlays endpoint in: {paths}"


def test_dc_overlays_contract_registered():
    """dc_overlays contract is registered with correct I/O."""
    import app.modules.document_center.register  # noqa: F401
    from app.core.module_contracts import contract_registry

    contract = contract_registry.get("document_center", "dc_overlays")
    assert contract is not None, "dc_overlays contract must be registered"
    assert "vault_id" in contract.inputs
    assert "overlays" in contract.outputs
    assert "overall_pct" in contract.outputs


def test_dc_build_overlay_progress_no_real_overlays():
    """_build_overlay_progress returns honest pipeline status when no real overlays."""
    from unittest.mock import MagicMock

    from app.modules.document_center.router import _build_overlay_progress

    doc = MagicMock()
    doc.vault_id = "test-vault-id"
    doc.registry_id = None
    doc.document_type = None
    doc.processed = False
    doc.integrity_status = "unverified"

    result = _build_overlay_progress(doc, real_overlays=None)
    assert result["status"] == "pending"
    assert result["has_data"] is False
    assert result["overlays"] == []
    assert result["overlay_count"] == 0
    assert result["overlay_source"] == "pipeline"


def test_dc_build_overlay_progress_empty_real_overlays():
    """_build_overlay_progress returns honest pipeline status when real_overlays is empty list."""
    from unittest.mock import MagicMock

    from app.modules.document_center.router import _build_overlay_progress

    doc = MagicMock()
    doc.vault_id = "test-vault-id"
    doc.registry_id = "SEM-2026-000001-ABCD"
    doc.document_type = "lease"
    doc.processed = True
    doc.integrity_status = "verified"

    result = _build_overlay_progress(doc, real_overlays=[])
    assert result["status"] == "pending"
    assert result["has_data"] is False


def test_dc_router_has_view_endpoint():
    """DC router exposes GET /api/dc/document/{vault_id}/view."""
    from app.modules.document_center.router import router

    paths = [r.path for r in router.routes]
    assert any("{vault_id}" in p and p.endswith("/view") for p in paths), f"Missing view endpoint in: {paths}"


def test_dc_view_contract_registered():
    """dc_view contract is registered."""
    import app.modules.document_center.register  # noqa: F401
    from app.core.module_contracts import contract_registry

    contract = contract_registry.get("document_center", "dc_view")
    assert contract is not None, "dc_view contract must be registered"
    assert "vault_id" in contract.inputs
    assert "file_bytes" in contract.outputs


def test_dc_set_type_contract_inputs():
    """dc_set_type contract declares required inputs."""
    import app.modules.document_center.register  # noqa: F401
    from app.core.module_contracts import contract_registry

    contract = contract_registry.get("document_center", "dc_set_type")
    assert "doc_id" in contract.inputs
    assert "document_type" in contract.inputs
    assert "user_id" in contract.inputs


def test_dc_set_type_route_uses_vault_id_param():
    """POST /document/{vault_id}/type route uses vault_id path param."""
    from app.modules.document_center.router import router

    for route in router.routes:
        if route.path.endswith("/type") and route.methods and "POST" in route.methods:
            import inspect

            sig = inspect.signature(route.endpoint)
            assert "vault_id" in sig.parameters, f"Expected vault_id param, got: {list(sig.parameters)}"
            return
    raise AssertionError("POST /type route not found")


def test_dc_allowed_types_excludes_generic():
    """ALLOWED_DOCUMENT_TYPES does not accept the generic 'document' catch-all."""
    from app.modules.document_center.router import ALLOWED_DOCUMENT_TYPES

    assert "document" not in ALLOWED_DOCUMENT_TYPES


def test_dc_router_has_unlocks_endpoint():
    """DC router exposes GET /unlocks (manifest adds /api/dc prefix)."""
    from app.modules.document_center.router import router

    paths = [r.path for r in router.routes]
    assert "/unlocks" in paths, f"Missing /unlocks. Found: {paths}"


def test_dc_unlocks_contract_registered():
    """dc_unlocks contract is registered with correct I/O."""
    import app.modules.document_center.register  # noqa: F401
    from app.core.module_contracts import contract_registry

    contract = contract_registry.get("document_center", "dc_unlocks")
    assert contract is not None, "dc_unlocks contract missing"
    assert "user_id" in contract.inputs
    assert "unlocks" in contract.outputs
    assert "doc_count" in contract.outputs


def test_dc_compute_unlocks_empty():
    """_compute_unlocks with no docs returns all locked."""
    from app.modules.document_center.router import _compute_unlocks

    result = _compute_unlocks([])
    assert len(result) == 4
    assert all(not r["unlocked"] for r in result)
    assert all("0/" in r["progress"] for r in result)


def test_dc_compute_unlocks_fully_processed():
    """_compute_unlocks unlocks all features for certified, typed, processed docs."""
    from unittest.mock import MagicMock

    from app.modules.document_center.router import _compute_unlocks

    def make_doc(**kwargs):
        doc = MagicMock()
        doc.registry_id = "SEM-2026-000001-ABCD"
        doc.document_type = "lease"
        doc.processed = True
        for k, v in kwargs.items():
            setattr(doc, k, v)
        return doc

    # 3 fully-processed docs should unlock all features
    docs = [make_doc() for _ in range(3)]
    result = _compute_unlocks(docs)
    by_name = {r["name"]: r for r in result}

    assert by_name["Timeline"]["unlocked"] is True
    assert by_name["Journal"]["unlocked"] is True
    assert by_name["Case Builder"]["unlocked"] is True


def test_dc_compute_unlocks_partial():
    """_compute_unlocks correctly reports partial progress."""
    from unittest.mock import MagicMock

    from app.modules.document_center.router import _compute_unlocks

    doc = MagicMock()
    doc.registry_id = None
    doc.document_type = "lease"
    doc.processed = True

    result = _compute_unlocks([doc])
    by_name = {r["name"]: r for r in result}

    # Journal needs 2 docs; we have 1 — locked
    assert by_name["Journal"]["unlocked"] is False
    assert "1/2" in by_name["Journal"]["progress"]

    # Timeline needs 1 typed doc — unlocked
    assert by_name["Timeline"]["unlocked"] is True
