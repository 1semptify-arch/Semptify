"""Vault router security regression tests against tenant-owned vault.db state."""

import hashlib
import importlib
import json
from unittest.mock import AsyncMock

import fitz
import pytest
from sqlalchemy import select

import app.services.storage as storage_services
from app.core.capabilities import seed_capability_defaults
from app.core.cookie_auth import sign_user_id
from app.core.key_derivation import encrypt_value as _encrypt_string
from app.core.oauth_token_manager import OAuthToken, token_manager
from app.core.stateless_oauth import StatelessOAuthManager
from app.core.utc import utc_now
from app.core.vault_paths import VAULT_CERTIFICATES, VAULT_DOCUMENTS
from app.models.models import Session as SessionModel, StorageConfig, User
from app.services.storage.base import StorageFile
from app.services.vault_upload_service import VaultDocument, VaultUploadService

vault_router = importlib.import_module("app.modules.vault.router")
vault_service_module = importlib.import_module("app.services.vault_upload_service")

OWNER_USER_ID = "GUowner123"
OWNER_TOKEN = "mock_access_token"
VICTIM_USER_ID = "GUvictim12"
VICTIM_TOKEN = "victim-access-token"


class IsolatedVaultStorage:
    """One tenant's cloud storage, keyed by that tenant's access token."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.folders: set[str] = set()
        self.download_paths: list[str] = []
        self.delete_paths: list[str] = []

    @staticmethod
    def _join(destination_path: str, filename: str) -> str:
        return f"{destination_path.strip('/')}/{filename.strip('/')}" if destination_path else filename.strip("/")

    async def file_exists(self, path: str) -> bool:
        return path.strip("/") in self.files

    async def download_file(self, path: str) -> bytes:
        path = path.strip("/")
        self.download_paths.append(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def upload_file(
        self,
        file_content: bytes,
        destination_path: str,
        filename: str,
        mime_type: str,
    ) -> StorageFile:
        path = self._join(destination_path, filename)
        self.files[path] = file_content
        return StorageFile(
            id=path,
            name=filename,
            path=path,
            size=len(file_content),
            mime_type=mime_type,
            modified_at=utc_now(),
        )

    async def delete_file(self, path: str) -> bool:
        path = path.strip("/")
        self.delete_paths.append(path)
        return self.files.pop(path, None) is not None

    async def create_folder(self, path: str) -> bool:
        self.folders.add(path.strip("/"))
        return True

    async def list_files(self, path: str) -> list[StorageFile]:
        prefix = path.strip("/")
        matches = []
        for file_path, content in self.files.items():
            if prefix and file_path != prefix and not file_path.startswith(f"{prefix}/"):
                continue
            matches.append(
                StorageFile(
                    id=file_path,
                    name=file_path.rsplit("/", 1)[-1],
                    path=file_path,
                    size=len(content),
                    mime_type="application/octet-stream",
                    modified_at=utc_now(),
                )
            )
        return matches


class IsolatedVaultHarness:
    """Fresh vault service plus per-token isolated cloud providers."""

    def __init__(self):
        self.service = VaultUploadService()
        self.storages: dict[str, IsolatedVaultStorage] = {}

    def storage_for(self, access_token: str) -> IsolatedVaultStorage:
        return self.storages.setdefault(access_token, IsolatedVaultStorage())

    def provider_factory(self, provider_name: str, access_token: str | None = None, **_kwargs):
        assert provider_name == "google_drive"
        if access_token not in self.storages:
            raise AssertionError(f"unexpected provider resolution for token {access_token!r}")
        return self.storages[access_token]


@pytest.fixture
def vault_harness(monkeypatch):
    harness = IsolatedVaultHarness()
    monkeypatch.setattr(vault_router, "get_vault_service", lambda: harness.service)
    monkeypatch.setattr(vault_router, "get_provider", harness.provider_factory)
    monkeypatch.setattr(vault_service_module, "get_provider", harness.provider_factory)
    monkeypatch.setattr(storage_services, "get_provider", harness.provider_factory)
    return harness


@pytest.fixture(autouse=True)
def red_provider_validation(monkeypatch):
    validation = AsyncMock(return_value=True)
    monkeypatch.setattr(StatelessOAuthManager, "validate_token_with_provider", validation)
    return validation


async def _ensure_user_row(db_session, *, user_id: str, role: str) -> None:
    result = await db_session.execute(select(User).where(User.id == user_id))
    if result.scalar_one_or_none() is not None:
        return
    db_session.add(
        User(
            id=user_id,
            primary_provider="google_drive",
            storage_user_id=user_id,
            default_role=role,
        )
    )


async def _seed_connected_identity(db_session, *, user_id: str, role: str, access_token: str) -> None:
    await _ensure_user_row(db_session, user_id=user_id, role=role)
    db_session.add(
        SessionModel(
            user_id=user_id,
            provider="google_drive",
            access_token_encrypted=_encrypt_string(access_token, user_id),
            refresh_token_encrypted=_encrypt_string("mock_refresh_token", user_id),
            authenticated_at=utc_now(),
            last_activity=utc_now(),
        )
    )
    db_session.add(
        StorageConfig(
            user_id=user_id,
            primary_provider="google_drive",
            connected_providers="google_drive",
        )
    )
    await seed_capability_defaults(user_id, role, db_session)
    await db_session.commit()
    token_manager.store_token(
        user_id,
        OAuthToken(
            access_token=access_token,
            refresh_token="mock_refresh_token",
            expires_at=None,
            provider="google_drive",
        ),
    )


def _pdf_bytes(label: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), label)
    content = doc.tobytes()
    doc.close()
    return content


async def _seed_vault_document(
    harness: IsolatedVaultHarness,
    *,
    user_id: str,
    access_token: str,
    vault_id: str,
    filename: str,
    content: bytes,
) -> VaultDocument:
    """Write one document row into this tenant's own vault.db plus cloud bytes."""
    storage = harness.storage_for(access_token)
    storage_path = f"{VAULT_DOCUMENTS}/{vault_id}.pdf"
    certificate_id = f"cert-{vault_id}"
    sha256 = hashlib.sha256(content).hexdigest()
    storage.files[storage_path] = content
    storage.files[f"{VAULT_CERTIFICATES}/{certificate_id}.json"] = json.dumps(
        {
            "certificate_id": certificate_id,
            "sha256": sha256,
            "certified_at": utc_now().isoformat(),
            "original_filename": filename,
            "file_size": len(content),
            "request_id": f"req-{vault_id}",
            "storage_provider": "google_drive",
        }
    ).encode()

    document = VaultDocument(
        vault_id=vault_id,
        user_id=user_id,
        filename=filename,
        safe_filename=f"{vault_id}.pdf",
        mime_type="application/pdf",
        file_size=len(content),
        sha256_hash=sha256,
        storage_path=storage_path,
        storage_provider="google_drive",
        document_type="lease",
        description=None,
        tags=[],
        uploaded_at=utc_now().isoformat(),
        certificate_id=certificate_id,
        source_module="test",
    )
    await harness.service.index.add(document, access_token=access_token)
    return document


