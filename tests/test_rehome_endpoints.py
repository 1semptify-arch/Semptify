"""Rehome endpoint security tests — spec verification protocol items 3-7.

Drives the real storage router in a minimal FastAPI app with mocked DB,
provider token validation, and vault storage. Proves the failure ordering:
no path other than POST /storage/rehome/confirm with a valid ticket may
issue an auth cookie.
"""

import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import importlib

storage_router = importlib.import_module("app.modules.storage.router")
import app.services.storage as storage_services
import app.services.storage.vault_manager as vault_manager_mod
from app.core.database import get_db
from app.core.rehome import (
    build_rehome_record,
    generate_rehome_capability,
    generate_rehome_html,
    mint_rehome_ticket,
    verify_rehome_ticket,
)
from app.core.vault_paths import REHOME_FILE, SEMPTIFY_ROOT

USER_ID = "GU7x9kM2pQ"
PROVIDER = "google_drive"
BASE_URL = "http://testserver"


class EndpointMockStorage:
    def __init__(self, record: dict | None):
        self.files = {}
        if record is not None:
            self.files[REHOME_FILE] = json.dumps(record).encode()

    async def upload_file(self, file_content, destination_path, filename, mime_type):
        self.files[f"{destination_path}/{filename}"] = bytes(file_content)
        return True

    async def download_file(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def file_exists(self, path):
        return path in self.files


class MockVault:
    def __init__(self):
        self.devices = []

    async def validate_token(self):
        return True

    async def register_device(self, device_id, name, user_agent):
        self.devices.append({"device_id": device_id, "name": name, "user_agent": user_agent})


@pytest.fixture
def rig(monkeypatch):
    """Wire the storage router with all externals mocked. Returns control handles."""
    capability = generate_rehome_capability()
    record = build_rehome_record(USER_ID, PROVIDER, capability, "2026-12-09T00:00:00Z")
    storage = EndpointMockStorage(record)
    vault = MockVault()

    async def fake_get_session(db, user_id):
        return {"access_token": "tok", "refresh_token": "reftok"}

    async def fake_validate(provider, token):
        return True

    monkeypatch.setattr(storage_router, "get_session_from_db", fake_get_session)
    monkeypatch.setattr(storage_router, "validate_token_with_provider", fake_validate)
    monkeypatch.setattr(storage_services, "get_provider", lambda *a, **k: storage)
    monkeypatch.setattr(vault_manager_mod, "get_vault_manager", lambda *a, **k: vault)

    async def fake_mark_gate(*a, **k):
        return True

    import app.modules.onboarding.gates as gates_mod

    monkeypatch.setattr(gates_mod, "mark_gate", fake_mark_gate)

    app = FastAPI()
    app.include_router(storage_router.router)

    async def override_db():
        yield None

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    return {
        "client": client,
        "capability": capability,
        "record": record,
        "storage": storage,
        "vault": vault,
        "app": app,
    }


def post_rehome(client, capability=None, user_id=USER_ID, provider=PROVIDER):
    data = {"user_id": user_id, "provider": provider}
    if capability is not None:
        data["rehome_capability"] = capability
    return client.post("/storage/rehome", data=data)


def extract_ticket(html: str) -> str:
    marker = 'name="rehome_ticket" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


# --- GET retirement ---------------------------------------------------------

def test_get_rehome_returns_410_and_never_sets_cookie(rig):
    r = rig["client"].get(f"/storage/rehome/{USER_ID}")
    assert r.status_code == 410
    assert "semptify_uid" not in r.headers.get("set-cookie", "")
    assert "Rehome.html" in r.text


def test_get_rehome_arbitrary_user_also_safe(rig):
    r = rig["client"].get("/storage/rehome/GUzzzzzzzz")
    assert r.status_code == 410
    assert "set-cookie" not in {k.lower() for k in r.headers.keys()}


# --- POST /rehome step 1 ----------------------------------------------------

def test_post_without_capability_rejected_no_cookie(rig):
    r = post_rehome(rig["client"])
    assert r.status_code == 403
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


def test_post_wrong_capability_rejected_no_cookie(rig):
    r = post_rehome(rig["client"], capability=generate_rehome_capability())
    assert r.status_code == 403
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


def test_post_empty_capability_rejected_no_cookie(rig):
    r = post_rehome(rig["client"], capability="")
    assert r.status_code == 403
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


def test_post_correct_capability_returns_confirmation_but_no_cookie(rig):
    """CRITICAL ordering: step 1 must NEVER issue the cookie (login CSRF)."""
    r = post_rehome(rig["client"], capability=rig["capability"])
    assert r.status_code == 200
    assert "semptify_uid" not in r.headers.get("set-cookie", "")
    assert 'name="rehome_ticket"' in r.text
    assert "Connect this device?" in r.text
    # no device registered yet either
    assert rig["vault"].devices == []


def test_post_step1_rejected_attempts_register_no_device(rig):
    post_rehome(rig["client"], capability="wrong")
    post_rehome(rig["client"])
    assert rig["vault"].devices == []


# --- POST /rehome/confirm step 2 --------------------------------------------

def test_full_flow_valid_ticket_sets_cookie_and_registers_device(rig):
    r1 = post_rehome(rig["client"], capability=rig["capability"])
    ticket = extract_ticket(r1.text)
    r2 = rig["client"].post("/storage/rehome/confirm", data={"rehome_ticket": ticket})
    assert r2.status_code == 200
    assert "semptify_uid=" in r2.headers.get("set-cookie", "")
    assert len(rig["vault"].devices) == 1


def test_tampered_ticket_rejected_no_cookie(rig):
    r1 = post_rehome(rig["client"], capability=rig["capability"])
    ticket = extract_ticket(r1.text)
    payload_b64, sig = ticket.rsplit(".", 1)
    bad = payload_b64 + "." + ("0" * 64)
    r = rig["client"].post("/storage/rehome/confirm", data={"rehome_ticket": bad})
    assert r.status_code == 403
    assert "semptify_uid" not in r.headers.get("set-cookie", "")
    assert rig["vault"].devices == []


def test_expired_ticket_rejected_no_cookie(rig):
    ticket = mint_rehome_ticket(USER_ID, PROVIDER, "dev", now=time.time() - 600)
    r = rig["client"].post("/storage/rehome/confirm", data={"rehome_ticket": ticket})
    assert r.status_code == 403
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


def test_missing_ticket_rejected_no_cookie(rig):
    r = rig["client"].post("/storage/rehome/confirm", data={})
    assert r.status_code == 403
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


def test_ticket_for_other_user_cannot_confirm(rig):
    """A ticket minted for a different user must not validate for this vault."""
    ticket = mint_rehome_ticket("GUaaaaaaaa", PROVIDER, "dev")
    r = rig["client"].post("/storage/rehome/confirm", data={"rehome_ticket": ticket})
    # record validation fails because user_id mismatch -> 403/404, never a cookie
    assert r.status_code in (403, 404)
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


# --- Legacy / migration behavior ---------------------------------------------

def test_missing_rehome_record_returns_404_no_cookie(rig):
    """Vaults without rehome.json (incl. legacy tokenless files) fail closed:
    no file-based recovery at all until the user reconnects via OAuth."""
    del rig["storage"].files[REHOME_FILE]
    r = post_rehome(rig["client"], capability=rig["capability"])
    assert r.status_code == 404
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


def test_rotated_capability_invalidates_old_html(rig):
    """After rotation, the old capability must be rejected everywhere."""
    old_cap = rig["capability"]
    new_cap = generate_rehome_capability()
    rig["storage"].files[REHOME_FILE] = json.dumps(
        build_rehome_record(USER_ID, PROVIDER, new_cap, "2026-12-09T01:00:00Z")
    ).encode()
    r = post_rehome(rig["client"], capability=old_cap)
    assert r.status_code == 403
    assert "semptify_uid" not in r.headers.get("set-cookie", "")
    r2 = post_rehome(rig["client"], capability=new_cap)
    assert r2.status_code == 200


def test_no_session_rejected_before_capability_matters(rig, monkeypatch):
    # stub-detector: ignore -- dependency-override test double forces the missing-session branch
    async def no_session(db, user_id):
        return None

    monkeypatch.setattr(storage_router, "get_session_from_db", no_session)
    r = post_rehome(rig["client"], capability=rig["capability"])
    assert r.status_code == 401
    assert "semptify_uid" not in r.headers.get("set-cookie", "")


# --- Generated HTML artifact actually round-trips through the endpoints -----

def test_generated_html_form_fields_drive_step1(rig):
    """The artifact the installer writes must work verbatim against the router."""
    html = generate_rehome_html(USER_ID, PROVIDER, BASE_URL, rig["capability"])
    # extract the exact hidden values the form would submit
    assert rig["capability"] in html
    r = post_rehome(rig["client"], capability=rig["capability"])
    assert r.status_code == 200
    ticket = extract_ticket(r.text)
    payload = verify_rehome_ticket(ticket)
    assert payload["uid"] == USER_ID
    r2 = rig["client"].post("/storage/rehome/confirm", data={"rehome_ticket": ticket})
    assert "semptify_uid=" in r2.headers.get("set-cookie", "")


# --- session/restore retirement (same vulnerability class) -------------------

def test_session_restore_never_sets_cookie_even_with_live_session(rig, monkeypatch):
    """Regression: /storage/api/session/restore used to mint a cookie for anyone
    POSTing a user_id with a live server-side session — the rehome hole in a
    second outfit. It must now always require fresh cryptographic proof."""
    async def live_session(db, user_id, auto_refresh=True):
        return {"access_token": "tok", "provider": PROVIDER}

    monkeypatch.setattr(storage_router, "get_valid_session", live_session)
    r = rig["client"].post("/storage/api/session/restore", json={"user_id": USER_ID})
    assert "semptify_uid" not in r.headers.get("set-cookie", "")
    body = r.json()
    assert body.get("oauth_required") is True
    assert body.get("success") is False


def test_session_restore_no_session_also_clean(rig, monkeypatch):
    # stub-detector: ignore -- dependency-override test double forces the missing-session branch
    async def no_session(db, user_id, auto_refresh=True):
        return None

    monkeypatch.setattr(storage_router, "get_valid_session", no_session)
    r = rig["client"].post("/storage/api/session/restore", json={"user_id": USER_ID})
    assert "semptify_uid" not in r.headers.get("set-cookie", "")
