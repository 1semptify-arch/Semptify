"""User settings — vault-resident preferences (ADR-0008 §2.7 pattern).

Same privacy posture as experience_token.py: settings live in the tenant's
own connected cloud storage. Semptify's DB holds nothing user-keyed.

Two vault files, matching existing ownership:
- ``VAULT_PROFILE_FILE`` (records/profile.json) — identity fields the
  settings page edits (display name, email), merged so setup-wizard keys
  (role, source) survive.
- ``VAULT_SETTINGS_FILE`` (records/settings.json) — privacy + notification
  preferences, the only fields this page owns outright.

Callers resolve the storage provider + access token first (``yellow_access``
for writes, ``ensure_valid_token`` for page hydration) and pass the storage
client in — this module never touches tokens or the DB itself.
"""

import json
import logging
from typing import Any

from app.core.utc import utc_now
from app.core.vault_paths import VAULT_PROFILE_FILE, VAULT_SETTINGS_FILE
from app.services.storage.base import StorageProvider

logger = logging.getLogger(__name__)

PRIVACY_FIELDS = ("profile_visible", "case_data_visible", "analytics_opt_in")
NOTIFICATION_FIELDS = ("email_alerts", "deadline_reminders")

# Defaults apply only when nothing has been saved yet. Analytics stays
# opt-in (off) per the privacy posture; deadline reminders default on so a
# missed deadline is never the silent default.
DEFAULT_PRIVACY: dict[str, bool] = {
    "profile_visible": False,
    "case_data_visible": False,
    "analytics_opt_in": False,
}
DEFAULT_NOTIFICATIONS: dict[str, bool] = {
    "email_alerts": True,
    "deadline_reminders": True,
}


async def _read_json(storage: StorageProvider, path: str) -> dict[str, Any] | None:
    """Read a vault JSON file. Returns None only when the file is absent.

    ``file_exists`` distinguishes "never written" from a transient read
    failure — the latter raises so callers never merge over a file they
    failed to read (which would silently drop keys like the setup-wizard
    role on profile.json).
    """
    if not await storage.file_exists(path):
        return None
    raw = await storage.download_file(path)
    if not raw:
        return None
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else None


async def _write_json(storage: StorageProvider, path: str, payload: dict[str, Any]) -> bool:
    """Write a vault JSON file, creating the parent folder first.

    Folders are always created with parents (Known Failure #1); a False
    return is an error, not "already exists".
    """
    folder_created = await storage.create_folder(path.rsplit("/", 1)[0])
    if not folder_created:
        raise RuntimeError(f"Failed to create folder for {path}")
    result = await storage.upload_file(
        file_content=json.dumps(payload, indent=2).encode("utf-8"),
        destination_path=path.rsplit("/", 1)[0],
        filename=path.rsplit("/", 1)[1],
        mime_type="application/json",
    )
    return bool(result)


async def load_settings(storage: StorageProvider) -> dict[str, dict[str, bool]]:
    """Load privacy + notification preferences, merged over defaults."""
    merged: dict[str, dict[str, bool]] = {
        "privacy": dict(DEFAULT_PRIVACY),
        "notifications": dict(DEFAULT_NOTIFICATIONS),
    }
    data = await _read_json(storage, VAULT_SETTINGS_FILE)
    if not data:
        return merged
    for section, allowed in (("privacy", PRIVACY_FIELDS), ("notifications", NOTIFICATION_FIELDS)):
        stored = data.get(section)
        if isinstance(stored, dict):
            merged[section].update({k: bool(stored[k]) for k in allowed if k in stored})
    return merged


async def save_settings(
    storage: StorageProvider,
    *,
    privacy: dict[str, bool],
    notifications: dict[str, bool],
) -> bool:
    """Persist privacy + notification preferences to the user's vault."""
    payload = {
        "privacy": {k: bool(privacy.get(k)) for k in PRIVACY_FIELDS},
        "notifications": {k: bool(notifications.get(k)) for k in NOTIFICATION_FIELDS},
        "updated_at": utc_now().isoformat(),
    }
    return await _write_json(storage, VAULT_SETTINGS_FILE, payload)


async def reset_settings(storage: StorageProvider) -> bool:
    """Restore all preferences to their defaults."""
    return await save_settings(
        storage,
        privacy=dict(DEFAULT_PRIVACY),
        notifications=dict(DEFAULT_NOTIFICATIONS),
    )


async def load_identity(storage: StorageProvider) -> dict[str, str]:
    """Load the identity fields the settings page edits (name, email)."""
    data = await _read_json(storage, VAULT_PROFILE_FILE)
    if not data:
        return {"name": "", "email": ""}
    return {
        "name": str(data.get("name") or ""),
        "email": str(data.get("email") or ""),
    }


async def save_identity(storage: StorageProvider, *, name: str, email: str) -> bool:
    """Merge name/email into profile.json, preserving all other keys."""
    existing = await _read_json(storage, VAULT_PROFILE_FILE)
    profile = dict(existing) if existing else {}
    profile["name"] = name
    profile["email"] = email
    profile["updated_at"] = utc_now().isoformat()
    return await _write_json(storage, VAULT_PROFILE_FILE, profile)
