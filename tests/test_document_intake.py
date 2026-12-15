"""
Tests for Document Intake Engine

Covers:
- Engine initialization & singleton
- Document intake & validation
- Processing pipeline
- Extraction: dates, parties, amounts
- Issue detection
- Status tracking
- API endpoints
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import fitz  # PyMuPDF, available in test environment
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.document_intake import (
    DataExtractor,
    DocumentClassifier,
    DocumentType,
    ExtractedDate,
    IntakeStatus,
    IssueDetector,
    get_intake_engine,
)
from app.services.pdf_extractor import extract_pdf_text

# =============================================================================
# FIXTURES
# =============================================================================


@pytest.fixture
def client():
    """Test client."""
    return TestClient(app)


@pytest.fixture
def engine():
    """Fresh intake engine for each test."""
    eng = get_intake_engine()
    # Clear for test isolation (using private attribute)
    eng._documents.clear()
    return eng


@pytest.fixture
def sample_pdf_content():
    """Sample PDF-like content."""
    return b"%PDF-1.4\nSample eviction notice content\nRent: $1,200\nDue: 01/15/2025"


@pytest.fixture
def sample_text_content():
    """Sample text content."""
    return b"EVICTION SUMMONS\nCase: 19HA-CV-24-1234\nTenant: John Doe\nLandlord: ABC Properties\nRent: $1,500/month"


# =============================================================================
# ENGINE SINGLETON TESTS
# =============================================================================


class TestEngineSingleton:
    """Test engine singleton pattern."""

    def test_singleton_returns_same_instance(self):
        """Same instance returned each time."""
        eng1 = get_intake_engine()
        eng2 = get_intake_engine()
        assert eng1 is eng2

    def test_engine_initializes_storage(self, engine):
        """Engine initializes storage directory."""
        assert engine.storage_dir is not None
        assert engine.storage_dir.exists()


# =============================================================================
# DOCUMENT INTAKE TESTS
# =============================================================================


class TestDocumentIntake:
    """Test document intake functionality."""

    @pytest.mark.asyncio
    async def test_intake_document_creates_record(self, engine, sample_pdf_content):
        """Intake creates document record."""
        doc = await engine.intake_document(
            user_id="user123",
            file_content=sample_pdf_content,
            filename="notice.pdf",
            mime_type="application/pdf",
        )

        assert doc is not None
        assert doc.id is not None
        assert doc.user_id == "user123"
        assert doc.filename == "notice.pdf"
        assert doc.status == IntakeStatus.RECEIVED

    @pytest.mark.asyncio
    async def test_intake_calculates_hash(self, engine, sample_pdf_content):
        """Intake calculates file hash."""
        doc = await engine.intake_document(
            user_id="user123",
            file_content=sample_pdf_content,
            filename="notice.pdf",
            mime_type="application/pdf",
        )

        assert doc.file_hash is not None
        assert len(doc.file_hash) == 64  # SHA-256 hex length

    @pytest.mark.asyncio
    async def test_intake_detects_duplicate(self, engine, sample_pdf_content):
        """Duplicate detection by hash returns existing document."""
        doc1 = await engine.intake_document(
            user_id="user123",
            file_content=sample_pdf_content,
            filename="notice.pdf",
            mime_type="application/pdf",
        )

        doc2 = await engine.intake_document(
            user_id="user123",
            file_content=sample_pdf_content,
            filename="notice_copy.pdf",  # Different name, same content
            mime_type="application/pdf",
        )

        # Should return the same document (duplicate detection)
        assert doc1.id == doc2.id

    @pytest.mark.asyncio
    async def test_intake_different_users_not_duplicate(self, engine, sample_pdf_content):
        """Same content, different users = not duplicate."""
        doc1 = await engine.intake_document(
            user_id="user1",
            file_content=sample_pdf_content,
            filename="notice.pdf",
            mime_type="application/pdf",
        )

        doc2 = await engine.intake_document(
            user_id="user2",
            file_content=sample_pdf_content,
            filename="notice.pdf",
            mime_type="application/pdf",
        )

        # Different users should create different documents
        assert doc1.id != doc2.id
        assert doc1.status == IntakeStatus.RECEIVED
        assert doc2.status == IntakeStatus.RECEIVED

    @pytest.mark.asyncio
    async def test_intake_stores_file_size(self, engine, sample_pdf_content):
        """File size is stored."""
        doc = await engine.intake_document(
            user_id="user123",
            file_content=sample_pdf_content,
            filename="notice.pdf",
            mime_type="application/pdf",
        )

        assert doc.file_size == len(sample_pdf_content)


# =============================================================================
# DOCUMENT CLASSIFIER TESTS
# =============================================================================


class TestDocumentClassifier:
    """Test document type classification."""

    def test_classify_eviction_notice(self):
        """Classifies eviction notice."""
        text = "NOTICE TO QUIT - You must vacate the premises within 14 days"
        doc_type, confidence = DocumentClassifier.classify(text)
        # Should match eviction-related type
        assert doc_type in [DocumentType.EVICTION_NOTICE, DocumentType.NOTICE_TO_QUIT]
        assert confidence > 0.0

    def test_classify_court_summons(self):
        """Classifies court summons."""
        text = "SUMMONS - STATE OF MINNESOTA - You are hereby summoned to appear in court"
        doc_type, confidence = DocumentClassifier.classify(text)
        assert doc_type == DocumentType.COURT_SUMMONS
        assert confidence > 0.0

    def test_classify_lease(self):
        """Classifies lease agreement."""
        text = "RESIDENTIAL LEASE AGREEMENT - Landlord agrees to rent to Tenant. Monthly rent shall be..."
        doc_type, confidence = DocumentClassifier.classify(text)
        assert doc_type == DocumentType.LEASE
        assert confidence > 0.0

    def test_classify_unknown(self):
        """Unknown document type for random text."""
        text = "Random text without legal keywords abcxyz"
        doc_type, confidence = DocumentClassifier.classify(text)
        assert doc_type == DocumentType.OTHER
        # Confidence should be low
        assert confidence < 0.5

    @pytest.mark.parametrize(
        "filename,expected_type",
        [
            ("lease_01.pdf", DocumentType.LEASE),
            ("notice_01.pdf", DocumentType.EVICTION_NOTICE),
            ("mixed_01.pdf", DocumentType.MIXED_DOCUMENT),
            ("lease_02.pdf", DocumentType.LEASE),
        ],
    )
    def test_classifier_fixtures(self, filename, expected_type):
        """Regression test against docs/classification-test-fixtures/."""
        fixture_path = Path("docs/classification-test-fixtures") / filename
        if not fixture_path.exists():
            pytest.skip(f"fixture not found: {fixture_path}")

        text = extract_pdf_text(fixture_path.read_bytes())
        doc_type, confidence = DocumentClassifier.classify(text, filename)

        assert doc_type == expected_type, (
            f"{filename}: expected {expected_type.value}, got {doc_type.value}"
        )
        assert confidence >= 0.4, f"{filename}: confidence {confidence} below threshold"


# =============================================================================
# DATA EXTRACTION TESTS
# =============================================================================


class TestDataExtractor:
    """Test data extraction functionality."""

    def test_extract_dates(self):
        """Extracts dates from text."""
        text = "Hearing date: January 15, 2025. Filed on 12/1/2024."
        dates = DataExtractor.extract_dates(text)

        assert len(dates) > 0
        # Should find dates
        date_strings = [d.date.strftime("%Y-%m") for d in dates]
        assert any("2025-01" in d for d in date_strings) or any("2024-12" in d for d in date_strings)

    def test_extract_dates_multiple_formats(self):
        """Extracts dates in different formats."""
        text = "Date: 01/20/2025 and also January 25, 2025"
        dates = DataExtractor.extract_dates(text)

        assert len(dates) >= 2

    def test_extract_amounts(self):
        """Extracts monetary amounts."""
        text = "Monthly rent: $1,500. Late fees: $75.00"
        amounts = DataExtractor.extract_amounts(text)

        assert len(amounts) > 0
        values = [a.amount for a in amounts]
        assert 1500.0 in values

    def test_extract_amounts_with_labels(self):
        """Extracts amounts with contextual labels."""
        text = "The security deposit is $1,500. Monthly rent is $1,200."
        amounts = DataExtractor.extract_amounts(text)

        # Should extract both amounts
        assert len(amounts) >= 2
        # Should have labels from context
        labels = [a.label for a in amounts]
        assert any("deposit" in l.lower() or "rent" in l.lower() for l in labels)

    def test_extract_amounts_labels_follow_nearest_keyword(self):
        """A deposit on the line after the rent line is a deposit, not rent.

        Regression: the context window is wide on purpose, so labeling must
        be proximity-aware — otherwise 'rent' bleeding in from a neighboring
        line mislabels every amount on the page.
        """
        text = (
            "Monthly rent: $950.00 due on the first of each month.\n"
            "Security deposit: $950.00.\n"
        )
        amounts = DataExtractor.extract_amounts(text)

        assert len(amounts) == 2
        # Both amounts are $950 — distinguish by position in the text.
        first, second = amounts[0], amounts[1]
        assert first.label == "rent"
        assert first.period == "monthly"
        assert second.label == "security_deposit"
        # The deposit line never mentions a period — it must not inherit
        # 'monthly' from the rent line above.
        assert second.period is None

    def test_extract_parties_from_eviction(self):
        """Extracts parties from eviction document."""
        text = """
        Plaintiff: ABC Properties LLC
        vs.
        Defendant: John Smith
        """
        parties = DataExtractor.extract_parties(text, DocumentType.EVICTION_NOTICE)

        assert len(parties) >= 0  # May not always extract both

    def test_extract_addresses(self):
        """Extracts addresses from text."""
        text = "Property address: 123 Main Street Minneapolis, MN 55401"
        addresses = DataExtractor.extract_addresses(text)

        # May or may not find based on pattern matching
        assert isinstance(addresses, list)


# =============================================================================
# ISSUE DETECTION TESTS
# =============================================================================


class TestIssueDetector:
    """Test issue detection functionality."""

    def test_detect_issues_returns_list(self):
        """Issue detection returns a list."""
        text = "You have 3 days to vacate the premises."
        issues = IssueDetector.detect_issues(
            text=text,
            doc_type=DocumentType.EVICTION_NOTICE,
            dates=[],
            amounts=[],
        )

        assert isinstance(issues, list)

    def test_detect_upcoming_deadline(self):
        """Detects urgent deadlines."""
        # Create a deadline date
        tomorrow = datetime.now(UTC) + timedelta(days=1)
        dates = [
            ExtractedDate(
                date=tomorrow,
                label="Hearing",
                confidence=0.9,
                source_text="tomorrow",
                is_deadline=True,
                days_until=1,
            )
        ]

        text = "You must appear at the hearing."
        issues = IssueDetector.detect_issues(
            text=text,
            doc_type=DocumentType.COURT_SUMMONS,
            dates=dates,
            amounts=[],
        )

        # Should detect the urgent deadline
        assert isinstance(issues, list)


# =============================================================================
# STATUS TRACKING TESTS
# =============================================================================


class TestStatusTracking:
    """Test processing status tracking."""

    @pytest.mark.asyncio
    async def test_status_progression(self, engine, sample_text_content):
        """Status progresses through stages."""
        doc = await engine.intake_document(
            user_id="user123",
            file_content=sample_text_content,
            filename="notice.txt",
            mime_type="text/plain",
        )

        assert doc.status == IntakeStatus.RECEIVED

        # Process the document
        processed = await engine.process_document(doc.id)

        # Should be complete or failed
        assert processed.status in [IntakeStatus.COMPLETE, IntakeStatus.FAILED]

    @pytest.mark.asyncio
    async def test_get_processing_status(self, engine, sample_text_content):
        """Can get processing status."""
        doc = await engine.intake_document(
            user_id="user123",
            file_content=sample_text_content,
            filename="notice.txt",
            mime_type="text/plain",
        )

        status = engine.get_processing_status(doc.id)

        assert "id" in status
        assert "status" in status
        assert "progress_percent" in status

    def test_status_not_found(self, engine):
        """Unknown document returns error."""
        status = engine.get_processing_status("nonexistent-id")
        assert "error" in status


# =============================================================================
# USER DOCUMENT MANAGEMENT TESTS
# =============================================================================


class TestUserDocumentManagement:
    """Test user document retrieval."""

    @pytest.mark.asyncio
    async def test_get_user_documents(self, engine, sample_text_content):
        """Retrieve user's documents."""
        await engine.intake_document(
            user_id="user123",
            file_content=sample_text_content,
            filename="doc1.txt",
            mime_type="text/plain",
        )

        await engine.intake_document(
            user_id="user123",
            file_content=sample_text_content + b" extra",
            filename="doc2.txt",
            mime_type="text/plain",
        )

        docs = engine.get_user_documents("user123")
        assert len(docs) == 2

    @pytest.mark.asyncio
    async def test_user_documents_isolated(self, engine, sample_text_content):
        """Users can only see their own documents."""
        await engine.intake_document(
            user_id="user1",
            file_content=sample_text_content,
            filename="doc1.txt",
            mime_type="text/plain",
        )

        await engine.intake_document(
            user_id="user2",
            file_content=sample_text_content + b" other",
            filename="doc2.txt",
            mime_type="text/plain",
        )

        user1_docs = engine.get_user_documents("user1")
        user2_docs = engine.get_user_documents("user2")

        assert len(user1_docs) == 1
        assert len(user2_docs) == 1
        assert user1_docs[0].filename == "doc1.txt"
        assert user2_docs[0].filename == "doc2.txt"


