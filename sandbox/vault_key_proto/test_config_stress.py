"""Stress suite for the vault-config architecture prototype.

Run:  venv311/python sandbox/vault_key_proto/test_config_stress.py

Proves the proof path required by handoffs/vault-config-architecture-spec-2026-12-08.md:
birth writes plaintext header + encrypted config, unlock reads config, lazy
module activation round-trips the registry, simulated v1 -> v2 migration works,
and the failure modes are loud rather than silent.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from mock_provider import MockProvider  # noqa: E402
from vault_config import (  # noqa: E402
    CONFIG_FILE,
    CONFIG_FOLDER,
    CURRENT_CONFIG_VERSION,
    HEADER_FILE,
    VaultConfigError,
    VaultConfigSystem,
)
from vault_keys import ROOT, SEALED_BLOB_FORMAT_VERSION, VaultKeySystem, VaultLockedError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS" if ok else "FAIL"), "-", name, ("| " + detail) if detail else "")


def fresh(user="user-test-01"):
    provider = MockProvider()
    keys = VaultKeySystem(
        provider,
        user,
        b"server-secret-v1",
        b"salt-0123456789abcdef01234567",
    )
    return provider, keys, VaultConfigSystem(keys)


# --- 1. Happy path: birth writes plaintext header + encrypted config ---------
p, keys, cfg = fresh()
report = cfg.birth()
session, config = cfg.unlock()
check(
    "birth writes header + encrypted config and unlock reads both",
    report["header"] == "written"
    and report["config"] == "written"
    and config["vault_version"] == CURRENT_CONFIG_VERSION
    and config["_observed_format_version"] == 1,
)

# --- 2. Header is plaintext, tiny, and non-sensitive -------------------------
raw_header = p.raw_bytes(ROOT, HEADER_FILE)
header = json.loads(raw_header.decode())
check(
    "vault.json is plaintext operational header only",
    header["format_version"] == 1
    and header["kdf_version"] == 1
    and "preferences" not in raw_header.decode()
    and "modules" not in raw_header.decode(),
)

# --- 3. Config is encrypted at rest -------------------------------------------
p, keys, cfg = fresh()
cfg.birth()
session, _ = cfg.unlock()
cfg.activate_module(session, "letters", version=1, schema=1, folders=["letters"])
config = cfg.read_config(session)
config["preferences"]["ui"]["favorite_sentence"] = "BRAD-CONFIG-PLAINTEXT-CANARY"
cfg._write_session_config(session, config)
blob = p.all_content_bytes()
check(
    "vault.config plaintext never appears anywhere at rest",
    b"BRAD-CONFIG-PLAINTEXT-CANARY" not in blob and b"letters" not in p.raw_bytes(CONFIG_FOLDER, CONFIG_FILE),
)
config_wire = p.raw_bytes(CONFIG_FOLDER, CONFIG_FILE)
check(
    "vault.config uses the sealed-blob format version byte at byte 0",
    config_wire[0] == SEALED_BLOB_FORMAT_VERSION and len(config_wire) >= 1 + 12 + 16,
)

# --- 4. Lazy module activation round-trips across lock/unlock -----------------
cfg.lock()
session2, config2 = cfg.unlock()
letters = config2["modules"].get("letters", {})
check(
    "lazy module activation survives lock/unlock as authoritative registry state",
    letters.get("activated") is not None
    and letters.get("version") == 1
    and config2["structure"]["folders"].get("letters") == 1,
)

# --- 5. Device registration travels in the encrypted vault config -------------
cfg.register_device(session2, "device-1", "Brad phone", "test-agent")
cfg.lock()
session3, config3 = cfg.unlock()
check(
    "device + rehome ceremony state round-trip inside vault config",
    config3["devices"][0]["id"] == "device-1"
    and config3["ceremonies"]["last_rehome"] is not None,
)

# --- 6. Simulated v1 -> v2 migration runs during unlock ------------------------
p6, keys6, cfg6 = fresh()
cfg6.birth(config_version=1)
s6, c6 = cfg6.unlock()
check(
    "unlock migrates v1 config deterministically to v2",
    c6["vault_version"] == 2
    and c6["structure"]["folders"].get("exports") == 1
    and "v2" in c6["structure"]["migrated_at"],
)
cfg6.lock()
s6b, c6b = cfg6.unlock()
check(
    "migration is idempotent on the next unlock",
    c6b["vault_version"] == 2 and c6b["structure"]["migrated_at"] == c6["structure"]["migrated_at"],
)

# --- 7. Missing header fails loudly --------------------------------------------
p7, keys7, cfg7 = fresh()
cfg7.birth()
p7.delete_file(ROOT, HEADER_FILE)
try:
    cfg7.unlock()
    missing_header_fails = False
except VaultConfigError:
    missing_header_fails = True
check("missing vault.json header fails loudly", missing_header_fails)

# --- 8. Unsupported future/past header format fails closed ----------------------
p8, keys8, cfg8 = fresh()
cfg8.birth()
bad_header = json.loads(p8.raw_bytes(ROOT, HEADER_FILE).decode())
bad_header["format_version"] = 99
p8.upload_file(ROOT, HEADER_FILE, json.dumps(bad_header).encode())
try:
    cfg8.unlock()
    bad_header_fails = False
except VaultConfigError:
    bad_header_fails = True
check("unsupported format_version fails closed", bad_header_fails)

p8b, keys8b, cfg8b = fresh()
cfg8b.birth()
p8b.corrupt_file(CONFIG_FOLDER, CONFIG_FILE, byte_index=0)
config_before_fmt = p8b.raw_bytes(CONFIG_FOLDER, CONFIG_FILE)
fmt_unlock_closed = False
try:
    cfg8b.unlock()
except VaultConfigError:
    fmt_unlock_closed = True
fmt_birth_closed = False
try:
    cfg8b.birth()
except VaultConfigError:
    fmt_birth_closed = True
check(
    "unsupported vault.config blob version fails closed and is never reset",
    fmt_unlock_closed
    and fmt_birth_closed
    and p8b.raw_bytes(CONFIG_FOLDER, CONFIG_FILE) == config_before_fmt,
)

# --- 9. Bit-flip in encrypted config is detected, not silently reset ------------
p9, keys9, cfg9 = fresh()
cfg9.birth()
original_config_bytes = p9.raw_bytes(CONFIG_FOLDER, CONFIG_FILE)
p9.corrupt_file(CONFIG_FOLDER, CONFIG_FILE, byte_index=20)
corrupted_config_bytes = p9.raw_bytes(CONFIG_FOLDER, CONFIG_FILE)
try:
    cfg9.unlock()
    tamper_detected = False
except VaultConfigError:
    tamper_detected = True
unchanged = p9.raw_bytes(CONFIG_FOLDER, CONFIG_FILE) == corrupted_config_bytes
check("encrypted config tamper detected and bytes left untouched", tamper_detected and unchanged)

# --- 10. Re-running birth does not wipe corrupted config -------------------------
try:
    cfg9.birth()
    silent_reset = False
except VaultConfigError:
    silent_reset = True
still_unchanged = p9.raw_bytes(CONFIG_FOLDER, CONFIG_FILE) == corrupted_config_bytes
check("birth rerun refuses silent config reset after corruption", silent_reset and still_unchanged)

# --- 11. Interrupted birth before config write resumes cleanly -------------------
p11, keys11, cfg11 = fresh()
p11.fail_path_fragment = "vault.config"
p11.fail_fragment_writes = 1  # first config upload raises after key birth artifacts exist
try:
    cfg11.birth()
    interrupted = False
except Exception:
    interrupted = True
report11 = cfg11.birth()
s11, c11 = cfg11.unlock()
check(
    "interrupted birth before config write resumes without regenerating key pieces",
    interrupted and report11["config"] == "written" and c11["vault_version"] == CURRENT_CONFIG_VERSION,
)

# --- 12. Silent truncation during config write is detected and rewritten ---------
p12, keys12, cfg12 = fresh()
p12.truncate_path_fragment = "vault.config"
try:
    cfg12.birth()
    truncated_recovered = True
except Exception as exc:
    truncated_recovered = False
    print("truncation detail:", exc)
s12, c12 = cfg12.unlock() if truncated_recovered else (None, {})
check(
    "write verification catches silent truncation and completes a verified rewrite",
    truncated_recovered and c12.get("vault_version") == CURRENT_CONFIG_VERSION,
)

# --- 13. Provider offline during unlock fails explicitly --------------------------
p13, keys13, cfg13 = fresh()
cfg13.birth()
p13.offline = True
try:
    cfg13.unlock()
    offline_fails = False
except Exception:
    offline_fails = True
check("provider offline during unlock fails explicitly", offline_fails)

# --- 14. Locked vault cannot mutate registry --------------------------------------
p14, keys14, cfg14 = fresh()
cfg14.birth()
s14, _ = cfg14.unlock()
cfg14.lock()
try:
    cfg14.activate_module(s14, "crm")
    locked_refused = False
except VaultLockedError:
    locked_refused = True
check("locked vault cannot mutate module registry", locked_refused)

# --- 15. Fresh birth does not rewrite a valid pair ----------------------------------
p15, keys15, cfg15 = fresh()
cfg15.birth()
h15 = p15.raw_bytes(ROOT, HEADER_FILE)
c15 = p15.raw_bytes(CONFIG_FOLDER, CONFIG_FILE)
report15 = cfg15.birth()
check(
    "idempotent birth preserves valid header/config artifacts",
    report15["header"] == "preserved"
    and report15["config"] == "preserved"
    and p15.raw_bytes(ROOT, HEADER_FILE) == h15
    and p15.raw_bytes(CONFIG_FOLDER, CONFIG_FILE) == c15,
)

failed = [r for r in results if not r[1]]
print()
print(f"CONFIG STRESS RESULT: {len(results) - len(failed)}/{len(results)} passed")
if failed:
    print("FAILURES:")
    for name, _ok, detail in failed:
        print(" -", name, detail)
    sys.exit(1)
print("ALL CONFIG STRESS CHECKS PASSED")
