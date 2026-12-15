"""
Semptify 5.0 - Shared Test Fixtures
Provides reusable fixtures for authentication, database, and mocking.
"""

import os
from collections.abc import AsyncGenerator
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

# Configure test environment BEFORE importing app
os.environ["SECURITY_MODE"] = "open"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_semptify.db"
os.environ["TESTING"] = "true"
os.environ["INVITE_CODES"] = "TEST-INVITE-CODE"
os.environ["ADMIN_PIN"] = "TEST-PIN"
# Tests exercise every tier (research, dev, admin, etc.); set development so all
# product tiers are registered by app/main.py.
os.environ["SEMPTIFY_ENV"] = "development"
# local_dev disables the embedding model; retrieval/explanation tests need the
# real all-MiniLM-L6-v2 path, so opt into the semantic variant of local_dev
# (everything else stays minimal — no brain/positronic extras).
os.environ["LOAD_PROFILE"] = "local_dev_semantic"

from app.core.config import get_settings  # noqa: E402
from app.core.cookie_auth import sign_user_id  # noqa: E402
from app.core.database import close_db  # noqa: E402
from app.core.oauth_token_manager import OAuthToken, token_manager  # noqa: E402
from app.main import app  # noqa: E402

# =============================================================================
# Core Fixtures
# =============================================================================


@pytest.fixture
def anyio_backend():
    """Use asyncio for async tests."""
    return "asyncio"


@pytest.fixture(autouse=True)
def _stub_tsa_timestamping(monkeypatch):
    """Keep certification tests off the live freetsa.org network path.

    Upload certification would otherwise make a real RFC 3161 request per
    upload (10s timeout, plus fallback latency) — crew memory 2026-12-12.
    The stub returns the HMAC-fallback shape instantly; TSA's own behavior
    is not under test anywhere in this suite.
    """
    from app.services.storage import tsa as tsa_mod

    async def _fake_stamp(document_hash: str, timestamp_iso: str):
        return tsa_mod.TSAResult(
            timestamp_iso=timestamp_iso,
            document_hash=document_hash,
            token_b64="aGFsbWFuLXRlc3QtdG9rZW4=",
            tsa_backed=False,
            tsa_url="test-stub",
            error=None,
        )

    monkeypatch.setattr(tsa_mod, "stamp_document_hash", _fake_stamp)