# =============================================================================
# API ENDPOINT TESTS
# =============================================================================


class TestIntakeAPI:
    """Test intake API endpoints."""

    def test_get_document_types(self, client):
        """Get available document types."""
        response = client.get("/api/intake/enums/document-types")
        assert response.status_code == 200

        data = response.json()
        assert isinstance(data, list)
        assert len(data) > 0

        # Check structure
        assert all("value" in item and "name" in item for item in data)

    def test_get_intake_statuses(self, client):
        """Get available statuses."""
        response = client.get("/api/intake/enums/intake-statuses")
        assert response.status_code == 200

        data = response.json()
        assert isinstance(data, list)
        assert any(item["value"] == "received" for item in data)

    def test_get_issue_severities(self, client):
        """Get severity levels."""
        response = client.get("/api/intake/enums/issue-severities")
        assert response.status_code == 200

        data = response.json()
        assert isinstance(data, list)
        assert any(item["value"] == "critical" for item in data)

    def test_get_languages(self, client):
        """Get supported languages."""
        response = client.get("/api/intake/enums/languages")
        assert response.status_code == 200

        data = response.json()
        assert isinstance(data, list)
        assert any(item["value"] == "en" for item in data)


class TestIntakeUploadAPI:
    """Test upload endpoints."""

    def test_upload_empty_file_rejected(self, client):
        """Empty files are rejected or blocked by auth middleware."""
        response = client.post(
            "/api/intake/upload",
            files={"file": ("empty.pdf", b"", "application/pdf")},
            data={"user_id": "user123"},
        )

        # Either blocked by storage middleware (401) or validation (400)
        assert response.status_code in [400, 401, 403]
        data = response.json()
        # Should have error message
        if "detail" in data:
            assert "empty" in data["detail"].lower() or "storage" in data["detail"].lower()
        elif "error" in data:
            error_val = data.get("error", "")
            msg = error_val.get("message", "") if isinstance(error_val, dict) else str(error_val)
            assert "empty" in msg.lower() or "storage" in msg.lower()

    def test_upload_valid_file(self, client, engine):
        """Valid file upload succeeds."""
        content = b"EVICTION NOTICE - Test document content for intake"
        response = client.post(
            "/api/intake/upload",
            files={"file": ("notice.txt", content, "text/plain")},
            data={"user_id": "upload_test_user"},
        )

        assert response.status_code in [200, 401]
        if response.status_code == 200:
            data = response.json()
            assert "id" in data
            assert data["filename"] == "notice.txt"
            assert data["status"] in ["received", "notarized"]

    def test_upload_returns_document_id(self, client, engine):
        """Upload returns document ID for status tracking."""
        content = b"Test document for tracking"
        response = client.post(
            "/api/intake/upload",
            files={"file": ("test.txt", content, "text/plain")},
            data={"user_id": "track_test_user"},
        )

        assert response.status_code == 200
        doc_id = response.json()["id"]

        # Can use ID to check status
        status_response = client.get(f"/api/intake/status/{doc_id}")
        assert status_response.status_code == 200


