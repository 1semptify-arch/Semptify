"""Regression tests for storage reconnect routing and OAuth identity reuse.

The production incident chain was: an eager ``/storage/providers`` route in
``app/main.py`` shadowed the lazy storage router, served the first-time
onboarding picker, and that picker's ``force_fresh=true`` links allowed the
same provider subject to mint a second Semptify user.
"""

import ast
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.utc import utc_now
from app.models.models import OAuthState, User
from app.modules.onboarding import gates as onboarding_gates, oauth as onboarding_oauth
from app.modules.onboarding.config import OnboardingConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


def _direct_fastapi_get_paths(source: str) -> set[str]:
    """Return literal paths registered directly on ``fastapi_app``."""
    tree = ast.parse(source)
    paths: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or not decorator.args:
                continue
            func_node = decorator.func
            if not isinstance(func_node, ast.Attribute) or func_node.attr != "get":
                continue
            if not isinstance(func_node.value, ast.Name) or func_node.value.id != "fastapi_app":
                continue
            first_arg = decorator.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                paths.add(first_arg.value)
    return paths


def test_main_py_has_no_eager_storage_providers_binding():
    """FastAPI first-match routing must never let main.py shadow the storage router."""
    source = (REPO_ROOT / "app" / "main.py").read_text(encoding="utf-8")
    direct_paths = _direct_fastapi_get_paths(source)
    assert "/storage/providers" not in direct_paths

    assert "/storage/providers.html" in direct_paths
    legacy_index = source.find('@fastapi_app.get("/storage/providers.html"')
    legacy_block = source[legacy_index : legacy_index + 700]
    assert "ssot_redirect(providers_path" in legacy_block
    assert "FileResponse" not in legacy_block


def test_first_time_provider_page_has_no_force_fresh_links():
    """The first-time onboarding picker must not opt every user into fresh identity."""
    html = (REPO_ROOT / "static" / "onboarding" / "providers.html").read_text(encoding="utf-8")
    assert "force_fresh" not in html
    assert 'href="/onboarding/auth/google_drive"' in html
    assert 'href="/onboarding/auth/dropbox"' in html
    assert 'href="/onboarding/auth/onedrive"' in html


def test_reconnect_provider_picker_propagates_same_site_return_to():
    """The static reconnect picker must carry return context into provider OAuth links."""
    html = (REPO_ROOT / "static" / "onboarding" / "providers-reconnect.html").read_text(encoding="utf-8")
    assert "new URLSearchParams(window.location.search)" in html
    assert 'params.get("return_to")' in html
    assert 'searchParams.set("return_to", returnTo)' in html
    assert 'returnTo.indexOf("//") === 0' in html


def test_production_onboarding_surface_has_no_force_fresh_parameter():
    """There is no safe server-side meaning for force_fresh in onboarding identity."""
    production_sources = [
        REPO_ROOT / "app" / "main.py",
        REPO_ROOT / "app" / "modules" / "onboarding" / "router.py",
        REPO_ROOT / "app" / "modules" / "onboarding" / "oauth.py",
    ]
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for path in production_sources
        if "force_fresh" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


@asynccontextmanager
async def _identity_db_session(tmp_path):
    db_file = tmp_path / "identity.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    sync_engine = create_engine(sync_url)
    try:
        User.__table__.create(sync_engine)
        OAuthState.__table__.create(sync_engine)
    finally:
        sync_engine.dispose()

    engine = create_async_engine(async_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_force_fresh_state_cannot_duplicate_provider_subject(tmp_path, monkeypatch):
    """A pre-fix OAuth state row carrying force_fresh=True must still reuse identity."""
    existing_user_id = "GTexisting123"
    provider_subject = "google-subject-123"

    async with _identity_db_session(tmp_path) as db:
        db.add(
            User(
                id=existing_user_id,
                primary_provider="google_drive",
                storage_user_id=provider_subject,
                default_role="tenant",
            )
        )
        db.add(
            OAuthState(
                id="legacy-state-token",
                provider="google_drive",
                role="tenant",
                force_fresh=True,
                created_at=utc_now(),
                expires_at=utc_now() + timedelta(minutes=10),
            )
        )
        await db.commit()

        async def fake_exchange_code_for_tokens(provider, code, redirect_uri):
            return {"access_token": "access-token", "refresh_token": "refresh-token", "expires_in": 3600}

        async def fake_fetch_provider_identity(provider, access_token):
            return {"provider_subject": provider_subject, "email": None, "display_name": None}

        session_calls = []
        gate_calls = []

        async def fake_save_session(*args, **kwargs):
            session_calls.append((args, kwargs))

        async def fake_mark_gate(*args, **kwargs):
            gate_calls.append((args, kwargs))

        async def fake_check_gate(*args, **kwargs):
            return False

        monkeypatch.setattr(onboarding_oauth, "exchange_code_for_tokens", fake_exchange_code_for_tokens)
        monkeypatch.setattr(onboarding_oauth, "fetch_provider_identity", fake_fetch_provider_identity)
        monkeypatch.setattr(onboarding_oauth, "save_session", fake_save_session)
        monkeypatch.setattr(onboarding_oauth, "mark_gate", fake_mark_gate)
        monkeypatch.setattr(onboarding_gates, "check_gate", fake_check_gate)

        config = OnboardingConfig(
            product_name="Semptify Test",
            allowed_roles=["tenant"],
            allowed_providers=["google_drive"],
            on_complete_redirect="/home",
        )
        result = await onboarding_oauth.handle_onboarding_callback(
            db=db,
            provider="google_drive",
            code="oauth-code",
            state="legacy-state-token",
            callback_url="http://test/onboarding/callback/google_drive",
            config=config,
        )

        assert result["user_id"] == existing_user_id
        assert result["is_new"] is False
        assert session_calls[0][0][1:3] == (existing_user_id, "google_drive")
        assert gate_calls[0][0][1:3] == (existing_user_id, "storage_connected")
        user_count = await db.scalar(select(func.count()).select_from(User))
        assert user_count == 1
