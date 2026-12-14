"""Regression coverage for honest packet metadata from descriptive extraction overlays."""

from io import BytesIO
from typing import Any

from PyPDF2 import PdfReader

from app.modules.packet_builder.service import (
    _descriptive_extraction_lines,
    _render_summary_pdf,
)


def _canonical_payload() -> dict[str, Any]:
    return {
        "extraction_status": "complete",
        "document_type": "court_filing",
        "document_type_confidence": 0.95,
        "summary": "Court summons requiring response.",
        "dates": [{"date": "2026-01-20", "label": "court_hearing_date"}],
        "amounts": [{"amount": 950.0, "label": "rent", "currency": "USD", "period": "monthly"}],
        "parties": [{"name": "Tenant Example", "role": "defendant"}],
        "page_count": None,
        "word_count": 92,
        "text": "full document text",
        "extracted_at": "2026-12-13T00:00:00+00:00",
        "extraction_method": "documents_process_ephemeral",
    }


def _spec_with_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": "metadata-test",
        "created_at": "2026-12-13T00:00:00+00:00",
        "mode": "clean",
        "documents": [
            {
                "label": "doc_1",
                "filename": "summons.txt",
                "mime_type": "text/plain",
            }
        ],
        "document_overlays": [
            {
                "annotations": [],
                "legend": [],
                "metadata": [
                    {
                        "overlay_type": "document_extraction",
                        "payload": payload,
                    }
                ],
            }
        ],
    }


def _pdf_text(spec: dict[str, Any]) -> str:
    reader = PdfReader(BytesIO(_render_summary_pdf(spec)))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def test_descriptive_extraction_lines_use_canonical_fields():
    lines = dict(_descriptive_extraction_lines(_canonical_payload()))

    assert lines["Document type"] == "court filing"
    assert lines["In plain words"] == "Court summons requiring response."
    assert lines["Dates it mentions"] == "2026-01-20 - court hearing date"
    assert lines["Amounts it mentions"] == "rent: $950.00 (monthly)"
    assert lines["People and organizations named"] == "Tenant Example (defendant)"


def test_legacy_intelligence_keys_are_not_rendered_as_terms():
    payload = _canonical_payload() | {
        "key_terms": ["Unlawful Detainer", "Eviction"],
        "urgency_level": "critical",
        "law_references": [{"statute": "Minn. Stat. § 504B.321"}],
    }

    rendered = "\n".join(text for _, text in _descriptive_extraction_lines(payload))

    assert "Unlawful Detainer" not in rendered
    assert "Eviction" not in rendered
    assert "critical" not in rendered
    assert "504B" not in rendered


def test_descriptive_extraction_lines_ignore_intelligence_only_payloads():
    payload = {
        "key_terms": ["Unlawful Detainer"],
        "urgency_level": "critical",
        "law_references": [{"statute": "Minn. Stat. § 504B.321"}],
    }

    assert _descriptive_extraction_lines(payload) == []


def test_summary_pdf_renders_descriptive_extraction_without_blank_terms_line():
    text = _pdf_text(_spec_with_payload(_canonical_payload()))

    assert "Document type: court filing" in text
    assert "In plain words: Court summons requiring response." in text
    assert "Dates it mentions: 2026-01-20 - court hearing date" in text
    assert "Amounts it mentions: rent: $950.00 (monthly)" in text
    assert "People and organizations named: Tenant Example (defendant)" in text
    assert "Extracted terms:" not in text


def test_summary_pdf_omits_extraction_metadata_when_only_legacy_terms_exist():
    payload = {
        "key_terms": ["Unlawful Detainer"],
        "urgency_level": "critical",
    }

    text = _pdf_text(_spec_with_payload(payload))

    assert "Document type:" not in text
    assert "In plain words:" not in text
    assert "Dates it mentions:" not in text
    assert "Amounts it mentions:" not in text
    assert "People and organizations named:" not in text
    assert "Extracted terms:" not in text
    assert "Unlawful Detainer" not in text
