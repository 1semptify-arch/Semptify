"""Regression coverage for the external Python SDK auth/API contract repair.

Pins the coordinated task-921f00c8 invariants:
  - neither SDK surface ever emits a raw unsigned ``semptify_uid`` cookie
  - server-issued signed cookies pass through and are captured from Set-Cookie
  - auth helpers use the real /storage/* endpoints (no /api/auth/* fiction)
  - error mapping constructs typed exceptions without TypeError
  - document/vault delete, download, and list target live routes only
  - removed legacy helpers fail honestly without any network call
  - the external module vault facade enforces the Semptify5.0/Vault boundary,
    translates facade paths to the internal (subfolder, filename) shape, and
    never exposes hidden .semptify system material
"""

from datetime import UTC

import httpx
import pytest

import semptify_sdk
from sdk.auth import AuthClient as ModularAuthClient
from sdk.base import BaseClient as ModularBaseClient
from sdk.client import SemptifyClient as ModularSemptifyClient
from sdk.documents import DocumentClient as ModularDocumentClient
from sdk.exceptions import UnsupportedOperationError as ModularUnsupportedOperationError
from sdk.vault import VaultClient as ModularVaultClient

SIGNED_COOKIE = "GUabc123456789.deadbeef0123456789abcdef"
USER_ID = "GUabc123456789"


def _attach_mock(client, handler) -> list:
    """Attach a recording mock transport to a BaseClient-shaped instance."""
    seen = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client.client = httpx.Client(transport=httpx.MockTransport(recording_handler), base_url="http://testserver")
    return seen


def _json_response(status: int, payload) -> httpx.Response:
    return httpx.Response(status, json=payload)


# =============================================================================
# Cookie auth invariants — both SDK surfaces
# =============================================================================


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularBaseClient(base_url="http://testserver", user_id=USER_ID),
        lambda: semptify_sdk.BaseClient(base_url="http://testserver", user_id=USER_ID),
    ],
)
def test_raw_user_id_is_never_sent_as_auth_cookie(client_factory):
    client = client_factory()
    assert client._get_cookies() == {}

    seen = _attach_mock(client, lambda request: _json_response(200, {"ok": True}))
    client.get("/anything")

    assert seen[0].headers.get("cookie") is None


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularBaseClient(base_url="http://testserver", signed_cookie=SIGNED_COOKIE),
        lambda: semptify_sdk.BaseClient(base_url="http://testserver", signed_cookie=SIGNED_COOKIE),
    ],
)
def test_signed_cookie_passes_through_verbatim(client_factory):
    client = client_factory()
    assert client.user_id == USER_ID  # derived from the signed cookie prefix

    seen = _attach_mock(client, lambda request: _json_response(200, {"ok": True}))
    client.get("/anything")

    assert f"semptify_uid={SIGNED_COOKIE}" in seen[0].headers.get("cookie", "")


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda value: ModularBaseClient(base_url="http://testserver", signed_cookie=value),
        lambda value: semptify_sdk.BaseClient(base_url="http://testserver", signed_cookie=value),
    ],
)
def test_unsigned_cookie_shape_is_rejected(client_factory):
    with pytest.raises(ValueError, match="raw user ID is not authentication"):
        client_factory(USER_ID)  # no signature segment at all


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularBaseClient(base_url="http://testserver"),
        lambda: semptify_sdk.BaseClient(base_url="http://testserver"),
    ],
)
def test_set_signed_cookie_updates_live_client_jar(client_factory):
    client = client_factory()
    seen = _attach_mock(client, lambda request: _json_response(200, {"ok": True}))

    client.set_signed_cookie(SIGNED_COOKIE)
    client.get("/anything")
    assert f"semptify_uid={SIGNED_COOKIE}" in seen[-1].headers.get("cookie", "")

    client.set_signed_cookie(None)
    client.get("/anything")
    assert seen[-1].headers.get("cookie") is None


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularBaseClient(base_url="http://testserver"),
        lambda: semptify_sdk.BaseClient(base_url="http://testserver"),
    ],
)
def test_set_user_id_does_not_authenticate(client_factory):
    client = client_factory()
    client.set_user_id(USER_ID)
    assert client._get_cookies() == {}