async def _manifest_document(harness: IsolatedVaultHarness, user_id: str, vault_id: str, access_token: str):
    return await harness.service.get_document(user_id, vault_id, access_token=access_token)


def _error_code(response) -> str | None:
    payload = response.json()
    detail = payload.get("detail")
    if isinstance(detail, dict):
        return detail.get("error")
    return payload.get("error")


@pytest.mark.anyio
async def test_tenant_can_delete_own_vault_document(authenticated_client, vault_harness):
    content = b"tenant-owned delete candidate"
    document = await _seed_vault_document(
        vault_harness,
        user_id=OWNER_USER_ID,
        access_token=OWNER_TOKEN,
        vault_id="doc-owner-delete",
        filename="owner-delete.pdf",
        content=content,
    )
    owner_storage = vault_harness.storage_for(OWNER_TOKEN)

    response = await authenticated_client.delete(f"/api/vault/{document.vault_id}")

    assert response.status_code == 204, response.text
    assert document.storage_path not in owner_storage.files
    assert document.storage_path in owner_storage.delete_paths
    assert await _manifest_document(vault_harness, OWNER_USER_ID, document.vault_id, OWNER_TOKEN) is None


@pytest.mark.anyio
async def test_professional_roles_cannot_delete_owned_vault_documents(client, db_session, vault_harness):
    cases = [
        ("GVadvocate", "advocate", "doc-advocate-delete"),
        ("GLlegal123", "legal", "doc-legal-delete"),
    ]

    try:
        for user_id, role, vault_id in cases:
            client.cookies.clear()
            access_token = f"{role}-access-token"
            await _seed_connected_identity(db_session, user_id=user_id, role=role, access_token=access_token)
            document = await _seed_vault_document(
                vault_harness,
                user_id=user_id,
                access_token=access_token,
                vault_id=vault_id,
                filename=f"{role}-owned-delete.pdf",
                content=f"{role}-private-content".encode(),
            )
            storage = vault_harness.storage_for(access_token)

            response = await client.delete(
                f"/api/vault/{document.vault_id}",
                cookies={"semptify_uid": sign_user_id(user_id)},
            )

            assert response.status_code == 403
            assert _error_code(response) == "vault_delete_tenant_only"
            assert document.filename not in response.text
            assert document.vault_id not in response.text
            assert document.storage_path in storage.files
            assert document.storage_path not in storage.delete_paths
            assert await _manifest_document(vault_harness, user_id, document.vault_id, access_token) is not None
    finally:
        client.cookies.clear()
        for user_id, _role, _vault_id in cases:
            token_manager.remove_token(user_id)


