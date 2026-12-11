"""Vault configuration architecture prototype — sandbox proof, not production code.

Extends the four-key prototype with the two-file configuration model from
handoffs/vault-config-architecture-spec-2026-12-08.md:

  vault.json    — tiny plaintext operational header at the vault root
  vault.config  — encrypted vault brain, decrypted only after key4 is unsealed

The important proofs are ordering and authority:
  * header is written first and is readable before any key exists
  * config is encrypted under key4 like user content
  * unlock reads config rather than inferring state from folders
  * lazy module activation is a registry write, not folder archaeology
  * versioned migration happens deterministically during unlock
  * corrupted config fails loudly; it is never silently reset
  * plaintext header is operational state and never blocks key self-heal
  * encrypted config is non-recreatable key-dependent state and always blocks it
  * header + keys + config are one serialized birth ceremony per user
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from vault_keys import (
    ROOT,
    SYSTEM,
    SessionToken,
    VaultBlobFormatError,
    VaultKeySystem,
    seal_blob,
    unseal_blob,
)

HEADER_FILE = "vault.json"
CONFIG_FILE = "vault.config"
CONFIG_FOLDER = SYSTEM
CONFIG_AAD = b"semptify-vault-config:v1"

FORMAT_VERSION = 1
CURRENT_CONFIG_VERSION = 2


class VaultConfigError(Exception):
    """Configuration state invalid, unreadable, or unsafe to mutate."""


def utc_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def canonical_json(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


def initial_config(version: int = CURRENT_CONFIG_VERSION) -> dict:
    return {
        "vault_version": version,
        "structure": {
            "folders": {"documents": 1, "certificates": 1, "timeline": 1},
            "migrated_at": {},
        },
        "modules": {},
        "preferences": {"language": "en", "notifications": {}, "ui": {}},
        "devices": [],
        "ceremonies": {"last_rehome": None, "piece4_unlock_code_issued": False},
    }


def initial_header() -> dict:
    return {
        "format_version": FORMAT_VERSION,
        "kdf_version": 1,
        "key4_blob_version": 1,
        "created": utc_iso(),
        "created_by": "semptify/vault-config-sandbox",
    }


def encrypt_config(config: dict, key4: bytes) -> bytes:
    return seal_blob(key4, canonical_json(config), CONFIG_AAD)


def decrypt_config(blob: bytes, key4: bytes) -> dict:
    try:
        raw = unseal_blob(key4, blob, CONFIG_AAD)
        data = json.loads(raw.decode("utf-8"))
    except VaultBlobFormatError as exc:
        raise VaultConfigError(f"unsupported vault.config sealed format: {exc}") from exc
    except Exception as exc:
        raise VaultConfigError("vault.config authentication/parse failed — corruption or tampering") from exc
    if not isinstance(data, dict):
        raise VaultConfigError("vault.config decrypted but is not an object")
    return data


def migrate_config(config: dict) -> tuple[dict, bool]:
    """Migrate older config versions to CURRENT_CONFIG_VERSION.

    The simulated v1 -> v2 migration is deliberately small but real: v2 adds
    the exports folder version stamp and records when the migration ran.
    """
    version = config.get("vault_version")
    if version == CURRENT_CONFIG_VERSION:
        return config, False
    if version != 1:
        raise VaultConfigError(f"unsupported vault.config version: {version!r}")

    migrated = json.loads(json.dumps(config))  # deep copy JSON-safe config
    structure = migrated.setdefault("structure", {})
    folders = structure.setdefault("folders", {})
    folders["exports"] = 1
    structure.setdefault("migrated_at", {})["v2"] = utc_iso()
    migrated["vault_version"] = 2
    return migrated, True


class VaultConfigSystem:
    """Config-aware wrapper around VaultKeySystem."""

    def __init__(self, keys: VaultKeySystem):
        self.keys = keys
        self.provider = keys.provider
        self.keys.register_operational_file(ROOT, HEADER_FILE)
        self.keys.register_key_dependent_state_file(CONFIG_FOLDER, CONFIG_FILE)
        self._config_cache: dict | None = None

    # -- birth --------------------------------------------------------------

    def birth(self, config_version: int = CURRENT_CONFIG_VERSION) -> dict:
        """Write the complete config-aware vault birth under one user lock.

        The lock covers header + key material + config as one ceremony. Holding
        it only around key generation would still allow two config-aware births
        to interleave nondeterministic header writes and verification reads.
        """
        with self.keys._birth_lock():
            return self._birth_locked(config_version)

    def _birth_locked(self, config_version: int = CURRENT_CONFIG_VERSION) -> dict:
        """Write header first, run locked key birth steps, then write config.

        Caller must hold the user's birth lock. Re-runnable: existing valid
        artifacts are preserved. Missing config is created; corrupt config is
        never silently reset.
        """
        report = {"header": None, "key_birth": None, "config": None}

        if not self.provider.folder_exists(ROOT):
            self.provider.create_folder(ROOT)
        if not self.provider.file_exists(ROOT, HEADER_FILE):
            header = initial_header()
            self._write_header_verified(header)
            report["header"] = "written"
        else:
            header = self.read_header()
            report["header"] = "preserved"

        report["key_birth"] = self.keys._birth_locked()

        if not self.provider.folder_exists(CONFIG_FOLDER):
            self.provider.create_folder(CONFIG_FOLDER)

        if self.provider.file_exists(CONFIG_FOLDER, CONFIG_FILE):
            # Prove it decrypts before accepting it. Corruption is loud and is
            # not repaired by wiping the user's brain.
            key4 = self.keys._unseal_key4()
            decrypt_config(self.provider.download_file(CONFIG_FOLDER, CONFIG_FILE), key4)
            report["config"] = "preserved"
            return report

        config = initial_config(config_version)
        key4 = self.keys._unseal_key4()
        self._write_config_verified(key4, config)
        report["config"] = "written"
        return report

    # -- header --------------------------------------------------------------

    def _write_header_verified(self, header: dict):
        """Write plaintext header and verify the stored bytes exactly.

        The header is tiny and non-sensitive, so byte-for-byte verification is
        enough. Silent truncation during birth is retried once; persistent
        failure is loud.
        """
        expected = canonical_json(header)
        last_error: Exception | None = None
        for _attempt in range(2):
            self.provider.upload_file(ROOT, HEADER_FILE, expected)
            try:
                if self.provider.download_file(ROOT, HEADER_FILE) == expected:
                    return
                raise VaultConfigError("vault.json write verification mismatch")
            except Exception as exc:
                last_error = exc
        raise VaultConfigError(f"vault.json write verification failed: {last_error}")

    def read_header(self) -> dict:
        try:
            raw = self.provider.download_file(ROOT, HEADER_FILE)
        except FileNotFoundError as exc:
            raise VaultConfigError("vault.json header missing") from exc
        try:
            header = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise VaultConfigError("vault.json header malformed") from exc
        if header.get("format_version") != FORMAT_VERSION:
            raise VaultConfigError(f"unsupported vault format_version: {header.get('format_version')!r}")
        return header

    # -- unlock/read -----------------------------------------------------------

    def unlock(self) -> tuple[SessionToken, dict]:
        """Unlock keys, then decrypt config. Migration is part of unlock."""
        session = self.keys.unlock()
        header = self.read_header()
        key4 = self.keys.key4_in_memory()
        if key4 is None:
            raise VaultConfigError("unlock completed but key4 is unavailable")
        try:
            blob = self.provider.download_file(CONFIG_FOLDER, CONFIG_FILE)
        except FileNotFoundError as exc:
            raise VaultConfigError("vault.config missing — vault birth incomplete or corrupted") from exc

        config = decrypt_config(blob, key4)
        config, migrated = migrate_config(config)
        if migrated:
            self._write_config_verified(key4, config)
        config["_observed_format_version"] = header["format_version"]
        self._config_cache = json.loads(json.dumps({k: v for k, v in config.items() if k != "_observed_format_version"}))
        return session, config

    def read_config(self, session: SessionToken) -> dict:
        self.keys._check_session(session)
        if self._config_cache is None:
            key4 = self.keys.key4_in_memory()
            blob = self.provider.download_file(CONFIG_FOLDER, CONFIG_FILE)
            self._config_cache = decrypt_config(blob, key4)
        return json.loads(json.dumps(self._config_cache))

    # -- mutation --------------------------------------------------------------

    def _write_config_verified(self, key4: bytes, config: dict):
        """Write encrypted config and verify the stored bytes decrypt identically.

        This catches silent truncation/provider corruption during the operation
        that caused it, while failure remains explicit. It never discards and
        recreates user configuration state as a hidden side effect.
        """
        expected = canonical_json(config)
        last_error: Exception | None = None
        for _attempt in range(2):
            self.provider.upload_file(CONFIG_FOLDER, CONFIG_FILE, encrypt_config(config, key4))
            try:
                stored = self.provider.download_file(CONFIG_FOLDER, CONFIG_FILE)
                if canonical_json(decrypt_config(stored, key4)) == expected:
                    self._config_cache = json.loads(json.dumps(config))
                    return
                raise VaultConfigError("vault.config write verification mismatch")
            except Exception as exc:
                last_error = exc
        raise VaultConfigError(f"vault.config write verification failed: {last_error}")

    def _write_session_config(self, session: SessionToken, config: dict):
        self.keys._check_session(session)
        key4 = self.keys.key4_in_memory()
        if key4 is None:
            raise VaultConfigError("vault locked")
        config = json.loads(json.dumps(config))
        config.pop("_observed_format_version", None)
        self._write_config_verified(key4, config)

    def activate_module(self, session: SessionToken, module: str, version: int = 1,
                        schema: int = 1, folders: list[str] | None = None) -> dict:
        """Lazy module activation as a registry mutation, not folder inference."""
        config = self.read_config(session)
        modules = config.setdefault("modules", {})
        now = utc_iso()
        entry = modules.setdefault(module, {"activated": None, "version": None, "schema": None})
        if entry.get("activated") is None:
            entry["activated"] = now
        entry["version"] = version
        entry["schema"] = schema
        for folder in folders or []:
            config.setdefault("structure", {}).setdefault("folders", {})[folder] = 1
        self._write_session_config(session, config)
        return self.read_config(session)

    def register_device(self, session: SessionToken, device_id: str, name: str, ua: str = "") -> dict:
        config = self.read_config(session)
        devices = config.setdefault("devices", [])
        now = utc_iso()
        for device in devices:
            if device.get("id") == device_id:
                device.update({"name": name, "rehomed": now, "ua": ua})
                break
        else:
            devices.append({"id": device_id, "name": name, "rehomed": now, "ua": ua})
        config.setdefault("ceremonies", {})["last_rehome"] = now
        self._write_session_config(session, config)
        return self.read_config(session)

    # -- test forensics ----------------------------------------------------------

    def lock(self):
        self._config_cache = None
        self.keys.lock()

    def raw_config_bytes(self) -> bytes:
        return self.provider.raw_bytes(CONFIG_FOLDER, CONFIG_FILE)
