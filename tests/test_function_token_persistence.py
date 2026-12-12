"""Regression tests for durable, cross-process function access tokens."""

import json
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-function-token-tests")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("TESTING", "true")

ROOT = Path(__file__).resolve().parents[1]


def test_security_module_has_no_process_local_function_token_state():
    import app.core.security as security

    assert not hasattr(security, "FUNCTION_ACCESS_TOKENS")
    assert not hasattr(security, "FUNCTION_REVOKED_ACCESS_TOKENS")


def _write_worker(path: Path) -> None:
    path.write_text(
        '''import asyncio
import json
import sys

from app.core.database import close_db, get_engine
from app.core.security import (
    get_function_token_user_id,
    invalidate_function_access_tokens,
    issue_function_access_token,
    verify_function_access_token,
)
from app.models.models import FunctionAccessToken


async def main():
    action = sys.argv[1]
    user_id = sys.argv[2]
    token = sys.argv[3] if len(sys.argv) > 3 else ""

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(FunctionAccessToken.__table__.create, checkfirst=True)

    if action == "issue":
        result = await issue_function_access_token(
            user_id,
            context={
                "provider": "google_drive",
                "reason": "cross_process_test",
                "scopes": ["overlay:read", "overlay:write"],
                "document_ids": ["doc-cross-process"],
            },
        )
    elif action == "verify":
        result = await verify_function_access_token(user_id, token, refresh=True)
    elif action == "resolve":
        result = {"user_id": await get_function_token_user_id(token)}
    elif action == "invalidate":
        result = {"count": await invalidate_function_access_tokens(user_id)}
    elif action == "inspect":
        async with engine.begin() as conn:
            rows = (await conn.execute(FunctionAccessToken.__table__.select())).mappings().all()
        result = {
            "row_count": len(rows),
            "raw_token_present": any(token and token in str(dict(row)) for row in rows),
        }
    else:
        raise ValueError(f"unknown action: {action}")

    await close_db()
    print("RESULT:" + json.dumps(result, default=str, sort_keys=True))


asyncio.run(main())
''',
        encoding="utf-8",
    )


def _run_worker(worker: Path, db_path: Path, *args: str) -> dict:
    env = os.environ.copy()
    env.update(
        {
            "SECRET_KEY": "test-secret-key-for-function-token-tests",
            "SECURITY_MODE": "open",
            "TESTING": "true",
            "DATABASE_URL": f"sqlite+aiosqlite:///{db_path.as_posix()}",
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
            "PYTHONUTF8": "1",
        }
    )
    completed = subprocess.run(
        [sys.executable, str(worker), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    result_lines = [line for line in completed.stdout.splitlines() if line.startswith("RESULT:")]
    assert result_lines, completed.stdout + completed.stderr
    return json.loads(result_lines[-1].removeprefix("RESULT:"))


def test_issue_verify_resolve_and_revoke_across_independent_processes(tmp_path):
    worker = tmp_path / "function_token_worker.py"
    db_path = tmp_path / "function_tokens.db"
    _write_worker(worker)

    user_id = "GUcross123"
    issued = _run_worker(worker, db_path, "issue", user_id)
    token = issued["token"]

    verified = _run_worker(worker, db_path, "verify", user_id, token)
    assert verified["valid"] is True
    assert verified["user_id"] == user_id
    assert verified["context"]["reason"] == "cross_process_test"
    assert verified["context"]["document_ids"] == ["doc-cross-process"]

    resolved = _run_worker(worker, db_path, "resolve", user_id, token)
    assert resolved["user_id"] == user_id

    inspected = _run_worker(worker, db_path, "inspect", user_id, token)
    assert inspected["row_count"] == 1
    assert inspected["raw_token_present"] is False

    invalidated = _run_worker(worker, db_path, "invalidate", user_id)
    assert invalidated["count"] == 1

    revoked = _run_worker(worker, db_path, "verify", user_id, token)
    assert revoked["valid"] is False
    assert revoked["reason"] == "token_revoked"

    resolved_after_revoke = _run_worker(worker, db_path, "resolve", user_id, token)
    assert resolved_after_revoke["user_id"] is None