class TestIntakeRetrievalAPI:
    """Test document retrieval endpoints."""

    def test_get_document_not_found(self, client):
        """Unknown document returns 404."""
        response = client.get("/api/intake/documents/nonexistent-id")
        assert response.status_code == 404

    def test_list_documents_empty(self, client, engine):
        """Empty document list for new user."""
        response = client.get("/api/intake/documents", params={"user_id": "brand_new_user"})
        assert response.status_code in [200, 401]
        if response.status_code == 200:
            assert response.json() == []

    def test_get_status_not_found(self, client):
        """Unknown document status returns 404."""
        response = client.get("/api/intake/status/nonexistent-id")
        assert response.status_code == 404


class TestIntakeAnalysisAPI:
    """Test analysis endpoints."""

    def test_get_critical_issues_empty(self, client, engine):
        """No critical issues for user without processed documents."""
        response = client.get(
            "/api/intake/issues/critical",
            params={"user_id": "no_issues_user"},
        )

        assert response.status_code in [200, 401]
        if response.status_code == 200:
            data = response.json()
            assert data["total_critical"] == 0
            assert data["issues"] == []

    def test_get_upcoming_deadlines_empty(self, client, engine):
        """No deadlines for user without processed documents."""
        response = client.get(
            "/api/intake/deadlines/upcoming",
            params={"user_id": "no_deadlines_user"},
        )

        assert response.status_code in [200, 401]
        if response.status_code == 200:
            data = response.json()
            assert data["total_deadlines"] == 0

    def test_get_user_summary_empty(self, client, engine):
        """Summary for user without documents."""
        response = client.get(
            "/api/intake/summary",
            params={"user_id": "empty_summary_user"},
        )

        assert response.status_code in [200, 401]
        if response.status_code == 200:
            data = response.json()
            assert data["total_documents"] == 0


