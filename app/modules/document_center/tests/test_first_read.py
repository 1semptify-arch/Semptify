"""Lane-one first-read tests (2026-12-10).

Covers the attack-and-plan PR-A requirements:
- the descriptive allow-list drops issues, recommendations, and legal fields;
- a second first-read call writes nothing (idempotency);
- extraction uses the pure byte-to-text path with no intake records and no
  DocumentPipelineIndex rows;
- the read is written to the vault as a DOCUMENT_EXTRACTION overlay payload.

Run: python -m pytest app/modules/document_center/tests/test_first_read.py -q
"""

import os

os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")

LEASE_TEXT = (
    "LEASE AGREEMENT\n\n"
    "This lease is entered into on January 15, 2026 between landlord "
    "John Smith and tenant Jane Doe for the property at 123 Main Street.\n"
    "Monthly rent: $950.00 due on the first of each month.\n"
    "Security deposit: $950.00.\n"
)


def test_allowlist_drops_legal_and_urgency_fields():
    """The descriptive payload contains no issue/recommendation/legal/urgency keys."""
    from app.modules.document_center.public import DESCRIPTIVE_ALLOWLIST, build_descriptive_payload

    payload = build_descriptive_payload(LEASE_TEXT, "lease.txt")

    # Every key is inside the allow-list — by construction, but assert it so a
    # future edit can't smuggle a field past the filter.
    assert set(payload.keys()) <= set(DESCRIPTIVE_ALLOWLIST)

    banned = {
        "issues",
        "recommended_action",
        "legal_basis",
        "legal_reference",
        "clauses",
        "key_points",
        "is_problematic",
        "issue_description",
        "related_laws",
    }
    assert not (banned & set(payload.keys()))

    # Dates carry no urgency framing
    for d in payload["dates"]:
        assert "days_until" not in d
        assert "is_deadline" not in d


def test_summary_has_no_urgency_copy():
    """generate_summary must be called with issues=[] so no CRITICAL copy appears."""
    from app.modules.document_center.public import build_descriptive_payload

    payload = build_descriptive_payload(LEASE_TEXT, "lease.txt")
    summary = payload["summary"]
    assert "CRITICAL" not in summary
    assert "immediate attention" not in summary
    assert "⚠" not in summary


def test_payload_is_descriptive_and_useful():
    """The read extracts the lease's type, dates, amounts, and parties."""
    from app.modules.document_center.public import build_descriptive_payload

    payload = build_descriptive_payload(LEASE_TEXT, "lease.txt")
    assert payload["extraction_status"] == "complete"
    assert payload["document_type"]
    assert payload["word_count"] > 0
    assert payload["text"] == LEASE_TEXT
    assert any("2026" in d["date"] for d in payload["dates"])
    assert any(a["amount"] == 950.0 for a in payload["amounts"])


def test_extraction_overlay_payload_finds_extraction_type():
    """extraction_overlay_payload picks the DOCUMENT_EXTRACTION overlay out of a list."""
    from types import SimpleNamespace

    from app.core.overlay_types import OverlayType
    from app.modules.document_center.public import extraction_overlay_payload

    extraction = SimpleNamespace(
        overlay_type=OverlayType.DOCUMENT_EXTRACTION,
        payload={"summary": "s"},
    )
    other = SimpleNamespace(
        overlay_type=OverlayType.VAULT_UPLOAD_MANIFEST,
        payload={"content_hash": "x"},
    )
    assert extraction_overlay_payload([other, extraction]) == {"summary": "s"}
    assert extraction_overlay_payload([other]) is None
    assert extraction_overlay_payload([]) is None
    assert extraction_overlay_payload(None) is None


def test_pure_extraction_text_path():
    """Pure byte-to-text extraction works without any engine instantiation."""
    import asyncio

    from app.services.document_intake import extract_text_from_bytes

    text = asyncio.run(extract_text_from_bytes(LEASE_TEXT.encode(), "text/plain", "lease.txt"))
    assert "LEASE AGREEMENT" in text
    assert "John Smith" in text


