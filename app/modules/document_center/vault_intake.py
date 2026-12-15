"""Vault-first Pass 1 intake processing for Document Center.

This is the production replacement for the legacy disk-backed intake pipeline:
bytes are analyzed only while already in memory, the original document remains
in the tenant's vault, and the durable extraction result is written back as
vault overlays. No ``data/intake`` working copy, no ``documents.json`` record,
and no ``DocumentPipelineIndex`` row is created here.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.modules.document_center.public import build_descriptive_payload
from app.services.document_intake import (
    DocumentAnalyzer,
    DocumentBytesAnalysis,
    ExtractionResult,
    analyze_document_bytes,
)


class VaultIntakeExtractionError(ValueError):
    """Raised when bytes cannot yield usable text for Pass 1 analysis."""


@dataclass
class VaultIntakeAnalysis:
    """In-memory analysis plus the descriptive overlay payload."""

    byte_analysis: DocumentBytesAnalysis
    extraction: ExtractionResult
    descriptive_payload: dict
    segments: list[dict]


def _unusable_extraction_text(text: str) -> bool:
    """True for the extractor's bracketed placeholder/failure strings."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    placeholder_prefixes = ("[PDF:", "[PDF document:", "[Word document:", "[Image:", "[Binary document:")
    return stripped.startswith(placeholder_prefixes) and stripped.endswith("]")


async def analyze_vault_intake_bytes(content: bytes, mime_type: str, filename: str) -> VaultIntakeAnalysis:
    """Analyze uploaded/vaulted bytes without persisting them server-side.

    The detailed issue list is intentionally ephemeral: current production UI
    consumes only the count, while the durable DOCUMENT_EXTRACTION overlay is
    descriptive-only so it remains compatible with the lane-one first-read
    boundary. If issue details need persistence later, that requires a separate
    vault-overlay design rather than resurrecting server-disk intake records.
    """
    byte_analysis = await analyze_document_bytes(content, mime_type, filename)
    primary = byte_analysis.primary
    if primary is None or _unusable_extraction_text(byte_analysis.full_text):
        raise VaultIntakeExtractionError("text extraction unavailable")

    payload = build_descriptive_payload(byte_analysis.full_text, filename)
    payload["document_type"] = primary.doc_type.value
    payload["document_type_confidence"] = round(float(primary.doc_type_confidence or 0.0), 3)
    payload["summary"] = DocumentAnalyzer.generate_summary(byte_analysis.full_text, primary.doc_type, [])
    payload["parties"] = [
        {"name": party.name, "role": party.role}
        for party in (primary.parties or [])
        if getattr(party, "name", None)
    ]
    payload["page_count"] = byte_analysis.page_count
    payload["extraction_method"] = "vault_intake_pass1"

    segments = [
        {
            "segment_index": index,
            "doc_type": extraction.doc_type.value,
            "confidence": round(float(extraction.doc_type_confidence or 0.0), 2),
            "word_count": extraction.word_count,
        }
        for index, extraction in enumerate(byte_analysis.extractions)
    ]

    return VaultIntakeAnalysis(
        byte_analysis=byte_analysis,
        extraction=primary,
        descriptive_payload=payload,
        segments=segments,
    )


def extraction_count_payload(extraction: ExtractionResult) -> dict:
    """Response-count payload matching the legacy upload contract."""
    return {
        "dates": len(extraction.dates) if extraction.dates else 0,
        "parties": len(extraction.parties) if extraction.parties else 0,
        "amounts": len(extraction.amounts) if extraction.amounts else 0,
        "summary": extraction.summary[:200] if extraction.summary else "",
    }


def extraction_party_payloads(extraction: ExtractionResult) -> list[dict]:
    """Structured party entries for the PARTY_EXTRACTION vault overlay."""
    return [party.to_dict() for party in extraction.parties or []]
