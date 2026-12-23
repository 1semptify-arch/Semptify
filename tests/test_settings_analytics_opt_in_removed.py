"""Regression tests for removing the settings analytics opt-in."""

import json
from pathlib import Path

import pytest

from app.core.user_settings import PRIVACY_FIELDS, load_settings, reset_settings, save_settings
from app.core.vault_paths import VAULT_SETTINGS_FILE


class FakeStorage:
    def __init__(self):
        self.files = {}
        self.folders = set()

    async def file_exists(self, file_path: str) -> bool:
        return file_path in self.files

    async def download_file(self, file_path: str) -> bytes:
        return self.files[file_path]

    async def create_folder(self, folder_path: str) -> bool:
        self.folders.add(folder_path)
        return True

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        self.files[f"{destination_path}/{filename}"] = file_content
        return True


def _saved_settings(storage: FakeStorage) -> dict:
    return json.loads(storage.files[VAULT_SETTINGS_FILE].decode("utf-8"))


def test_settings_template_has_no_analytics_opt_in_control():
    repo_root = Path(__file__).resolve().parents[1]
    source = (repo_root / "app" / "templates" / "pages" / "settings.html").read_text(encoding="utf-8")

    assert "analytics_opt_in" not in source
    assert "Analytics opt-in" not in source
    assert "anonymous usage data" not in source


def test_privacy_schema_excludes_analytics_opt_in():
    assert "analytics_opt_in" not in PRIVACY_FIELDS


@pytest.mark.asyncio
async def test_save_settings_drops_analytics_opt_in_payload():
    storage = FakeStorage()

    result = await save_settings(
        storage,
        privacy={
            "profile_visible": True,
            "case_data_visible": False,
            "analytics_opt_in": True,
        },
        notifications={"email_alerts": False, "deadline_reminders": True},
    )

    assert result is True
    assert _saved_settings(storage)["privacy"] == {
        "profile_visible": True,
        "case_data_visible": False,
    }


@pytest.mark.asyncio
async def test_load_settings_ignores_legacy_analytics_opt_in():
    storage = FakeStorage()
    storage.files[VAULT_SETTINGS_FILE] = json.dumps(
        {
            "privacy": {
                "profile_visible": True,
                "case_data_visible": True,
                "analytics_opt_in": True,
            },
            "notifications": {"email_alerts": False, "deadline_reminders": True},
        }
    ).encode("utf-8")

    loaded = await load_settings(storage)

    assert loaded["privacy"] == {
        "profile_visible": True,
        "case_data_visible": True,
    }
    assert loaded["notifications"] == {
        "email_alerts": False,
        "deadline_reminders": True,
    }


@pytest.mark.asyncio
async def test_reset_settings_writes_no_analytics_opt_in():
    storage = FakeStorage()

    result = await reset_settings(storage)

    assert result is True
    assert "analytics_opt_in" not in _saved_settings(storage)["privacy"]
