"""Regression guards for Brad's 2026-12-16 Phase2SDK retirement decision.

The legacy Phase2SDK was an unpackaged pre-manifest helper kit with a dead
password-auth implication and no production consumer. It is intentionally
deleted rather than shimmed or replaced. These tests keep the retired
surface from silently returning.
"""

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LEGACY_MODULE = REPO_ROOT / "app" / "sdk" / "phase2_sdk.py"


@pytest.fixture(scope="function", autouse=True)
async def setup_test_database():
    """Shadow the canonical DB fixture; these source-guard tests need no database."""
    yield


def test_legacy_phase2sdk_module_is_removed():
    assert not LEGACY_MODULE.exists()
    assert importlib.util.find_spec("app.sdk.phase2_sdk") is None


def test_no_live_app_or_docs_references_legacy_phase2sdk_surface():
    forbidden = (
        "app.sdk.phase2_sdk",
        "Phase2SDK",
        "HousingRightsSDK",
        "create_housing_sdk",
    )
    offenders = []
    for root_name, suffixes in (("app", {".py", ".html", ".js"}), ("docs", {".md"})):
        root = REPO_ROOT / root_name
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for needle in forbidden:
                if needle in text:
                    offenders.append(f"{path.relative_to(REPO_ROOT)}: {needle}")

    assert offenders == []
