"""Regression tests for package-level SDK import isolation."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RESULT_PREFIX = "SDK_IMPORT_RESULT="


@pytest.fixture
async def setup_test_database():
    # These probes are pure package-import subprocess tests; shadowing the
    # canonical autouse DB fixture avoids the known Windows aiosqlite stall.
    yield


def _run_import_probe(script: str, extra_env: dict[str, str] | None = None) -> dict:
    env = os.environ.copy()
    for key in ("SECRET_KEY", "TESTING", "SECURITY_MODE"):
        env.pop(key, None)
    # A file-backed database URL keeps app.core.config fail-loud if the probe
    # accidentally imports it. The sys.modules assertions are the real guard:
    # they also catch accidental config imports on machines with a local .env.
    env["DATABASE_URL"] = "sqlite+aiosqlite:///./semptify.db"
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            return json.loads(line[len(RESULT_PREFIX) :])
    raise AssertionError(f"probe emitted no result; stdout={proc.stdout!r} stderr={proc.stderr!r}")


def test_vault_package_import_stays_isolated_and_usable_without_secret_key():
    payload = _run_import_probe(
        """
import json
import sys
import tempfile
from pathlib import Path

import app.sdk.vault as vault
from app.sdk.vault.db import checkpoint_and_close, open_local, schema_version

with tempfile.TemporaryDirectory() as temp_dir:
    conn = open_local(Path(temp_dir) / "vault.db")
    version = schema_version(conn)
    checkpoint_and_close(conn)

blocked = sorted(
    name
    for name in (
        "app.core.config",
        "app.core.cookie_auth",
        "app.core.key_derivation",
        "app.core.navigation",
        "app.sdk.auth",
        "app.sdk.navigation",
        "fastapi",
        "sqlalchemy",
    )
    if name in sys.modules
)
print(
    "SDK_IMPORT_RESULT="
    + json.dumps(
        {
            "blocked": blocked,
            "schema_version": version,
            "vault_client": vault.VaultClient.__name__,
        }
    )
)
"""
    )

    assert payload["blocked"] == []
    assert payload["schema_version"] >= 3
    assert payload["vault_client"] == "VaultClient"


def test_sdk_root_exports_remain_available_without_eager_auth_config():
    payload = _run_import_probe(
        """
import json
import sys

import app.sdk

pre_blocked = sorted(
    name
    for name in (
        "app.core.config",
        "app.core.cookie_auth",
        "app.core.key_derivation",
        "app.core.navigation",
        "app.sdk.auth",
        "app.sdk.navigation",
        "fastapi",
        "sqlalchemy",
    )
    if name in sys.modules
)
submodule_types = {}
for name in ("auth", "flask_converter", "module_sdk", "navigation"):
    submodule_types[name] = type(getattr(app.sdk, name)).__name__

errors = []
loaded = 0
for name in app.sdk.__all__:
    try:
        getattr(app.sdk, name)
        loaded += 1
    except Exception as exc:
        errors.append([name, type(exc).__name__, str(exc)])

print(
    "SDK_IMPORT_RESULT="
    + json.dumps(
        {
            "count": len(app.sdk.__all__),
            "errors": errors,
            "loaded": loaded,
            "plugin_manager_type": type(app.sdk.plugin_manager).__name__,
            "pre_blocked": pre_blocked,
            "submodule_types": submodule_types,
        }
    )
)
""",
        extra_env={
            "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "TESTING": "true",
        },
    )

    assert payload["pre_blocked"] == []
    assert payload["errors"] == []
    assert payload["loaded"] == payload["count"] == 44
    assert payload["plugin_manager_type"] == "PluginManager"
    assert payload["submodule_types"] == {
        "auth": "module",
        "flask_converter": "module",
        "module_sdk": "module",
        "navigation": "module",
    }
