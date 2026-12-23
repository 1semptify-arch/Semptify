"""Shared fixtures for god-mode vault integration probes."""

import base64
import json

import pytest

from app.core.event_bus import event_bus
from app.services.storage.tsa import TSAResult
from app.services.vault_upload_service import VaultUploadService


@pytest.fixture
def godmode_vault(tmp_path, monkeypatch):
    """Return a VaultUploadService backed by an isolated god-mode local-cloud tree.

    TSA calls, overlay fan-out, and event publication are hermetic test seams;
    vault bytes, certificates, manifest mutations, and dedupe remain real.
    """
    root = tmp_path / "local_cloud"
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(root))

    async def fake_stamp_document_hash(document_hash: str, timestamp_iso: str, tsa_url: str | None = None) -> TSAResult:
        payload = json.dumps(
            {
                "type": "integration_test_timestamp",
                "document_hash": document_hash,
                "timestamp": timestamp_iso,
            }
        ).encode("utf-8")
        return TSAResult(
            timestamp_iso=timestamp_iso,
            document_hash=document_hash,
            token_b64=base64.b64encode(payload).decode("ascii"),
            tsa_backed=False,
            tsa_url=None,
            error="hermetic integration-test timestamp",
        )

    monkeypatch.setattr("app.services.storage.tsa.stamp_document_hash", fake_stamp_document_hash)

    # stub-detector: ignore -- test double skips vault overlay writes
    async def skip_overlay_write(self, *args, **kwargs):
        return None

    monkeypatch.setattr(VaultUploadService, "_create_unified_overlay", skip_overlay_write)

    # stub-detector: ignore -- test double skips event bus publishes
    async def skip_event_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(event_bus, "publish", skip_event_publish)

    return VaultUploadService(), root