@pytest.mark.anyio
async def test_foreign_vault_document_cannot_download(authenticated_client, vault_harness):
    owner_document = await _seed_vault_document(
        vault_harness,
        user_id=OWNER_USER_ID,
        access_token=OWNER_TOKEN,
        vault_id="doc-owner-download",
        filename="owner-download.pdf",
        content=b"owner-visible-download",
    )
    victim_document = await _seed_vault_document(
        vault_harness,
        user_id=VICTIM_USER_ID,
        access_token=VICTIM_TOKEN,
        vault_id="doc-victim-download",
        filename="victim-download.pdf",
        content=b"victim-secret-download-bytes",
    )

    own_response = await authenticated_client.get(f"/api/vault/{owner_document.vault_id}/download")
    assert own_response.status_code == 200, own_response.text
    assert own_response.content == b"owner-visible-download"

    victim_storage = vault_harness.storage_for(VICTIM_TOKEN)
    victim_doc_downloads_before = victim_storage.download_paths.count(victim_document.storage_path)
    response = await authenticated_client.get(f"/api/vault/{victim_document.vault_id}/download")

    assert response.status_code == 404
    assert victim_document.filename not in response.text
    assert victim_document.storage_path not in response.text
    assert b"victim-secret-download-bytes" not in response.content
    assert victim_storage.download_paths.count(victim_document.storage_path) == victim_doc_downloads_before


@pytest.mark.anyio
async def test_foreign_vault_document_cannot_delete(authenticated_client, vault_harness):
    victim_document = await _seed_vault_document(
        vault_harness,
        user_id=VICTIM_USER_ID,
        access_token=VICTIM_TOKEN,
        vault_id="doc-victim-delete",
        filename="victim-delete.pdf",
        content=b"victim-delete-bytes",
    )
    victim_storage = vault_harness.storage_for(VICTIM_TOKEN)
    vault_harness.storage_for(OWNER_TOKEN)

    response = await authenticated_client.delete(f"/api/vault/{victim_document.vault_id}")

    assert response.status_code == 404
    assert victim_document.filename not in response.text
    assert victim_document.storage_path in victim_storage.files
    assert victim_document.storage_path not in victim_storage.delete_paths
    assert await _manifest_document(vault_harness, VICTIM_USER_ID, victim_document.vault_id, VICTIM_TOKEN) is not None


@pytest.mark.anyio
async def test_foreign_vault_document_cannot_preview(authenticated_client, vault_harness):
    owner_document = await _seed_vault_document(
        vault_harness,
        user_id=OWNER_USER_ID,
        access_token=OWNER_TOKEN,
        vault_id="doc-owner-preview",
        filename="owner-preview.pdf",
        content=_pdf_bytes("owner preview"),
    )
    victim_content = _pdf_bytes("victim preview")
    victim_document = await _seed_vault_document(
        vault_harness,
        user_id=VICTIM_USER_ID,
        access_token=VICTIM_TOKEN,
        vault_id="doc-victim-preview",
        filename="victim-preview.pdf",
        content=victim_content,
    )

    own_response = await authenticated_client.get(f"/api/vault/{owner_document.vault_id}/preview.png")
    assert own_response.status_code == 200, own_response.text
    assert own_response.headers["content-type"] == "image/png"

    cache_key = f"{OWNER_USER_ID}:{victim_document.vault_id}"
    vault_router._preview_store_bytes(cache_key, victim_content)
    try:
        response = await authenticated_client.get(f"/api/vault/{victim_document.vault_id}/preview.png")
    finally:
        vault_router._preview_bytes_cache.pop(cache_key, None)

    assert response.status_code == 404
    assert victim_document.filename not in response.text
    assert victim_document.storage_path not in response.text
    assert not response.content.startswith(b"\x89PNG")


@pytest.mark.anyio
async def test_foreign_vault_document_cannot_read_certificate(authenticated_client, vault_harness):
    owner_document = await _seed_vault_document(
        vault_harness,
        user_id=OWNER_USER_ID,
        access_token=OWNER_TOKEN,
        vault_id="doc-owner-certificate",
        filename="owner-certificate.pdf",
        content=b"owner-certificate-content",
    )
    victim_document = await _seed_vault_document(
        vault_harness,
        user_id=VICTIM_USER_ID,
        access_token=VICTIM_TOKEN,
        vault_id="doc-victim-certificate",
        filename="victim-certificate.pdf",
        content=b"victim-certificate-content",
    )

    own_response = await authenticated_client.get(f"/api/vault/{owner_document.vault_id}/certificate")
    assert own_response.status_code == 200, own_response.text
    assert own_response.json()["sha256_hash"] == owner_document.sha256_hash
    assert own_response.json()["original_filename"] == owner_document.filename

    victim_storage = vault_harness.storage_for(VICTIM_TOKEN)
    victim_cert_path = f"{VAULT_CERTIFICATES}/{victim_document.certificate_id}.json"
    victim_cert_downloads_before = victim_storage.download_paths.count(victim_cert_path)
    response = await authenticated_client.get(f"/api/vault/{victim_document.vault_id}/certificate")

    assert response.status_code == 404
    assert victim_document.filename not in response.text
    assert victim_document.certificate_id not in response.text
    assert victim_document.sha256_hash not in response.text
    assert victim_storage.download_paths.count(victim_cert_path) == victim_cert_downloads_before
