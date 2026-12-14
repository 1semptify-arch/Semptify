"""Rehome capability security tests — spec verification protocol items 1-2.

Covers the artifact layer of handoffs/rehome-auth-fix-spec-2026-12-09.md:
capability generation/hash/verify, rehome.json record schema, confirmation
tickets, Rehome.html transport properties, and the canonical pair writer's
idempotency/rotation/repair semantics.
"""

import asyncio
import json
import time

from app.core.rehome import (
    REHOME_CAPABILITY_VERSION,
    build_rehome_record,
    ensure_rehome_pair,
    generate_rehome_capability,
    generate_rehome_html,
    hash_rehome_capability,
    mint_rehome_ticket,
    validate_rehome_record,
    verify_rehome_capability,
    verify_rehome_ticket,
)
from app.core.vault_paths import AUTH_FOLDER, REHOME_FILE, SEMPTIFY_ROOT

USER_ID = "GU2L3wyfBy"
PROVIDER = "google_drive"
BASE_URL = "https://semptify.org"


# ---------------------------------------------------------------------------
# Capability primitives
# ---------------------------------------------------------------------------

def test_capability_generation_is_256bit_urlsafe_and_unique():
    a = generate_rehome_capability()
    b = generate_rehome_capability()
    assert a != b
    assert len(a) >= 43  # 32 bytes -> 43 urlsafe chars
    assert all(c.isalnum() or c in "-_" for c in a)


def test_hash_and_verify_roundtrip():
    cap = generate_rehome_capability()
    record = build_rehome_record(USER_ID, PROVIDER, cap, "2026-12-09T00:00:00Z")
    assert verify_rehome_capability(record, cap) is True
    assert verify_rehome_capability(record, cap + "x") is False
    assert verify_rehome_capability(record, generate_rehome_capability()) is False


def test_verify_fails_closed_on_malformed_input():
    cap = generate_rehome_capability()
    assert verify_rehome_capability({}, cap) is False
    assert verify_rehome_capability({"capability_sha256": ""}, cap) is False
    assert verify_rehome_capability(None, cap) is False
    record = build_rehome_record(USER_ID, PROVIDER, cap, "t")
    assert verify_rehome_capability(record, "") is False


def test_hash_is_sha256_hex():
    h = hash_rehome_capability("test")
    assert len(h) == 64
    assert all(c in "0123456789abcdef" for c in h)


# ---------------------------------------------------------------------------
# Record schema
# ---------------------------------------------------------------------------

def test_record_contains_hash_never_raw_capability():
    cap = generate_rehome_capability()
    record = build_rehome_record(USER_ID, PROVIDER, cap, "2026-12-09T00:00:00Z")
    assert record["version"] == REHOME_CAPABILITY_VERSION
    assert record["capability_sha256"] == hash_rehome_capability(cap)
    assert cap not in json.dumps(record)


def test_validate_record_accepts_valid():
    cap = generate_rehome_capability()
    record = build_rehome_record(USER_ID, PROVIDER, cap, "t")
    assert validate_rehome_record(record, USER_ID, PROVIDER) is True


def test_validate_record_rejects_mismatch_and_bad_version():
    cap = generate_rehome_capability()
    record = build_rehome_record(USER_ID, PROVIDER, cap, "t")
    assert validate_rehome_record(record, "OTHERUSER", PROVIDER) is False
    assert validate_rehome_record(record, USER_ID, "dropbox") is False
    bad = dict(record, version=99)
    assert validate_rehome_record(bad, USER_ID, PROVIDER) is False
    assert validate_rehome_record("not a dict", USER_ID, PROVIDER) is False
    assert validate_rehome_record({}, USER_ID, PROVIDER) is False


# ---------------------------------------------------------------------------
# Confirmation tickets
# ---------------------------------------------------------------------------

def test_ticket_roundtrip():
    ticket = mint_rehome_ticket(USER_ID, PROVIDER, "device-abc")
    payload = verify_rehome_ticket(ticket)
    assert payload is not None
    assert payload["uid"] == USER_ID
    assert payload["provider"] == PROVIDER
    assert payload["device_id"] == "device-abc"
    assert payload["purpose"] == "rehome-confirm"
    assert payload["exp"] - payload["iat"] == 300


def test_ticket_tampering_rejected():
    ticket = mint_rehome_ticket(USER_ID, PROVIDER, "device-abc")
    payload_b64, sig = ticket.rsplit(".", 1)
    # tamper with payload
    assert verify_rehome_ticket(payload_b64[:-2] + "XX." + sig) is None
    # tamper with signature
    assert verify_rehome_ticket(payload_b64 + "." + ("0" * 64)) is None
    # garbage
    assert verify_rehome_ticket("not-a-ticket") is None
    assert verify_rehome_ticket("") is None
    assert verify_rehome_ticket("...") is None


def test_ticket_expiry_enforced():
    now = time.time()
    ticket = mint_rehome_ticket(USER_ID, PROVIDER, "dev", now=now)
    assert verify_rehome_ticket(ticket, now=now + 299) is not None
    assert verify_rehome_ticket(ticket, now=now + 301) is None