def test_first_read_routes_registered():
    """The first-read API routes and the read page route exist."""
    from app.modules.document_center.router import pages_router, router

    api_paths = [r.path for r in router.routes]
    assert "/document/{vault_id}/first-read" in api_paths
    assert "/document/{vault_id}/read" in api_paths

    page_paths = [r.path for r in pages_router.routes]
    assert "/dc/read/{vault_id}" in page_paths


def test_first_read_contract_registered():
    """The first_read FunctionGroupContract is registered."""
    import app.modules.document_center.register  # noqa: F401 — triggers registration
    from app.core.module_contracts import contract_registry

    contract = contract_registry.get("document_center", "first_read")
    assert contract is not None, "first_read contract must be registered"


def test_idempotency_guard_logic():
    """ensure_first_read returns existing overlay without starting extraction.

    Uses fakes for the vault service and overlay fetch — no DB, no cloud.
    """
    import asyncio
    from types import SimpleNamespace

    import app.modules.document_center.public as public

    doc = SimpleNamespace(
        vault_id="doc_test1",
        user_id="user1",
        safe_filename="doc_test1.txt",
        storage_provider="local",
    )

    class FakeVaultService:
        async def get_document(self, owner_user_id, vault_id, access_token=None, storage_provider=None):
            return doc if vault_id == "doc_test1" else None

    existing = {"extraction_status": "complete", "summary": "already here"}

    async def fake_fetch(doc_arg, user_id):
        from types import SimpleNamespace as SN

        from app.core.overlay_types import OverlayType

        return [SN(overlay_type=OverlayType.DOCUMENT_EXTRACTION, payload=existing)]

    orig_service = public.__dict__.get("_test_orig_service")
    import app.services.vault_upload_service as vus

    real_get = vus.get_vault_service
    real_fetch = public.fetch_vault_overlays
    vus.get_vault_service = lambda: FakeVaultService()
    # public.py imports get_vault_service lazily inside the function, so patch the source
    public.fetch_vault_overlays = fake_fetch
    try:
        result = asyncio.run(public.ensure_first_read("user1", "doc_test1"))
        assert result["status"] == "ready"
        assert result["read"] == existing
        # No task should have been started
        assert "doc_test1" not in public._IN_FLIGHT

        # Wrong user is denied
        denied = asyncio.run(public.ensure_first_read("intruder", "doc_test1"))
        assert denied["status"] == "error"
        assert denied["error"] == "access_denied"

        # Missing doc
        missing = asyncio.run(public.ensure_first_read("user1", "doc_nope"))
        assert missing["status"] == "error"
        assert missing["error"] == "document_not_found"
    finally:
        vus.get_vault_service = real_get
        public.fetch_vault_overlays = real_fetch
        _ = orig_service


def test_engine_methods_delegate_to_pure_functions():
    """The intake engine's extraction methods still work after the pure-function lift."""
    import asyncio

    from app.services.document_intake import DocumentIntakeEngine

    engine = DocumentIntakeEngine.__new__(DocumentIntakeEngine)  # no __init__ — no disk reads
    text = asyncio.run(engine._extract_text(LEASE_TEXT.encode(), "text/plain", "lease.txt"))
    assert "LEASE AGREEMENT" in text


def test_pure_extraction_docx_path():
    """DOCX bytes produce real text instead of the binary placeholder."""
    import asyncio
    import io

    from docx import Document

    from app.services.document_intake import extract_text_from_bytes

    document = Document()
    document.add_paragraph("LEASE AGREEMENT")
    document.add_paragraph("Monthly rent: $950.00 due on the first of each month.")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Landlord"
    table.cell(0, 1).text = "John Smith"
    buf = io.BytesIO()
    document.save(buf)

    text = asyncio.run(
        extract_text_from_bytes(
            buf.getvalue(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "lease.docx",
        )
    )
    assert "LEASE AGREEMENT" in text
    assert "Monthly rent" in text
    assert "John Smith" in text
    assert not text.startswith("[")


def test_pure_extraction_image_path_uses_local_ocr(monkeypatch):
    """Image bytes fall back to local Tesseract OCR when Azure is not configured."""
    import asyncio
    import io
    from types import SimpleNamespace

    import pytesseract
    from PIL import Image

    import app.core.config as config
    from app.services.document_intake import extract_text_from_bytes

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "white").save(buf, format="PNG")
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(azure_ai_key1=""))
    monkeypatch.setattr(pytesseract, "image_to_string", lambda image: LEASE_TEXT)

    text = asyncio.run(extract_text_from_bytes(buf.getvalue(), "image/png", "scan.png"))
    assert "LEASE AGREEMENT" in text
    assert "John Smith" in text
    assert not text.startswith("[")


