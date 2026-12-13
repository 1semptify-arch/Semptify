"""Regression coverage for cp1252-safe intake router logging on Windows."""

import ast
import importlib
import io
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECURITY_MODE", "open")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest  # noqa: E402
from fastapi import UploadFile  # noqa: E402

intake_router = importlib.import_module("app.modules.intake.router")

REPO_ROOT = Path(__file__).resolve().parents[1]
ROUTER_PATH = REPO_ROOT / "app" / "modules" / "intake" / "router.py"


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global DB fixture: these logging tests never touch app tables."""
    yield


def _is_router_logger_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "logger"
    )


def _literal_message_fragments(expr: ast.AST) -> list[ast.Constant]:
    """Return static string fragments in a logger message argument."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr]
    if isinstance(expr, ast.JoinedStr):
        fragments = []
        for part in expr.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                fragments.append(part)
        return fragments
    return []


def test_intake_router_logger_literals_are_cp1252_encodable():
    """Every static logger message fragment must survive the Windows console codec."""
    tree = ast.parse(ROUTER_PATH.read_text(encoding="utf-8"))
    failures = []

    for node in ast.walk(tree):
        if not _is_router_logger_call(node) or not node.args:
            continue
        for fragment in _literal_message_fragments(node.args[0]):
            try:
                fragment.value.encode("cp1252")
            except UnicodeEncodeError as exc:
                failures.append(
                    f"{ROUTER_PATH}:{fragment.lineno}: {fragment.value!r} "
                    f"is not cp1252-encodable ({exc})"
                )

    assert not failures, "\n".join(failures)


@pytest.mark.asyncio
async def test_upload_success_log_records_are_cp1252_encodable(monkeypatch, caplog):
    """The exercised upload path emits intact ASCII-safe notarization/vault evidence."""
    notarization = SimpleNamespace(notarization_id="notarization-test-123")
    notarization_service = SimpleNamespace(notarize_upload=AsyncMock(return_value=notarization))

    async def get_notarization_service():
        return notarization_service

    vault_service = SimpleNamespace(
        upload=AsyncMock(return_value=SimpleNamespace(vault_id="vault-test-123", is_certified=True))
    )
    engine = SimpleNamespace(intake_document=AsyncMock(return_value=SimpleNamespace(id="doc-test-123")))

    monkeypatch.setattr(intake_router, "HAS_NOTARIZATION", True)
    monkeypatch.setattr(intake_router, "HAS_VAULT_SERVICE", True)
    monkeypatch.setattr(intake_router, "get_notarization_service", get_notarization_service)
    monkeypatch.setattr(intake_router, "get_vault_service", lambda: vault_service)
    monkeypatch.setattr(intake_router, "get_intake_engine", lambda: engine)

    caplog.set_level(logging.INFO, logger=intake_router.__name__)
    upload = UploadFile(io.BytesIO(b"NOTICE TO QUIT - regression fixture"), filename="notice.txt")

    try:
        response = await intake_router.upload_document(
            file=upload,
            user_id="user-test-123",
            username="unknown",
            access_token=None,
            storage_provider="local",
            description=None,
            tags=None,
            urgency="normal",
        )
    finally:
        await upload.close()

    assert response.status == "notarized"
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == intake_router.__name__ and record.levelno >= logging.INFO
    ]

    assert "[OK] Document notarized: notarization-test-123" in messages
    assert "[VAULT] Document stored in vault: vault-test-123" in messages
    assert "[INTAKE] Document registered: doc-test-123" in messages

    for message in messages:
        message.encode("cp1252")