# =============================================================================
# Auth endpoint usage
# =============================================================================


def _auth_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/storage/providers/json":
        return _json_response(
            200,
            {
                "providers": [
                    {"id": "google_drive", "name": "Google Drive", "icon": "google", "connected": False}
                ]
            },
        )
    if path.startswith("/storage/auth/"):
        return httpx.Response(302, headers={"location": "https://accounts.google.com/o/oauth2/auth?x=1"})
    if path.startswith("/storage/callback/"):
        # The real callback returns HTML and proves success via Set-Cookie.
        html = "<html><head><meta http-equiv='refresh' content='0;url=/'></head></html>"
        return httpx.Response(
            200,
            text=html,
            headers={"set-cookie": f"semptify_uid={SIGNED_COOKIE}; Path=/; SameSite=lax"},
        )
    if path == "/storage/session/status":
        return _json_response(
            200,
            {
                "has_session": True,
                "is_valid": True,
                "user_id": USER_ID,
                "provider": "google_drive",
                "role": "user",
                "has_storage": True,
            },
        )
    if path == "/storage/session":
        return _json_response(
            200,
            {
                "authenticated": True,
                "user_id": USER_ID,
                "provider": "google_drive",
                "role": "user",
            },
        )
    if path == "/storage/validate":
        return _json_response(200, {"valid": True})
    if path == "/storage/logout":
        return _json_response(200, {"success": True})
    return _json_response(404, {"detail": f"no such route {path}"})


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularAuthClient(base_url="http://testserver"),
        lambda: semptify_sdk.AuthClient(base_url="http://testserver"),
    ],
)
def test_auth_helpers_use_live_storage_endpoints(client_factory):
    client = client_factory()
    seen = _attach_mock(client, _auth_handler)

    providers = client.get_providers()
    assert providers[0].id == "google_drive"

    url = client.get_auth_url("google_drive")
    assert url.startswith("https://accounts.google.com")

    assert client.validate_session() is True
    assert client.logout() is True

    paths = [request.url.path for request in seen]
    assert "/storage/providers/json" in paths
    assert "/storage/auth/google_drive" in paths
    assert "/storage/validate" in paths
    assert "/storage/logout" in paths
    assert not any(path.startswith("/api/auth/") for path in paths)


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularAuthClient(base_url="http://testserver"),
        lambda: semptify_sdk.AuthClient(base_url="http://testserver"),
    ],
)
def test_complete_oauth_captures_server_signed_cookie_from_html_callback(client_factory):
    client = client_factory()
    seen = _attach_mock(client, _auth_handler)

    user = client.complete_oauth("google_drive", code="authcode", state="state123")

    assert user.user_id == USER_ID
    assert user.provider == "google_drive"
    assert client.signed_cookie == SIGNED_COOKIE

    # The follow-up session lookup must carry the signed cookie the server issued.
    session_requests = [r for r in seen if r.url.path == "/storage/session/status"]
    assert session_requests, "complete_oauth must confirm identity via /storage/session/status"
    assert f"semptify_uid={SIGNED_COOKIE}" in session_requests[0].headers.get("cookie", "")


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularAuthClient(base_url="http://testserver"),
        lambda: semptify_sdk.AuthClient(base_url="http://testserver"),
    ],
)
def test_complete_oauth_without_issued_cookie_fails(client_factory):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/storage/callback/"):
            return httpx.Response(200, text="<html>no cookie issued</html>")
        return _json_response(404, {"detail": "unexpected"})

    client = client_factory()
    _attach_mock(client, handler)

    with pytest.raises(Exception) as excinfo:
        client.complete_oauth("google_drive", code="consumed", state="consumed")
    assert "signed semptify_uid cookie" in str(excinfo.value)


@pytest.mark.parametrize(
    "client_factory",
    [
        lambda: ModularAuthClient(base_url="http://testserver"),
        lambda: semptify_sdk.AuthClient(base_url="http://testserver"),
    ],
)
def test_switch_role_fails_without_network_call(client_factory):
    client = client_factory()
    seen = _attach_mock(client, lambda request: _json_response(500, {"detail": "must not be called"}))

    with pytest.raises(Exception) as excinfo:
        client.switch_role("admin")

    assert "no live server endpoint" in str(excinfo.value)
    assert seen == []