def test_first_read_attempt_cap_is_terminal(monkeypatch):
    """Three failed extractions become terminal; no fourth download/extract cycle starts."""
    import asyncio
    from types import SimpleNamespace

    import app.modules.document_center.public as public
    import app.services.document_intake as intake
    import app.services.vault_upload_service as vus

    vault_id = "doc_cap_test"
    doc = SimpleNamespace(
        vault_id=vault_id,
        user_id="user1",
        filename="scan.png",
        safe_filename="scan.png",
        mime_type="image/png",
        storage_provider="local",
    )
    extract_calls = []

    class FakeVaultService:
        async def get_document(self, owner_user_id, requested_vault_id, access_token=None, storage_provider=None):
            return doc if requested_vault_id == vault_id else None

        async def get_document_content(self, owner_user_id, requested_vault_id, access_token=None):
            return b"image-bytes"

    async def fake_fetch(doc_arg, user_id):
        assert doc_arg is doc
        assert user_id == "user1"
        return [SimpleNamespace(overlay_type="vault_upload_manifest", payload={})]

    async def fake_token(user_id):
        assert user_id == "user1"
        return "dev-token"

    async def fake_extract(content, mime_type, filename):
        extract_calls.append((len(content), mime_type, filename))
        return "[Image: scan.png - OCR not available or failed]"

    monkeypatch.setattr(vus, "get_vault_service", lambda: FakeVaultService())
    monkeypatch.setattr(public, "fetch_vault_overlays", fake_fetch)
    monkeypatch.setattr(public, "_resolve_token", fake_token)
    monkeypatch.setattr(intake, "extract_text_from_bytes", fake_extract)
    public._IN_FLIGHT.pop(vault_id, None)
    public._EXTRACTION_ATTEMPTS.pop(vault_id, None)

    async def exercise():
        statuses = []
        for _ in range(public.MAX_EXTRACTION_ATTEMPTS):
            result = await public.ensure_first_read("user1", vault_id)
            statuses.append(result["status"])
            task = public._IN_FLIGHT.get(vault_id)
            if task is not None:
                await task
        terminal = await public.ensure_first_read("user1", vault_id)
        return statuses, terminal

    try:
        statuses, terminal = asyncio.run(exercise())
        assert statuses == ["pending"] * public.MAX_EXTRACTION_ATTEMPTS
        assert len(extract_calls) == public.MAX_EXTRACTION_ATTEMPTS
        assert terminal["status"] == "failed"
        assert terminal["attempts"] == public.MAX_EXTRACTION_ATTEMPTS
        assert terminal["max_attempts"] == public.MAX_EXTRACTION_ATTEMPTS
    finally:
        public._IN_FLIGHT.pop(vault_id, None)
        public._EXTRACTION_ATTEMPTS.pop(vault_id, None)


def test_read_page_missing_state_keeps_share_available():
    """The read-failure state is not a dead end: sharing the original stays visible."""
    from pathlib import Path

    template = Path("app/templates/pages/document_read.html").read_text(encoding="utf-8")
    assert "You can still share the original document with a helper below." in template
    assert 'data.status === "failed"' in template
    assert ".dr-zone[hidden]" in template

    missing_fn = template.split("function renderMissing(terminal)", 1)[1].split("\n  }", 1)[0]
    assert "show(els.shareZone)" in missing_fn
    assert "hide(els.retry)" in missing_fn


def test_share_timeout_reconnect_link_preserves_current_page_context():
    """Lane-one share expiry must route through reconnect with return_to, not the provider picker."""
    from pathlib import Path

    template = Path("app/templates/pages/document_read.html").read_text(encoding="utf-8")
    assert 'href=\"/storage/providers\"' not in template
    assert "navigation.get_reconnect_flow()|tojson" in template
    assert 'searchParams.set("return_to", window.location.pathname + window.location.search)' in template
    assert "showShareReconnect(body)" in template
    assert "backendRedirectUrl(body)" in template
