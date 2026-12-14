"""Verdict tests for app.modules.onboarding.vault_check.run_vault_verification.

Covers the 4-check gate (token_usable, folder_tree, test_file_present,
overlay_created) after the extraction_ran check was removed — a vault must
reach "active" with no DocumentIntakeEngine record at all.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


def _doc():
    return SimpleNamespace(
        vault_id="vault-1",
        safe_filename="lease.pdf",
        filename="lease.pdf",
        storage_path="Vault/documents/lease.pdf",
        sha256_hash="abc123",
        registry_id="reg-1",
        integrity_status="verified",
        mime_type="application/pdf",
    )


def _patch_stack(token_expired=False):
    """Context manager patching every external dependency the gate touches."""
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        client = MagicMock()
        client.list_files = AsyncMock(return_value=[{"name": "lease.pdf"}])

        token = MagicMock()
        token.is_expired.return_value = token_expired

        session = {"access_token": "tok", "refresh_token": "ref"}
        spec = SimpleNamespace(all_folders=["Semptify5.0", "Semptify5.0/Vault"])

        svc = MagicMock()
        svc.get_user_documents = AsyncMock(return_value=[_doc()])

        manager = MagicMock()
        manager.get_overlays = AsyncMock(return_value=SimpleNamespace(overlays=[{"id": 1}]))

        with (
            patch("app.modules.storage.router.get_valid_session", new=AsyncMock(return_value=session)),
            patch("app.core.oauth_token_manager.OAuthToken.from_dict", return_value=token),
            patch("app.sdk.vault.VaultClient", return_value=client),
            patch("app.modules.onboarding.role_config.vault_spec_for_role", return_value=spec),
            patch("app.services.vault_upload_service.VaultUploadService", return_value=svc),
            patch("app.services.storage.get_provider", return_value=MagicMock()),
            patch(
                "app.services.unified_overlay_manager.get_unified_overlay_manager",
                new=AsyncMock(return_value=manager),
            ),
        ):
            yield

    return _ctx()


async def test_check_names_has_four_checks_no_extraction():
    from app.modules.onboarding.vault_check import CHECK_NAMES

    assert CHECK_NAMES == ("token_usable", "folder_tree", "test_file_present", "overlay_created")
    assert "extraction_ran" not in CHECK_NAMES


async def test_verdict_active_with_all_checks_passing():
    from app.modules.onboarding.vault_check import run_vault_verification

    with _patch_stack():
        verdict = await run_vault_verification(
            None,
            "GUtest1234",
            access_token="tok",
            provider_name="google_drive",
            role_type="tenant",
            target_doc=_doc(),
        )

    assert verdict["verdict"] == "active"
    assert verdict["failed_check"] is None
    for name in ("token_usable", "folder_tree", "test_file_present", "overlay_created"):
        assert verdict["checks"][name]["status"] == "pass", verdict["checks"][name]
    assert "extraction_ran" not in verdict["checks"]


async def test_verdict_active_without_target_doc_uses_index():
    """doc=None falls back to the vault index; still reaches active."""
    from app.modules.onboarding.vault_check import run_vault_verification

    with _patch_stack():
        verdict = await run_vault_verification(
            None,
            "GUtest1234",
            access_token="tok",
            provider_name="google_drive",
            role_type="tenant",
            target_doc=None,
        )

    assert verdict["verdict"] == "active"
    assert verdict["doc"].safe_filename == "lease.pdf"


async def test_verdict_failed_names_first_failing_check():
    from app.modules.onboarding.vault_check import run_vault_verification

    with _patch_stack(token_expired=True):
        verdict = await run_vault_verification(
            None,
            "GUtest1234",
            access_token="tok",
            provider_name="google_drive",
            role_type="tenant",
            target_doc=_doc(),
        )

    assert verdict["verdict"] == "failed"
    assert verdict["failed_check"] == "token_usable"
    assert verdict["checks"]["token_usable"]["status"] == "fail"
