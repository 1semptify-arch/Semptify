"""Regression coverage for ADR-0005 packet legend language."""

from io import BytesIO
from typing import Any

from PyPDF2 import PdfReader

from app.modules.packet_builder.service import (
    _DEFAULT_LEGEND,
    _packet_legend,
    _render_summary_pdf,
)

_BANNED_PRE_COURT_TERMS = ("evidence", "proof", "prove", "proven")


def _spec(document_overlays: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "name": "legend-language-test",
        "created_at": "2026-12-13T00:00:00+00:00",
        "mode": "clean",
        "documents": [
            {
                "label": "doc_1",
                "filename": "notice.txt",
                "mime_type": "text/plain",
            }
        ],
        "document_overlays": document_overlays
        if document_overlays is not None
        else [{"annotations": [], "metadata": [], "legend": []}],
    }


def _pdf_text(spec: dict[str, Any]) -> str:
    reader = PdfReader(BytesIO(_render_summary_pdf(spec)))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def test_default_yellow_legend_uses_precourt_plain_language():
    meaning = _DEFAULT_LEGEND["yellow"]

    assert meaning == "Key detail"
    for banned in _BANNED_PRE_COURT_TERMS:
        assert banned not in meaning.lower()


def test_summary_pdf_default_legend_uses_precourt_plain_language():
    text = _pdf_text(_spec())

    assert "Color legend" in text
    assert "yellow" in text
    assert "Key detail" in text
    assert "Key evidence" not in text
    for banned in _BANNED_PRE_COURT_TERMS:
        assert banned not in text.lower()


def test_summary_pdf_preserves_custom_legend_meanings():
    spec = _spec(
        [
            {
                "annotations": [],
                "metadata": [],
                "legend": [
                    {
                        "overlay_type": "document_key",
                        "payload": {"colors": {"yellow": "Landlord promise"}},
                    }
                ],
            }
        ]
    )

    legend = _packet_legend(spec)
    text = _pdf_text(spec)

    assert legend["doc_1"]["is_default"] is False
    assert legend["doc_1"]["colors"]["yellow"] == "Landlord promise"
    assert "Landlord promise" in text
    assert "Key detail" not in text
