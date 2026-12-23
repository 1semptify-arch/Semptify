"""
Semptify Configuration
Settings loaded from environment variables with secure defaults.
Set SECURITY_MODE=enforced in production. See .env.example for all options.
"""

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

# Load .env before any os.getenv() calls (Settings class attributes are evaluated at import time)
# Preserve environment variables set by the runtime or test harness.
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent.parent / ".env", override=False)

_WEAK_KEY = "change-me-in-production-use-secrets"
logger = logging.getLogger(__name__)


_TEST_KEY_SALT = "se mptify-deterministic-test-key-salt"


def _resolve_secret_key() -> str:
    """Return SECRET_KEY from env. Fail loud if missing/weak; never silently generate a random key.

    A random, per-process key silently corrupts every stored session the next time the
    process restarts with a different key, because tokens are encrypted with
    SHA256(SECRET_KEY + user_id). The only safe default is a stable, explicit key.

    Test harnesses are the one exception: when TESTING=true, the key is derived
    deterministically from a fixed salt and the DATABASE_URL so the test suite can
    create and read sessions without a committed secret.
    """
    key = os.getenv("SECRET_KEY", "")
    testing = os.getenv("TESTING", "").lower() in ("true", "1", "yes", "on")
    in_memory_db = ":memory:" in os.getenv("DATABASE_URL", "")
    enforced = os.getenv("SECURITY_MODE", "open") == "enforced"

    if enforced and (not key or key == _WEAK_KEY):
        raise ValueError(
            "SECRET_KEY must be configured in enforced security mode."
        )

    if testing or in_memory_db:
        # Stable, deterministic key for tests. Not secret — test DBs are temporary.
        from hashlib import sha256

        db_url = os.getenv("DATABASE_URL", "in-memory")
        return sha256(f"{_TEST_KEY_SALT}:{db_url}".encode()).hexdigest()

    if not key or key == _WEAK_KEY:
        raise ValueError(
            "Semptify cannot start: SECRET_KEY is missing, empty, or uses the insecure default.\n"
            "Session tokens are encrypted with SHA256(SECRET_KEY + user_id). "
            "If SECRET_KEY changes between restarts, every stored session becomes unreadable "
            "and tenants will be forced to reconnect.\n"
            "Set a stable SECRET_KEY in your environment or .env file "
            "and keep it the same across all deployments."
        )

    return key


def _resolve_database_url() -> str:
    """Return DATABASE_URL, converting postgres:// / postgresql:// to the asyncpg driver."""
    import re

    url = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./semptify.db")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://") and "+asyncpg" not in url:
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif url.startswith("sqlite://") and "+aiosqlite" not in url:
        url = url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    # asyncpg does not accept sslmode/channel_binding as query params — strip them.
    # SSL for Neon is handled via connect_args in database.py (ssl=True).
    url = re.sub(r"[?&]sslmode=[^&]*", "", url)
    url = re.sub(r"[?&]channel_binding=[^&]*", "", url)
    # Clean up any trailing ? or & left after stripping
    url = re.sub(r"[?&]$", "", url)
    return url


def _requires_ssl() -> bool:
    """True if the DATABASE_URL originally contained sslmode=require (e.g. Neon)."""
    raw = os.getenv("DATABASE_URL", "")
    return "sslmode=require" in raw or "sslmode=verify-full" in raw


def is_security_mode_explicitly_open() -> bool:
    """True only when SECURITY_MODE is explicitly set to ``open``.

    ``Settings.security_mode`` intentionally defaults to ``open`` for local
    development, but destructive maintenance endpoints must not mistake an
    absent environment variable for an affirmative development opt-in.
    """
    return os.getenv("SECURITY_MODE") == "open"