def test_modular_main_client_validate_session_uses_user_id_attribute():
    """Regression: validate_session used to read UserInfo.id (AttributeError)."""
    client = ModularSemptifyClient("http://testserver", signed_cookie=SIGNED_COOKIE)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _auth_handler(request)

    client._client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver")
    assert client.validate_session() is True
    assert client.user_id == USER_ID


# =============================================================================
# Error mapping — constructors must not raise TypeError
# =============================================================================


def _error_response(request: httpx.Request) -> httpx.Response:
    status = int(request.url.path.strip("/").split("/")[-1])
    if status == 401:
        return _json_response(401, {"detail": {"error": "auth_required", "message": "sign in"}})
    if status == 403:
        return _json_response(
            403,
            {"detail": {"error": "vault_delete_tenant_only", "message": "tenant only"}},
        )
    if status == 404:
        return _json_response(404, {"detail": "Document not found"})
    if status == 422:
        return _json_response(422, {"detail": [{"loc": ["body", "x"], "msg": "required"}]})
    if status == 429:
        return httpx.Response(429, json={"detail": "slow down"}, headers={"retry-after": "17"})
    if status == 502:
        return _json_response(502, {"detail": "Document storage delete could not be verified"})
    if status == 410:  # storage_required carrier for the test
        return _json_response(
            403,
            {
                "detail": {
                    "error": "storage_required",
                    "message": "connect storage",
                    "redirect_url": "/storage/providers",
                }
            },
        )
    return _json_response(500, {"detail": "boom"})


@pytest.mark.parametrize(
    "base_module",
    ["modular", "monolith"],
)
def test_error_mapping_constructs_typed_exceptions(base_module):
    if base_module == "modular":
        from sdk import exceptions as exc

        client = ModularBaseClient(base_url="http://testserver")
    else:
        exc = semptify_sdk
        client = semptify_sdk.BaseClient(base_url="http://testserver")

    _attach_mock(client, _error_response)

    with pytest.raises(exc.AuthenticationError) as err401:
        client.get("/x/401")
    assert err401.value.status_code == 401
    assert "sign in" in err401.value.message

    with pytest.raises(exc.SemptifyPermissionError) as err403:
        client.get("/x/403")
    assert err403.value.status_code == 403
    assert "tenant only" in err403.value.message

    with pytest.raises(exc.NotFoundError) as err404:
        client.get("/x/404")
    assert err404.value.status_code == 404
    assert "Document not found" in err404.value.message

    with pytest.raises(exc.ValidationError) as err422:
        client.get("/x/422")
    assert err422.value.status_code == 422
    assert err422.value.errors[0]["loc"] == ["body", "x"]

    with pytest.raises(exc.RateLimitError) as err429:
        client.get("/x/429")
    assert err429.value.retry_after == 17

    with pytest.raises(exc.ServerError) as err502:
        client.get("/x/502")
    assert err502.value.status_code == 502

    with pytest.raises(exc.StorageRequiredError) as err_storage:
        client.get("/x/410")
    assert err_storage.value.redirect_url == "/storage/providers"
    assert err_storage.value.status_code == 403


# =============================================================================
# Document and vault route contracts
# =============================================================================


def _vault_doc_payload(doc_id: str = "vault123") -> dict:
    return {
        "id": doc_id,
        "filename": "stored-lease.pdf",
        "original_filename": "lease.pdf",
        "file_size": 100,
        "mime_type": "application/pdf",
        "sha256_hash": "abc",
        "certificate_id": "cert1",
        "uploaded_at": "2026-12-12T12:00:00+00:00",
        "document_type": "lease",
        "storage_provider": "local",
        "storage_path": "Semptify5.0/Vault/documents/stored-lease.pdf",
        "processed": False,
    }


