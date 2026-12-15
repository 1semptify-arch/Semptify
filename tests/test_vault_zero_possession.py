"""Zero-possession structural invariants — task-fb55bc26 teardown.

These probes encode the guarantees the vault-index teardown exists for:

1. NO server-side resolution: a service instance whose process memory has no
   owner hint cannot resolve an ownerless vault_id — even when the document
   physically exists in the tree. There is no server index to consult, so
   there is nothing to fall back on.
2. Onboarding shim is process-local and ephemeral: read-after-upload through
   the SAME service instance resolves through the ephemeral owner hint (this
   is the only reason the NO-TOUCH onboarding module keeps working).
3. Owner isolation is token-gated: a cloud-parseable owner whose token
   cannot be resolved gets NO storage and NO local fallback — the vault is
   simply unavailable. In production this is what makes one tenant's vault
   unreachable by anyone holding only their own credentials.
"""

import logging

import pytest

OWNER_A = "GUownerAA1"
OWNER_B = "GUownerBB2"


@pytest.fixture
def godmode_tree(tmp_path, monkeypatch):
    """Point the god-mode local-disk vault at an isolated tmp tree."""
    monkeypatch.setenv("SEMPTIFY_LOCAL_STORAGE_ROOT", str(tmp_path / "local_cloud"))
    return tmp_path


async def _upload(service, user_id: str, filename: str = "probe.txt") -> str:
    from app.services.storage.local_disk import DEV_TOKEN

    doc = await service.upload(
        user_id=user_id,
        filename=filename,
        content=b"zero-possession probe content",
        mime_type="text/plain",
        storage_provider="google_drive",
        access_token=DEV_TOKEN,
        source_module="test",
    )
    return doc.vault_id