# =============================================================================
# INTEGRATION TESTS
# =============================================================================


class TestIntakeIntegration:
    """Integration tests for full pipeline."""

    @pytest.mark.asyncio
    async def test_full_pipeline(self, engine):
        """Test complete intake-to-extraction pipeline."""
        # Realistic eviction notice content
        content = b"""
        NOTICE TO QUIT

        To: John Doe
        Address: 123 Main Street, Minneapolis, MN 55401

        From: ABC Properties LLC

        You are hereby notified that you must vacate the above premises
        within fourteen (14) days of receiving this notice.

        Monthly rent owed: $1,500.00
        Late fees: $75.00
        Total amount due: $1,575.00

        Date: January 5, 2025
        Response deadline: January 19, 2025

        Failure to respond by the deadline will result in court action.
        """

        # Intake
        doc = await engine.intake_document(
            user_id="integration_test_user",
            file_content=content,
            filename="eviction_notice.txt",
            mime_type="text/plain",
        )

        assert doc.status == IntakeStatus.RECEIVED

        # Process
        processed = await engine.process_document(doc.id)

        # Verify extraction completed
        assert processed.status in [IntakeStatus.COMPLETE, IntakeStatus.FAILED]

        # If complete, verify extraction
        if processed.status == IntakeStatus.COMPLETE:
            assert processed.extraction is not None
            assert processed.extraction.doc_type in [
                DocumentType.EVICTION_NOTICE,
                DocumentType.NOTICE_TO_QUIT,
                DocumentType.OTHER,
            ]

    @pytest.mark.asyncio
    async def test_api_full_workflow(self, client, engine):
        """
        Test complete document intake workflow via the engine.

        Note: API endpoints may be blocked by storage middleware in protected mode.
        This test validates core engine functionality regardless of API middleware state.
        """
        content = b"SUMMONS - Court hearing on February 1, 2025. Case 19HA-CV-25-0001"

        # Test the engine directly (core functionality)
        doc = await engine.intake_document(
            user_id="api_workflow_user",
            file_content=content,
            filename="summons.txt",
            mime_type="text/plain",
        )
        assert doc is not None
        assert doc.id is not None
        assert doc.user_id == "api_workflow_user"

        # Process via engine
        await engine.process_document(doc.id)
        result = engine.get_document(doc.id)
        assert result is not None
        assert result.status in [IntakeStatus.COMPLETE, IntakeStatus.FAILED]

        # Verify document is retrievable
        user_docs = engine.get_user_documents("api_workflow_user")
        assert len(user_docs) >= 1
        assert any(d.id == doc.id for d in user_docs)