@pytest.fixture(scope="function", autouse=True)
async def setup_test_database(tmp_path):
    """Create database tables before each test and clean up after."""
    try:
        from app.core.database import Base
    except Exception:
        # Missing SQLAlchemy or database unavailable in this environment
        yield
        return

    # Import models to register them on Base.metadata; do not remove.
    from app.models import models  # noqa: F401

    # Each test gets its own isolated SQLite file to avoid table-exists
    # conflicts and cross-test file locks.
    db_file = tmp_path / "test.db"
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    # Reset cached engine so the new DATABASE_URL is used.
    get_settings.cache_clear()
    await close_db()

    # Schema through the sync driver, not aiosqlite: create_all emits dozens of
    # DDL statements and aiosqlite pays two thread handoffs per statement.
    # Root cause of the minutes-per-test wall time (measured 526s for one
    # create_all): sqlite fsync-per-transaction queueing behind a saturated
    # disk — on this machine E:\Temp shares a spindle with long-running render
    # jobs (E: measured 0% idle, queue depth 8, while CPU sat at 16%). The
    # pragmas below eliminate the fsyncs entirely: test databases are
    # throwaway per-test tmp files, so durability is worthless here.
    # journal_mode=MEMORY also stops the create/write/delete -journal file
    # cycle per statement, which Windows Defender scans aggressively.
    # Identical schema, identical per-test isolation, and the async runtime
    # path is unchanged — only the DDL mechanism differs.
    from sqlalchemy import create_engine as create_sync_engine
    from sqlalchemy import event as sa_event

    sync_engine = create_sync_engine(f"sqlite:///{db_file.as_posix()}")

    @sa_event.listens_for(sync_engine, "connect")
    def _test_db_no_durability(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=MEMORY")
        cur.execute("PRAGMA synchronous=OFF")
        cur.close()

    try:
        Base.metadata.create_all(sync_engine)
    finally:
        sync_engine.dispose()

    yield

    await close_db()


@pytest.fixture(scope="function", autouse=True)
async def drain_event_bus_tasks(setup_test_database):
    """Let fire-and-forget event subscribers finish before DB/loop teardown."""
    yield
    from app.core.event_bus import event_bus

    await event_bus.drain_background_tasks(timeout=10.0)


@pytest.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    """Create async test client."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture
async def authenticated_client() -> AsyncGenerator[AsyncClient, None]:
    """Create authenticated test client with a database-backed mock session."""
    # Use properly formatted user ID: <provider><role><8-char-unique>
    # G=Google, U=User, followed by 8 alphanumeric chars = 10 chars total
    # Use a non-test value so is_valid_user_storage passes and the signed
    # semptify_uid cookie is accepted by get_current_user.
    test_uid = "GUowner123"  # Google + User + 8-char unique

    # Create session in database
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as _encrypt_string
    from app.core.utc import utc_now
    from app.models.models import Session as SessionModel, StorageConfig, User

    engine = get_engine()
    async_session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with async_session_factory() as session:
        # Create user
        user = User(
            id=test_uid,
            primary_provider="google_drive",
            storage_user_id=test_uid,
            default_role="user",
        )
        session.add(user)

        # Create session record
        session_record = SessionModel(
            user_id=test_uid,
            provider="google_drive",
            access_token_encrypted=_encrypt_string("mock_access_token", test_uid),
            refresh_token_encrypted=_encrypt_string("mock_refresh_token", test_uid),
            authenticated_at=utc_now(),
            last_activity=utc_now(),
        )
        session.add(session_record)

        # Create storage config
        storage_config = StorageConfig(
            user_id=test_uid,
            primary_provider="google_drive",
            connected_providers="google_drive",
        )
        session.add(storage_config)

        # Mirror first-login provisioning: capability-gated routers fail closed
        # for authenticated users with no user_capabilities rows.
        from app.core.capabilities import seed_capability_defaults

        await seed_capability_defaults(test_uid, "user", session)

        await session.commit()

    # Seed an in-memory OAuth token so auth_gate/yellow_access can resolve a
    # valid access token without calling a real provider.
    token_manager.store_token(
        test_uid,
        OAuthToken(
            access_token="mock_access_token",
            refresh_token="mock_refresh_token",
            expires_at=None,
            provider="google_drive",
        ),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={"semptify_uid": sign_user_id(test_uid)},
    ) as ac:
        yield ac
        token_manager.tokens.pop(test_uid, None)


@pytest.fixture
def test_user_id() -> str:
    """Return a consistent test user ID."""
    return "GUtest1234"


@pytest.fixture
def settings():
    """Get test settings."""
    return get_settings()


# =============================================================================
# Database Fixtures
# =============================================================================


@pytest.fixture
async def db_session():
    """Create a test database session."""
    from app.core.database import get_db_session

    async with get_db_session() as session:
        yield session


@pytest.fixture(autouse=True)
async def cleanup_test_db():
    """Clean up legacy test database files after tests."""
    yield
    for db_name in ("test_semptify.db", "test_semptify.db-shm", "test_semptify.db-wal"):
        path = Path(db_name)
        if path.exists():
            with suppress(PermissionError):
                path.unlink()


# =============================================================================
# Mock Fixtures
# =============================================================================


@pytest.fixture
def mock_storage_provider():
    """Mock storage provider for testing."""
    mock = AsyncMock()
    mock.create_folder = AsyncMock(return_value=True)
    mock.upload_file = AsyncMock(
        return_value=MagicMock(
            id="mock_file_id",
            name="test.pdf",
            path="/.semptify/vault/test.pdf",
            size=1024,
        )
    )
    mock.download_file = AsyncMock(return_value=b"mock file content")
    mock.list_files = AsyncMock(return_value=[])
    mock.delete_file = AsyncMock(return_value=True)
    return mock


@pytest.fixture
def mock_azure_ai():
    """Mock Azure AI services."""
    with patch("app.services.azure_ai.AzureAIService") as mock:
        instance = mock.return_value
        instance.analyze_document = AsyncMock(
            return_value={
                "content": "Mock document content",
                "pages": [{"page_number": 1, "text": "Mock text"}],
            }
        )
        instance.classify_document = AsyncMock(
            return_value={
                "doc_type": "lease",
                "confidence": 0.95,
            }
        )
        yield mock


@pytest.fixture
def mock_openai():
    """Mock OpenAI for copilot tests."""
    with patch("httpx.AsyncClient") as mock:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "choices": [{"message": {"content": "This is a mock AI response for tenant rights."}}]
        }
        mock_response.raise_for_status = MagicMock()
        mock.return_value.__aenter__.return_value.post = AsyncMock(return_value=mock_response)
        yield mock


# =============================================================================
# Test Data Fixtures
# =============================================================================


@pytest.fixture
def sample_document_data():
    """Sample document upload data."""
    return {
        "filename": "test_lease.pdf",
        "content": b"%PDF-1.4 mock pdf content",
        "content_type": "application/pdf",
    }


@pytest.fixture
def sample_timeline_event():
    """Sample timeline event data."""
    return {
        "event_type": "notice",
        "title": "14-Day Notice Received",
        "description": "Received 14-day notice for non-payment",
        "event_date": "2025-11-25T10:00:00",
        "is_evidence": True,
    }


@pytest.fixture
def sample_calendar_event():
    """Sample calendar event data."""
    return {
        "title": "Court Hearing",
        "start_datetime": "2025-12-15T09:00:00",
        "event_type": "hearing",
        "is_critical": True,
        "reminder_days": 7,
        "notes": "Dakota County Courthouse, Room 301",
    }


@pytest.fixture
def sample_eviction_form_data():
    """Sample eviction answer form data."""
    return {
        "tenant_name": "John Doe",
        "landlord_name": "ABC Properties LLC",
        "case_number": "27-CV-25-12345",
        "address": "123 Main Street, Apt 4B",
        "city": "Burnsville",
        "state": "MN",
        "zip_code": "55337",
        "served_date": "2025-11-20",
        "defenses": ["nonpayment", "habitability"],
        "defense_details": "Rent was withheld due to unrepaired heating system",
        "counterclaim": False,
    }


# =============================================================================
# Eviction Flow Fixtures
# =============================================================================


@pytest.fixture
def eviction_languages():
    """Supported languages for eviction forms."""
    return ["en", "es", "so", "ar"]


@pytest.fixture
def eviction_motion_types():
    """Available motion types."""
    return ["dismiss", "continuance", "stay", "fee_waiver"]


# =============================================================================
# Cleanup Helpers
# =============================================================================

# Note: Timeline and calendar now use database storage,
# cleaned up by cleanup_test_db fixture
