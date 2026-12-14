"""Lane-one PR-E / PR-F1 freeze tests.

PR-E: the copy-from-sync upload path makes no positronic_mesh call.
PR-F1: the upload subscriber never logs a filename.

Both are static+behavioral guards against the frozen mesh/telemetry
architecture re-entering through side doors.
"""


import logging
from unittest.mock import AsyncMock, MagicMock

import pytest


class TestCopyFromSyncNoMesh:
    def test_no_positronic_reference_in_copy_from_sync_path(self):
        """The vault router's copy-from-sync function must not reference
        positronic_mesh at all — not even inside try/except. Static source
        inspection is the honest guard here: a monkeypatch assertion can only
        prove a call didn't happen in one scenario; absence in source proves
        it can't happen in any."""
        import sys

        import app.modules.vault.router  # noqa: F401 — ensure the submodule is loaded

        # NOTE: ``app.modules.vault.router`` the ATTRIBUTE is the APIRouter
        # object (the package shadows the submodule) — the module itself is
        # only reachable through sys.modules.
        vault_router = sys.modules["app.modules.vault.router"]

        with open(vault_router.__file__, encoding="utf-8") as fh:
            source = fh.read()
        # Find the copy-from-sync function(s) and check their bodies.
        tree = compile(source, "vault_router", "exec", flags=0, optimize=0)
        assert tree is not None  # compiles at all

        import ast

        module_ast = ast.parse(source)
        offender_names = []
        for node in ast.walk(module_ast):
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and "copy" in node.name.lower():
                segment = ast.get_source_segment(source, node) or ""
                if "positronic" in segment or "start_workflow" in segment:
                    offender_names.append(node.name)
        assert offender_names == [], f"mesh references survive in: {offender_names}"


class TestSubscriberLogsNoFilename:
    async def test_document_added_subscriber_logs_no_filename(self, monkeypatch, caplog):
        """Feed the subscriber an event carrying a filename; assert no log
        record contains it."""
        from app.core import event_subscribers

        # Neutralize the downstream write — we only care about logging.
        monkeypatch.setattr(
            "app.services.timeline_store.create_event",
            AsyncMock(return_value=None),
            raising=False,
        )
        monkeypatch.setattr(
            "app.core.user_context.build_context_for_user_id",
            AsyncMock(return_value=MagicMock(user_id="GUtest0001")),
            raising=False,
        )

        secret_name = "eviction_notice_jane_doe_CONFIDENTIAL.pdf"
        event = MagicMock()
        event.data = {
            "user_id": "GUtest0001",
            "vault_id": "doc_test123",
            "filename": secret_name,
        }

        handler = getattr(event_subscribers, "_on_document_added", None)
        assert handler is not None, "subscriber must exist"

        with caplog.at_level(logging.INFO):
            await handler(event)

        for record in caplog.records:
            assert secret_name not in record.getMessage(), (
                f"filename leaked into log: {record.getMessage()}"
            )