def _document_vault_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if request.method == "DELETE" and path == "/api/vault/vault123":
        return httpx.Response(204)
    if request.method == "GET" and path == "/api/documents/vault123/download":
        return httpx.Response(200, content=b"pdf-bytes")
    if request.method == "GET" and path == "/api/documents/missing/download":
        return _json_response(404, {"detail": "Document not found"})
    if request.method == "GET" and path == "/api/vault/vault123/download":
        return httpx.Response(200, content=b"vault-bytes")
    if request.method == "GET" and path == "/api/vault/":
        return _json_response(
            200,
            {"documents": [_vault_doc_payload()], "total": 1, "storage_provider": "local"},
        )
    if request.method == "POST" and path == "/api/vault/upload":
        return httpx.Response(201, json=_vault_doc_payload())
    return _json_response(404, {"detail": f"no such route {path}"})


@pytest.mark.parametrize(
    "flavor", ["modular", "monolith"]
)
def test_document_delete_targets_vault_route_without_recursion(flavor):
    if flavor == "modular":
        client = ModularDocumentClient(base_url="http://testserver")
        delete_call = lambda: client.delete_document("vault123")  # noqa: E731
    else:
        client = semptify_sdk.DocumentClient(base_url="http://testserver")
        delete_call = lambda: client.delete("vault123")  # noqa: E731

    seen = _attach_mock(client, _document_vault_handler)
    assert delete_call() is True

    assert len(seen) == 1, "delete must issue exactly one request (no recursion)"
    assert seen[0].method == "DELETE"
    assert seen[0].url.path == "/api/vault/vault123"
    assert seen[0].url.path != "/api/documents/vault123"


@pytest.mark.parametrize(
    "flavor", ["modular", "monolith"]
)
def test_document_download_raises_mapped_errors_instead_of_returning_error_body(flavor):
    if flavor == "modular":
        from sdk.exceptions import NotFoundError

        client = ModularDocumentClient(base_url="http://testserver")
    else:
        NotFoundError = semptify_sdk.NotFoundError
        client = semptify_sdk.DocumentClient(base_url="http://testserver")

    _attach_mock(client, _document_vault_handler)

    assert client.download("vault123") == b"pdf-bytes"
    with pytest.raises(NotFoundError):
        client.download("missing")


@pytest.mark.parametrize(
    "flavor", ["modular", "monolith"]
)
def test_vault_client_uses_live_document_routes(flavor, tmp_path):
    if flavor == "modular":
        client = ModularVaultClient(base_url="http://testserver")
    else:
        client = semptify_sdk.VaultClient(base_url="http://testserver")

    seen = _attach_mock(client, _document_vault_handler)

    source = tmp_path / "lease.pdf"
    source.write_bytes(b"%PDF-1.4 fake")
    uploaded = client.upload(source, document_type="lease", tags=["housing"])
    assert uploaded.id == "vault123"
    assert uploaded.original_filename == "lease.pdf"
    assert uploaded.uploaded_at is not None

    listed = client.list_files()
    assert len(listed) == 1
    assert listed[0].certificate_id == "cert1"

    assert client.download("vault123") == b"vault-bytes"
    assert client.delete("vault123") is True

    paths = [(request.method, request.url.path) for request in seen]
    assert ("POST", "/api/vault/upload") in paths
    assert ("GET", "/api/vault/") in paths
    assert ("GET", "/api/vault/vault123/download") in paths
    assert ("DELETE", "/api/vault/vault123") in paths
    # None of the fictional legacy item routes may appear.
    assert not any("/api/vault/items" in path for _, path in paths)


def test_removed_vault_item_surface_is_gone_from_both_clients():
    for client_class in (ModularVaultClient, semptify_sdk.VaultClient):
        for legacy in ("add_item", "get_item", "list_items", "delete_item", "grant_access", "get_audit_log", "get_stats", "lock", "unlock"):
            assert not hasattr(client_class, legacy), f"{client_class.__name__}.{legacy} must stay removed"


@pytest.mark.parametrize(
    "method_name,args",
    [
        ("get_intake_status", ("doc1",)),
        ("get_critical_issues", ()),
        ("get_upcoming_deadlines", ()),
    ],
)
def test_legacy_intake_helpers_fail_without_network_call(method_name, args):
    client = ModularDocumentClient(base_url="http://testserver")
    seen = _attach_mock(client, lambda request: _json_response(500, {"detail": "must not be called"}))

    with pytest.raises(ModularUnsupportedOperationError):
        getattr(client, method_name)(*args)
    assert seen == []