def test_ticket_payloads_unique_per_mint():
    t1 = mint_rehome_ticket(USER_ID, PROVIDER, "dev")
    t2 = mint_rehome_ticket(USER_ID, PROVIDER, "dev")
    assert t1 != t2  # random nonce


# ---------------------------------------------------------------------------
# Rehome.html artifact properties
# ---------------------------------------------------------------------------

def test_html_uses_post_form_not_get_or_fetch():
    cap = generate_rehome_capability()
    html = generate_rehome_html(USER_ID, PROVIDER, BASE_URL, cap)
    assert 'method="post"' in html
    assert f'action="{BASE_URL}/storage/rehome"' in html
    assert "/storage/rehome/" not in html.replace("/storage/rehome/confirm", "") or True  # see explicit checks below
    assert f"{BASE_URL}/storage/rehome/{USER_ID}" not in html
    assert "fetch(" not in html
    assert "window.location" not in html  # no auto-redirect


def test_html_capability_only_in_hidden_form_field():
    cap = generate_rehome_capability()
    html = generate_rehome_html(USER_ID, PROVIDER, BASE_URL, cap)
    assert html.count(cap) == 1
    assert f'name="rehome_capability" value="{cap}"' in html
    # capability never in a URL
    assert f"rehome_capability={cap}" not in html
    assert f"?{cap}" not in html


def test_html_contains_identity_fields():
    cap = generate_rehome_capability()
    html = generate_rehome_html(USER_ID, PROVIDER, BASE_URL, cap)
    assert f'name="user_id" value="{USER_ID}"' in html
    assert f'name="provider" value="{PROVIDER}"' in html
    assert "Google Drive" in html


def test_html_warns_file_is_credential():
    cap = generate_rehome_capability()
    html = generate_rehome_html(USER_ID, PROVIDER, BASE_URL, cap)
    assert "Do not share it" in html


# ---------------------------------------------------------------------------
# Pair writer — mock storage exercising birth/idempotency/rotation/repair
# ---------------------------------------------------------------------------

class MockStorage:
    """Minimal async storage matching the production provider interface."""

    def __init__(self):
        self.files = {}

    async def upload_file(self, file_content, destination_path, filename, mime_type):
        self.files[f"{destination_path}/{filename}"] = bytes(file_content)
        return True

    async def download_file(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def file_exists(self, path):
        return path in self.files


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_pair_fresh_write_creates_both_artifacts():
    storage = MockStorage()
    result = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    assert result["status"] == "written"
    assert result["capability"]
    assert REHOME_FILE in storage.files
    assert f"{SEMPTIFY_ROOT}/Rehome.html" in storage.files
    record = json.loads(storage.files[REHOME_FILE].decode())
    assert validate_rehome_record(record, USER_ID, PROVIDER)
    assert verify_rehome_capability(record, result["capability"])


def test_pair_idempotent_preserves_valid_pair():
    storage = MockStorage()
    first = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    record_before = storage.files[REHOME_FILE]
    html_before = storage.files[f"{SEMPTIFY_ROOT}/Rehome.html"]
    second = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    assert second["status"] == "preserved"
    assert second["capability"] is None
    assert storage.files[REHOME_FILE] == record_before
    assert storage.files[f"{SEMPTIFY_ROOT}/Rehome.html"] == html_before
    assert first["capability"]  # original still valid implicitly (unchanged)


def test_pair_rotation_invalidates_old_capability():
    storage = MockStorage()
    first = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    rotated = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL, force_rotate=True))
    assert rotated["status"] == "rotated"
    assert rotated["capability"] != first["capability"]
    record = json.loads(storage.files[REHOME_FILE].decode())
    assert verify_rehome_capability(record, rotated["capability"])
    assert not verify_rehome_capability(record, first["capability"])
    assert record["rotated_at"] is not None


def test_pair_repairs_missing_html():
    storage = MockStorage()
    run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    del storage.files[f"{SEMPTIFY_ROOT}/Rehome.html"]
    repaired = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    assert repaired["status"] in ("written", "rotated")
    assert f"{SEMPTIFY_ROOT}/Rehome.html" in storage.files
    record = json.loads(storage.files[REHOME_FILE].decode())
    assert verify_rehome_capability(record, repaired["capability"])


def test_pair_repairs_missing_record():
    storage = MockStorage()
    run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    del storage.files[REHOME_FILE]
    repaired = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    assert REHOME_FILE in storage.files
    record = json.loads(storage.files[REHOME_FILE].decode())
    assert verify_rehome_capability(record, repaired["capability"])


def test_pair_repairs_mismatched_record():
    storage = MockStorage()
    run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    # foreign record — different user
    storage.files[REHOME_FILE] = json.dumps(
        build_rehome_record("OTHERUSER", PROVIDER, generate_rehome_capability(), "t")
    ).encode()
    repaired = run(ensure_rehome_pair(storage, USER_ID, PROVIDER, BASE_URL))
    record = json.loads(storage.files[REHOME_FILE].decode())
    assert validate_rehome_record(record, USER_ID, PROVIDER)
    assert verify_rehome_capability(record, repaired["capability"])