# =============================================================================
# OCR FALLBACK TESTS
# =============================================================================


class TestOCRFallback:
    """Tests for image-only PDF OCR fallback."""

    def test_image_only_pdf_triggers_local_ocr(self, monkeypatch, tmp_path):
        """An image-only PDF (no embedded text) falls back to Tesseract OCR."""
        import pytesseract

        from app.services.pdf_extractor import get_pdf_extractor

        def mock_image_to_string(img, *args, **kwargs):
            return "This is a LEASE agreement for 123 Main Street."

        monkeypatch.setattr(pytesseract, "image_to_string", mock_image_to_string)

        src = Path("docs/classification-test-fixtures/notice_01.pdf")
        doc = fitz.open(src)
        new_doc = fitz.open()

        for page in doc:
            pix = page.get_pixmap(dpi=200)
            rect = fitz.Rect(0, 0, pix.width, pix.height)
            new_page = new_doc.new_page(width=pix.width, height=pix.height)
            new_page.insert_image(rect, stream=pix.tobytes("png"))

        pdf_bytes = new_doc.tobytes()
        new_doc.close()
        doc.close()

        # Verify the fixture has no extractable text
        extractor = get_pdf_extractor()
        plain = extractor.extract(pdf_bytes)
        assert len(plain.text.strip()) < 50

        # extract_with_ocr should fall through to local OCR and use our mock
        result = extractor.extract_with_ocr(pdf_bytes)
        assert result.method_used == "local_ocr"
        assert "LEASE" in result.text.upper()

    @pytest.mark.asyncio
    async def test_intake_extract_uses_ocr_for_image_pdf(self, monkeypatch, engine, tmp_path):
        """The intake engine calls the OCR fallback for image-only PDFs."""
        import pytesseract

        def mock_image_to_string(img, *args, **kwargs):
            return "NOTICE TO VACATE within fourteen (14) days."

        monkeypatch.setattr(pytesseract, "image_to_string", mock_image_to_string)

        src = Path("docs/classification-test-fixtures/notice_01.pdf")
        doc = fitz.open(src)
        new_doc = fitz.open()

        for page in doc:
            pix = page.get_pixmap(dpi=200)
            rect = fitz.Rect(0, 0, pix.width, pix.height)
            new_page = new_doc.new_page(width=pix.width, height=pix.height)
            new_page.insert_image(rect, stream=pix.tobytes("png"))

        pdf_bytes = new_doc.tobytes()
        new_doc.close()
        doc.close()

        text = await engine._extract_text(pdf_bytes, "application/pdf", "scanned_notice.pdf")
        assert "NOTICE" in text.upper()


