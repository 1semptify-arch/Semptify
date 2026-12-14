"""Regression guards for Brad's 2026-12-12 no-accounts decision.

Semptify identity is the tenant's own storage connection. There is no
Semptify account to delete and no account-erasure/GDPR request machinery
behind settings. These tests keep that wrong-fit scaffold from silently
returning as a dead button or unreachable service layer.
"""

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_TEMPLATE = REPO_ROOT / "app" / "templates" / "pages" / "settings.html"


@pytest.fixture(scope="function", autouse=True)
async def setup_test_database():
    """Shadow the canonical DB fixture; these source-guard tests need no database."""
    yield


def test_settings_has_no_delete_account_action():
    text = SETTINGS_TEMPLATE.read_text(encoding="utf-8")

    assert "delete-account-btn" not in text
    assert "/settings/delete-account" not in text
    assert "Delete account" not in text

    template_offenders = []
    for path in (REPO_ROOT / "app" / "templates").rglob("*.html"):
        template_text = path.read_text(encoding="utf-8")
        if "/settings/delete-account" in template_text or "delete-account-btn" in template_text:
            template_offenders.append(str(path.relative_to(REPO_ROOT)))
    assert template_offenders == []


def test_wrong_fit_account_erasure_modules_are_removed():
    assert not (REPO_ROOT / "app" / "core" / "gdpr_compliance.py").exists()
    assert not (REPO_ROOT / "app" / "core" / "data_deletion.py").exists()
    assert importlib.util.find_spec("app.core.gdpr_compliance") is None
    assert importlib.util.find_spec("app.core.data_deletion") is None


def test_no_live_app_references_account_erasure_scaffold():
    forbidden = (
        "app.core.gdpr_compliance",
        "app.core.data_deletion",
        "request_account_deletion",
        "execute_deletion_request",
        "/settings/delete-account",
    )
    offenders = []
    for path in (REPO_ROOT / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for needle in forbidden:
            if needle in text:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {needle}")

    assert offenders == []
