"""Regression coverage for vault.db storage-resolution exception logging."""

import logging

import pytest

from app.services.vault_upload_service import VaultUploadService

OWNER = "GUtest1234"
PROVIDER_HOST = "storage-provider.invalid"
PROVIDER_PATH = "/tenant-private-path/vault.db"
PROVIDER_ENDPOINT = f"https://{PROVIDER_HOST}{PROVIDER_PATH}"
PROVIDER_CREDENTIAL_DETAIL = "credential-debug-material"
PROVIDER_FAILURE_TEXT = f"GET {PROVIDER_ENDPOINT} failed with {PROVIDER_CREDENTIAL_DETAIL}"


def _assert_class_only_storage_resolution_log(caplog, marker: str) -> None:
    messages = [record.getMessage() for record in caplog.records]
    matching = [message for message in messages if marker in message]
    assert len(matching) == 1

    log_line = matching[0]
    assert "error_id=" in log_line
    assert "exception_type=RuntimeError" in log_line

    emitted = "\n".join(messages)
    assert PROVIDER_ENDPOINT not in emitted
    assert PROVIDER_HOST not in emitted
    assert PROVIDER_PATH not in emitted
    assert PROVIDER_CREDENTIAL_DETAIL not in emitted


@pytest.mark.anyio
async def test_manifest_read_token_resolution_failure_is_class_only(monkeypatch, caplog):
    """A failed user-context lookup during a manifest read cannot leak provider details."""
    import app.core.user_context as user_context

    async def fail_context_lookup(_user_id):
        raise RuntimeError(PROVIDER_FAILURE_TEXT)

    monkeypatch.setattr(user_context, "build_context_for_user_id", fail_context_lookup)
    service = VaultUploadService()

    with caplog.at_level(logging.DEBUG, logger="app.services.vault_upload_service"):
        documents = await service.get_user_documents(OWNER)

    assert documents == []
    _assert_class_only_storage_resolution_log(
        caplog,
        "vault manifest token resolution failed",
    )


@pytest.mark.anyio
async def test_manifest_read_provider_construction_failure_is_class_only(monkeypatch, caplog):
    """A provider-construction error during a manifest read stays class-only."""

    def fail_provider_construction(_provider_name, **_kwargs):
        raise RuntimeError(PROVIDER_FAILURE_TEXT)

    monkeypatch.setattr(
        "app.services.vault_upload_service.get_provider",
        fail_provider_construction,
    )
    service = VaultUploadService()

    with caplog.at_level(logging.DEBUG, logger="app.services.vault_upload_service"):
        documents = await service.get_user_documents(
            OWNER,
            access_token="synthetic-access-token",
            storage_provider="google_drive",
        )

    assert documents == []
    _assert_class_only_storage_resolution_log(
        caplog,
        "vault manifest provider resolution failed",
    )