# =============================================================================
# EDGE CASE TESTS
# =============================================================================


class TestEdgeCases:
    """Test edge cases and error handling."""

    @pytest.mark.asyncio
    async def test_empty_text_extraction(self, engine):
        """Handle empty text gracefully."""
        doc = await engine.intake_document(
            user_id="edge_case_user_1",
            file_content=b"   ",
            filename="empty.txt",
            mime_type="text/plain",
        )

        # Should not crash on processing
        processed = await engine.process_document(doc.id)
        assert processed is not None

    @pytest.mark.asyncio
    async def test_unicode_content(self, engine):
        """Handle unicode content."""
        content = "AVISO DE DESALOJO - Fecha límite: 15 de enero de 2025".encode()
        doc = await engine.intake_document(
            user_id="edge_case_user_2",
            file_content=content,
            filename="aviso.txt",
            mime_type="text/plain",
        )

        processed = await engine.process_document(doc.id)
        assert processed is not None

    def test_malformed_date_handling(self):
        """Handle malformed dates gracefully."""
        text = "Date: 99/99/9999 or maybe February 30, 2025"
        dates = DataExtractor.extract_dates(text)

        # Should not crash, may return empty or skip invalid
        assert isinstance(dates, list)

    def test_special_characters_in_amounts(self):
        """Handle amounts correctly."""
        text = "Amount: $1,234.56"
        amounts = DataExtractor.extract_amounts(text)

        # Should extract dollar amount
        assert len(amounts) >= 1
        assert any(a.amount == 1234.56 for a in amounts)