async def _seed_user_token(user_id: str) -> None:
    """Seed the DB session rows + in-memory token the token-resolution chain needs.

    Ownerless reads carry no explicit token — the service must resolve one
    through build_context_for_user_id, exactly like production onboarding.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as _encrypt_string
    from app.core.oauth_token_manager import OAuthToken, token_manager
    from app.core.utc import utc_now
    from app.models.models import Session as SessionModel, StorageConfig, User
    from app.services.storage.local_disk import DEV_TOKEN

    factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    async with factory() as session:
        session.add(
            User(
                id=user_id,
                primary_provider="google_drive",
                storage_user_id=user_id,
                default_role="user",
            )
        )
        session.add(
            SessionModel(
                user_id=user_id,
                provider="google_drive",
                access_token_encrypted=_encrypt_string(DEV_TOKEN, user_id),
                refresh_token_encrypted=_encrypt_string("mock_refresh", user_id),
                authenticated_at=utc_now(),
                last_activity=utc_now(),
            )
        )
        session.add(
            StorageConfig(
                user_id=user_id,
                primary_provider="google_drive",
                connected_providers="google_drive",
            )
        )
        from app.core.capabilities import seed_capability_defaults

        await seed_capability_defaults(user_id, "user", session)
        await session.commit()

    token_manager.store_token(
        user_id,
        OAuthToken(
            access_token=DEV_TOKEN,
            refresh_token="mock_refresh",
            expires_at=None,
            provider="google_drive",
        ),
    )


@pytest.mark.anyio
async def test_ownerless_read_after_upload_resolves_through_ephemeral_hint(godmode_tree):
    """Same-process ownerless read works — the shim exists for onboarding."""
    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.vault_upload_service import VaultUploadService

    service = VaultUploadService()
    vault_id = await _upload(service, OWNER_A)
    # Ownerless reads carry no token — the service resolves one through the
    # owner's session, exactly like production onboarding.
    await _seed_user_token(OWNER_A)

    # Ownerless form: one positional arg. Resolves ONLY because upload() just
    # remembered the owner in this process's ephemeral hint table.
    content = await service.get_document_content(vault_id)
    assert content == b"zero-possession probe content"

    # Canonical owner-scoped read resolves independent of hints.
    content = await service.get_document_content(OWNER_A, vault_id, access_token=DEV_TOKEN)
    assert content == b"zero-possession probe content"


@pytest.mark.anyio
async def test_godmode_cloud_provider_download_does_not_try_path_as_provider_id(godmode_tree, caplog):
    """God-mode local ids are vault paths, not opaque cloud provider ids."""
    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.vault_upload_service import VaultUploadService

    service = VaultUploadService()
    vault_id = await _upload(service, OWNER_A, filename="godmode-download.txt")
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger="app.services.vault_upload_service"):
        content = await service.get_document_content(OWNER_A, vault_id, access_token=DEV_TOKEN)

    assert content == b"zero-possession probe content"
    noisy_id_attempts = [
        record
        for record in caplog.records
        if record.name == "app.services.vault_upload_service"
        and "Download attempt failed" in record.getMessage()
        and "method=by_id" in record.getMessage()
    ]
    assert noisy_id_attempts == []


@pytest.mark.anyio
async def test_cloud_provider_download_prefers_opaque_id_then_falls_back_to_path(monkeypatch):
    """Opaque cloud ids still use the id: form before the storage-path fallback."""
    from app.core.vault_paths import VAULT_DOCUMENTS
    from app.services import vault_upload_service as service_module
    from app.services.vault_upload_service import VaultDocument, VaultUploadService

    storage_path = f"{VAULT_DOCUMENTS}/doc_cloud123.txt"

    class OpaqueIdStorage:
        provider_name = "google_drive"
        supports_file_id_download = True

        def __init__(self):
            self.downloads = []

        async def download_file(self, path):
            self.downloads.append(path)
            if path == storage_path:
                return b"cloud fallback content"
            raise FileNotFoundError(path)

    service = VaultUploadService()
    doc = VaultDocument(
        vault_id="doc_cloud123",
        user_id=OWNER_A,
        filename="cloud.txt",
        safe_filename="doc_cloud123.txt",
        sha256_hash="abc123",
        file_size=22,
        mime_type="text/plain",
        document_type=None,
        description=None,
        tags=[],
        storage_path=storage_path,
        storage_provider="google_drive",
        provider_file_id="opaque-provider-id",
    )

    async def fake_index_get(owner_user_id, vault_id, **kwargs):
        return doc

    storage = OpaqueIdStorage()
    monkeypatch.setattr(service.index, "get", fake_index_get)
    monkeypatch.setattr(service_module, "get_provider", lambda provider_name, access_token: storage)

    content = await service.get_document_content(OWNER_A, doc.vault_id, access_token="real-cloud-token")

    assert content == b"cloud fallback content"
    assert storage.downloads == ["id:opaque-provider-id", doc.storage_path]


@pytest.mark.anyio
async def test_ownerless_read_without_hint_resolves_nothing(godmode_tree):
    """A fresh service instance has no hint table — and no server index.

    This is the core zero-possession proof: the document bytes exist in the
    tree, the vault.db row exists in the tree, but nothing server-side can
    connect vault_id to owner, so the ownerless read returns nothing.
    """
    from app.services.vault_upload_service import VaultUploadService

    writer = VaultUploadService()
    vault_id = await _upload(writer, OWNER_A)

    fresh = VaultUploadService()
    assert await fresh.get_document_content(vault_id) is None
    assert await fresh.get_document(vault_id) is None

    # The canonical owner-scoped read on the same fresh instance DOES work —
    # proving the failure above is the missing owner binding, not a broken tree.
    from app.services.storage.local_disk import DEV_TOKEN

    doc = await fresh.get_document(OWNER_A, vault_id, access_token=DEV_TOKEN)
    assert doc is not None
    assert doc.vault_id == vault_id


@pytest.mark.anyio
async def test_unresolvable_owner_token_means_vault_unavailable(godmode_tree):
    """Cloud-parseable owner without a resolvable token gets no storage.

    OWNER_B has no session, no stored token, nothing. Storage resolution
    must NOT fall back to the server-local tree for a cloud-parseable user
    id — a missing token means the tenant vault is unavailable, full stop.
    """
    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.vault_upload_service import VaultUploadService

    service = VaultUploadService()
    vault_id = await _upload(service, OWNER_A)

    # B is cloud-parseable (GU prefix) but has no token anywhere in the system.
    doc = await service.get_document(OWNER_B, vault_id)
    assert doc is None
    content = await service.get_document_content(OWNER_B, vault_id)
    assert content is None
    listing = await service.get_user_documents(OWNER_B)
    assert listing == []

    # Sanity: the owner's own tokenized read still works — the tree is fine,
    # it is B's resolution that is empty.
    doc = await service.get_document(OWNER_A, vault_id, access_token=DEV_TOKEN)
    assert doc is not None