# =============================================================================
# External module vault facade
# =============================================================================


class RecordingStorageProvider:
    """Dict-backed recording storage provider (stateful fake, not a stub)."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.created_folders: list[str] = []
        self.calls: list[tuple] = []
        self.connected = True

    async def create_folder(self, path: str) -> bool:
        self.created_folders.append(path)
        return True

    async def file_exists(self, path: str) -> bool:
        return path in self.files or path in self.created_folders

    async def is_connected(self) -> bool:
        return self.connected

    async def upload_file(self, file_content, destination_path, filename, mime_type=None):
        self.calls.append(("upload_file", destination_path, filename))
        self.files[f"{destination_path}/{filename}"] = file_content
        return {"path": f"{destination_path}/{filename}", "size": len(file_content)}

    async def download_file(self, file_path: str) -> bytes:
        self.calls.append(("download_file", file_path))
        return self.files.get(file_path, b"")

    async def delete_file(self, file_path: str) -> bool:
        self.calls.append(("delete_file", file_path))
        return self.files.pop(file_path, None) is not None

    async def list_files(self, folder_path: str, recursive: bool = False):
        from datetime import datetime

        from app.services.storage.base import StorageFile

        self.calls.append(("list_files", folder_path))
        entries = []
        prefix = folder_path.rstrip("/") + "/"
        for path in sorted(self.files):
            if path.startswith(prefix) and "/" not in path[len(prefix):]:
                entries.append(
                    StorageFile(
                        id=path,
                        name=path.rsplit("/", 1)[-1],
                        path=path,
                        size=len(self.files[path]),
                        mime_type="application/octet-stream",
                        modified_at=datetime.now(UTC),
                    )
                )
        # Also expose direct child folder entries so hidden-folder filtering
        # can be proven against realistic provider output.
        folders = set()
        for path in self.files:
            if path.startswith(prefix):
                remainder = path[len(prefix):]
                if "/" in remainder:
                    folders.add(remainder.split("/", 1)[0])
        for folder in sorted(folders):
            entries.append(
                StorageFile(
                    id=f"{prefix}{folder}",
                    name=folder,
                    path=f"{prefix}{folder}",
                    size=0,
                    mime_type="",
                    modified_at=datetime.now(UTC),
                    is_folder=True,
                )
            )
        return entries


def _external_vault(monkeypatch):
    from app.sdk.external.context import ExternalModuleContext
    from app.sdk.external.permissions import Permission, PermissionSet
    from app.sdk.external.vault_client import VaultClient as ExternalVaultClient
    from app.sdk.vault import TENANT_VAULT

    storage = RecordingStorageProvider()
    monkeypatch.setattr(
        "app.services.storage.get_provider",
        lambda provider_name, access_token=None, **kwargs: storage,
    )
    ctx = ExternalModuleContext(
        module_name="test_module",
        vendor="test_vendor",
        user_id=USER_ID,
        permissions=PermissionSet([Permission.VAULT_READ.value, Permission.VAULT_WRITE.value]),
    )
    client = ExternalVaultClient(
        ctx=ctx,
        provider="google_drive",
        access_token="token",
        folder_spec=TENANT_VAULT,
    )
    return client, storage


async def test_external_facade_translates_canonical_paths_to_subfolder_filename(monkeypatch):
    client, storage = _external_vault(monkeypatch)

    await client.upload_file("Semptify5.0/Vault/documents/lease.pdf", b"lease-bytes")
    await client.read_file("Semptify5.0/Vault/documents/lease.pdf")
    await client.delete_file("Semptify5.0/Vault/documents/lease.pdf")

    upload_calls = [c for c in storage.calls if c[0] == "upload_file"]
    download_calls = [c for c in storage.calls if c[0] == "download_file"]
    delete_calls = [c for c in storage.calls if c[0] == "delete_file"]

    assert upload_calls == [("upload_file", "Semptify5.0/Vault/documents", "lease.pdf")]
    assert download_calls == [("download_file", "Semptify5.0/Vault/documents/lease.pdf")]
    assert delete_calls == [("delete_file", "Semptify5.0/Vault/documents/lease.pdf")]
    # Non-recursive: exactly one delete call for exactly one file path.
    assert len(delete_calls) == 1


async def test_external_facade_accepts_vault_relative_paths_and_root_files(monkeypatch):
    client, storage = _external_vault(monkeypatch)

    await client.upload_file("documents/notice.pdf", b"notice")
    await client.upload_file("rootfile.txt", b"root")

    upload_calls = [c for c in storage.calls if c[0] == "upload_file"]
    assert upload_calls[0] == ("upload_file", "Semptify5.0/Vault/documents", "notice.pdf")
    # A root-level file resolves to the vault root with no double slash.
    assert upload_calls[1] == ("upload_file", "Semptify5.0/Vault", "rootfile.txt")


async def test_external_facade_rejects_paths_outside_vault_root(monkeypatch):
    client, storage = _external_vault(monkeypatch)

    with pytest.raises(PermissionError):
        await client.read_file("Semptify5.0/.semptify/auth/token.enc")
    with pytest.raises(PermissionError):
        await client.list_files("Semptify5.0/.semptify")
    with pytest.raises(PermissionError):
        await client.read_file("Semptify5.0/Rehome.html")
    with pytest.raises(PermissionError):
        await client.delete_file("Semptify5.0/Vault/../.semptify/vault.db")
    with pytest.raises(ValueError):
        await client.read_file("documents/../../escape.txt")
    with pytest.raises(ValueError):
        await client.read_file("")

    # No provider call may happen for any rejected path.
    assert storage.calls == []


async def test_external_facade_rejects_canonical_paths_instead_of_rebasing(monkeypatch):
    """Canonical Semptify paths outside Vault must not become nested vault folders."""
    client, storage = _external_vault(monkeypatch)

    with pytest.raises(PermissionError):
        await client.upload_file("Semptify5.0/.semptify/configs/ocr.json", b"{}")

    nested = [path for path in storage.files if "Semptify5.0/Vault/Semptify5.0" in path]
    assert nested == []


async def test_external_listing_excludes_hidden_system_entries(monkeypatch):
    client, storage = _external_vault(monkeypatch)

    # Non-recursive root listing: direct-child file plus child folders. The
    # hidden .semptify tree is exactly the exposure vector being filtered.
    storage.files["Semptify5.0/Vault/rootfile.txt"] = b"root"
    storage.files["Semptify5.0/Vault/documents/lease.pdf"] = b"lease"
    storage.files["Semptify5.0/Vault/.semptify/auth/token.enc"] = b"secret"
    storage.files["Semptify5.0/Vault/certificates/cert1.json"] = b"cert"

    entries = await client.list_files("Semptify5.0/Vault")

    names = [getattr(entry, "name", "") for entry in entries]
    paths = [getattr(entry, "path", "") for entry in entries]
    assert "rootfile.txt" in names
    assert "documents" in names
    assert "certificates" in names
    assert ".semptify" not in names
    assert not any(".semptify" in path for path in paths)

    list_calls = [c for c in storage.calls if c[0] == "list_files"]
    assert list_calls == [("list_files", "Semptify5.0/Vault")]


async def test_external_facade_permission_enforcement(monkeypatch):
    from app.sdk.external.context import ExternalModuleContext
    from app.sdk.external.permissions import Permission, PermissionDeniedError, PermissionSet
    from app.sdk.external.vault_client import VaultClient as ExternalVaultClient
    from app.sdk.vault import TENANT_VAULT

    storage = RecordingStorageProvider()
    monkeypatch.setattr(
        "app.services.storage.get_provider",
        lambda provider_name, access_token=None, **kwargs: storage,
    )
    ctx = ExternalModuleContext(
        module_name="read_only_module",
        vendor="test_vendor",
        user_id=USER_ID,
        permissions=PermissionSet([Permission.VAULT_READ.value]),  # no write
    )
    client = ExternalVaultClient(ctx=ctx, provider="google_drive", access_token="token", folder_spec=TENANT_VAULT)

    with pytest.raises(PermissionDeniedError):
        await client.upload_file("documents/x.pdf", b"x")
    with pytest.raises(PermissionDeniedError):
        await client.delete_file("documents/x.pdf")

    assert storage.calls == []