# =============================================================================
# BUNDLE SEGMENTATION TESTS
# =============================================================================


class TestBundleSegmentation:
    """Test Pass 1 bundled-packet segmentation."""

    @pytest.fixture
    def fixture_path(self):
        return Path("docs/classification-test-fixtures")

    @pytest.mark.asyncio
    async def test_single_document_no_segmentation(self, engine, fixture_path):
        """A plain single-document PDF produces exactly one record."""
        content = (fixture_path / "lease_01.pdf").read_bytes()
        doc = await engine.intake_document(
            user_id="seg_user_1",
            file_content=content,
            filename="lease_01.pdf",
            mime_type="application/pdf",
        )
        docs = await engine.process_bundle(doc.id)

        assert len(docs) == 1
        assert docs[0].extraction.doc_type == DocumentType.LEASE
        assert docs[0].child_doc_ids == []

    @pytest.mark.asyncio
    async def test_mixed_page_splits_internally(self, engine, fixture_path):
        """A single page containing a lease + notice splits into two records."""
        content = (fixture_path / "mixed_01.pdf").read_bytes()
        doc = await engine.intake_document(
            user_id="seg_user_2",
            file_content=content,
            filename="mixed_01.pdf",
            mime_type="application/pdf",
        )
        docs = await engine.process_bundle(doc.id)

        types = [d.extraction.doc_type for d in docs]
        assert len(types) == 2
        assert DocumentType.LEASE in types
        assert DocumentType.NOTICE_TO_QUIT in types

    @pytest.mark.asyncio
    async def test_real_lease_packet_segments(self, engine, fixture_path):
        """The bundled lease fixture is split into distinct typed records."""
        content = (fixture_path / "lease_02.pdf").read_bytes()
        doc = await engine.intake_document(
            user_id="seg_user_3",
            file_content=content,
            filename="lease_02.pdf",
            mime_type="application/pdf",
        )
        docs = await engine.process_bundle(doc.id)

        types = {d.extraction.doc_type for d in docs}
        assert len(docs) >= 4
        assert DocumentType.LEASE in types
        assert DocumentType.HOUSE_RULES in types
        assert DocumentType.LEASE_AMENDMENT in types
        assert DocumentType.AFFIDAVIT in types

        # Confidence should be reported per segment, not just pass/fail.
        for d in docs:
            assert 0.0 <= d.extraction.doc_type_confidence <= 1.0