class Settings:
    app_name: str = "Semptify"
    app_version: str = "5.0.0"
    app_description: str = "Semptify - Tenant Rights Protection Platform"
    debug: bool = False
    enable_docs: bool = True
    host: str = "0.0.0.0"  # nosec B104 — intentional bind address for FastAPI server
    port: int = 8000
    # open = no auth (dev/testing); enforced = storage OAuth required (production)
    security_mode: Literal["open", "enforced"] = os.getenv("SECURITY_MODE", "open")
    secret_key: str = _resolve_secret_key()
    # Versioned key rotation (spec: vault-security-pair, Scope A). The current
    # key's version stamp (0 = pre-versioning). SECRET_KEY_HISTORY is a JSON
    # list of retired keys: [{"version":1,"key":"...","rotated_at":"<iso8601>"}]
    # — entries verify for a 60-day grace window, then stop verifying.
    secret_key_version: int = int(os.getenv("SECRET_KEY_VERSION", "0"))
    secret_key_history: str = os.getenv("SECRET_KEY_HISTORY", "")
    # Env-overridable so isolated instances (sandbox/) can point uploads at
    # their own root instead of the shared uploads/ tree.
    upload_dir: str = os.getenv("SEMPTIFY_UPLOAD_DIR", "uploads")
    vault_dir: str = os.getenv("SEMPTIFY_VAULT_DIR", "uploads/vault")
    max_upload_size_mb: int = 50

    def __init__(self):
        # Re-resolve DATABASE_URL at instantiation so tests can override it via
        # os.environ without re-importing the settings module.
        self.database_url = _resolve_database_url()
        # REDIS_URL is optional: blank selects memory/fallback behavior in dev,
        # while production can opt into the documented shared Redis backend.
        self.redis_url = os.getenv("REDIS_URL", "").strip()

        # Comma-separated allowlist of user IDs that may access the FCA readiness
        # feature while it is feature-flagged. Empty means feature-flag system only.
        raw = os.getenv("FCA_READINESS_ALLOWED_USER_IDS", "")
        self.fca_readiness_allowed_user_ids = {uid.strip() for uid in raw.split(",") if uid.strip()}

    allowed_extensions: str = "pdf,png,jpg,jpeg,gif,doc,docx,txt,mp3,mp4,wav"
    ai_provider: Literal["openai", "azure", "ollama", "groq", "anthropic", "gemini", "none"] = "anthropic"
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    log_json_format: bool = os.getenv("LOG_JSON_FORMAT", "False").lower() in ("1", "true", "yes", "on")
    # Buffered logging + R2/local archive (Master Handoff Task 4)
    log_retention_days: int = int(os.getenv("LOG_RETENTION_DAYS", "90"))
    log_flush_interval_seconds: int = int(os.getenv("LOG_FLUSH_INTERVAL_SECONDS", "60"))

    # i18n (Master Handoff Task 6)
    default_locale: str = os.getenv("DEFAULT_LOCALE", "en")
    supported_locales: str = os.getenv(
        "SUPPORTED_LOCALES",
        "en,es,so,hmn,ar,am,ti,zh,fr,de,ko,ja,pt,it",
    )
    # Admin network gating — Tailscale CGNAT + RFC1918 + localhost by default.
    # Override with ADMIN_IP_RANGES="100.64.0.0/10,10.0.0.0/8,127.0.0.0/8"
    admin_ip_ranges: str = os.getenv(
        "ADMIN_IP_RANGES",
        "100.64.0.0/10,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128",
    )

    # Rate limiting. require_admin and the generic check_rate_limit helper read
    # these; admin routes get a tighter default than general endpoints.
    rate_limit_window: int = int(os.getenv("RATE_LIMIT_WINDOW", "60"))
    rate_limit_max_requests: int = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "60"))
    admin_rate_limit_window: int = int(os.getenv("ADMIN_RATE_LIMIT_WINDOW", "60"))
    admin_rate_limit_max_requests: int = int(os.getenv("ADMIN_RATE_LIMIT_MAX_REQUESTS", "30"))
    # Cloudflare R2 for log archive (optional — falls back to local logs/archive/)
    r2_account_id: str = os.getenv("R2_ACCOUNT_ID", "")
    r2_access_key_id: str = os.getenv("R2_ACCESS_KEY_ID", "")
    r2_secret_access_key: str = os.getenv("R2_SECRET_ACCESS_KEY", "")
    r2_bucket_name: str = os.getenv("R2_BUCKET_NAME", "")
    r2_logs_prefix: str = os.getenv("R2_LOGS_PREFIX", "semptify-logs")
    cors_origins: str = os.getenv("CORS_ORIGINS", "https://semptify.org,http://localhost:8000")

    # Explicit public URL for OAuth callbacks (bypasses request.base_url detection)
    # Local: http://localhost:8000
    # Production: https://semptify.org
    # NOTE: Read directly from env at instantiation — do not rely on module-level cache
    @property
    def supported_locales_list(self) -> list[str]:
        return [loc.strip() for loc in self.supported_locales.split(",") if loc.strip()]

    @property
    def public_base_url(self) -> str:
        return os.getenv("PUBLIC_BASE_URL", "")

    @property
    def cors_origins_list(self):
        if self.cors_origins.strip() == "*":
            return ["*"]
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    groq_api_key: str = os.getenv("GROQ_API_KEY", "")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    google_ai_api_key: str = os.getenv("GOOGLE_AI_API_KEY", "")
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")

    # OAuth storage config
    google_drive_client_id: str = os.getenv("GOOGLE_DRIVE_CLIENT_ID", "")
    google_drive_client_secret: str = os.getenv("GOOGLE_DRIVE_CLIENT_SECRET", "")
    dropbox_app_key: str = os.getenv("DROPBOX_APP_KEY", "")
    dropbox_app_secret: str = os.getenv("DROPBOX_APP_SECRET", "")
    onedrive_client_id: str = os.getenv("ONEDRIVE_CLIENT_ID", "")
    onedrive_client_secret: str = os.getenv("ONEDRIVE_CLIENT_SECRET", "")
    azure_openai_api_key: str = os.getenv("AZURE_OPENAI_API_KEY", "")
    azure_openai_endpoint: str = os.getenv("AZURE_OPENAI_ENDPOINT", "")
    azure_ai_endpoint: str = os.getenv("AZURE_AI_ENDPOINT", "")
    azure_ai_key1: str = os.getenv("AZURE_AI_KEY1", "")
    azure_ai_key2: str = os.getenv("AZURE_AI_KEY2", "")
    azure_ai_region: str = os.getenv("AZURE_AI_REGION", "eastus")
    github_token: str = os.getenv("GITHUB_TOKEN", "")

    # api.data.gov / Congress.gov / federal dataset API key
    # Get one at: https://api.data.gov/signup/
    data_gov_api_key: str = os.getenv("DATA_GOV_API_KEY", "")

    # Database SSL mode
    db_ssl_mode: str = os.getenv("DB_SSL_MODE", "prefer")

    # Database pool tuning.
    # DB_POOL_MODE: auto | nullpool | queue.
    # "auto" resolves to NullPool on Render (held pool connections keep the
    # Neon compute endpoint active and block scale-to-zero) and to a pooled
    # engine anywhere else, where idle connections cost nothing.
    db_pool_mode: str = os.getenv("DB_POOL_MODE", "auto")
    # Only used when the resolved mode is "queue".
    db_pool_size: int = int(os.getenv("DB_POOL_SIZE", "5"))
    db_max_overflow: int = int(os.getenv("DB_MAX_OVERFLOW", "10"))

    # RFC 3161 Trusted Timestamping — third-party court-admissible timestamps
    # FreeTSA (free, no account): https://freetsa.org/tsr
    # DigiCert (paid, commercial): https://timestamp.digicert.com
    # Leave blank to use HMAC fallback (self-signed, weaker legal standing)
    tsa_url: str = os.getenv("TSA_URL", "https://freetsa.org/tsr")

    # Email (Resend)
    resend_api_key: str = os.getenv("RESEND_API_KEY", "")
    from_email: str = os.getenv("FROM_EMAIL", "noreply@semptify.org")
    support_email: str = os.getenv("SUPPORT_EMAIL", "support@semptify.org")

    @classmethod
    def get_settings(cls):
        return cls()


@lru_cache
def get_settings() -> Settings:
    return Settings.get_settings()


def reload_settings() -> Settings:
    """Clear the settings cache and return a fresh instance. Call after .env changes."""
    get_settings.cache_clear()
    return get_settings()
