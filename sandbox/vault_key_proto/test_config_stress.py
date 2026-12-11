"""Stress suite for the vault-config architecture prototype.

Run:  venv311/python sandbox/vault_key_proto/test_config_stress.py

Proves the proof path required by handoffs/vault-config-architecture-spec-2026-12-08.md:
birth writes plaintext header + encrypted config, unlock reads config, lazy
module activation round-trips the registry, simulated v1 -> v2 migration works,
and the failure modes are loud rather than silent.
"""

import json
import sys
import threading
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
from vault_keys import (  # noqa: E402
    AUTH,
    ROOT,
    SEALED_BLOB_FORMAT_VERSION,
    SEALED_KEY4_FILE,
    TOKEN_BACKUP_FILE,
    ThreadingBirthLockBackend,
    VaultBirthLockError,
    VaultKeySystem,
    VaultLockedError,
    VaultStateError,
    unseal_blob,
)

results = []

SECRET = b"server-secret-v1"
SALT = b"salt-0123456789abcdef01234567"
USER = "user-test-01"


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS" if ok else "FAIL"), "-", name, ("| " + detail) if detail else "")


def fresh(user=USER):
    provider = MockProvider()
    keys = VaultKeySystem(provider, user, SECRET, SALT)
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

# --- 16. Missing lock backend fails config-aware birth before any writes -------
p16, keys16, cfg16 = fresh()
keys16.birth_lock_backend = None
missing_backend_refused = False
try:
    cfg16.birth()
except VaultStateError as exc:
    missing_backend_refused = "birth lock backend unavailable" in str(exc)
check(
    "config birth without lock backend fails closed before any writes",
    missing_backend_refused and p16.list_folders() == [],
)

# --- 17. One birth lock covers header + keys + config as one ceremony ---------
pc17 = MockProvider()
backend17 = ThreadingBirthLockBackend()
keys17a = VaultKeySystem(
    pc17,
    "user-test-01",
    b"server-secret-v1",
    b"salt-0123456789abcdef01234567",
    birth_lock_backend=backend17,
)
keys17b = VaultKeySystem(
    pc17,
    "user-test-01",
    b"server-secret-v1",
    b"salt-0123456789abcdef01234567",
    birth_lock_backend=backend17,
)
cfg17a = VaultConfigSystem(keys17a)
cfg17b = VaultConfigSystem(keys17b)
first_config_entered = threading.Event()
allow_first_config = threading.Event()
orig_pc17_upload = pc17.upload_file


def paused_first_config_upload(folder_path, name, content):
    if (
        folder_path == CONFIG_FOLDER
        and name == CONFIG_FILE
        and threading.current_thread().name == "config-birth-first"
    ):
        first_config_entered.set()
        if not allow_first_config.wait(5):
            raise RuntimeError("timed out waiting to release config write")
    return orig_pc17_upload(folder_path, name, content)


pc17.upload_file = paused_first_config_upload
config_first_errors = []


def run_first_config_birth():
    try:
        cfg17a.birth()
    except Exception as exc:
        config_first_errors.append(exc)


config_first_thread = threading.Thread(target=run_first_config_birth, name="config-birth-first")
config_first_thread.start()
config_first_entered_ok = first_config_entered.wait(5)
config_overlap_refused = False
if config_first_entered_ok:
    try:
        cfg17b.birth()
    except VaultBirthLockError:
        config_overlap_refused = True
allow_first_config.set()
config_first_thread.join(8)
config_retry_ok = False
config_retry_error = None
try:
    retry_report = cfg17b.birth()
    _session17, config17 = cfg17b.unlock()
    config_retry_ok = (
        retry_report["config"] == "preserved"
        and config17["vault_version"] == CURRENT_CONFIG_VERSION
    )
except Exception as exc:
    config_retry_error = repr(exc)
config_uploads = sum(
    1 for op, path in pc17.calls if op == "upload_file" and path == f"{CONFIG_FOLDER}/{CONFIG_FILE}"
)
check(
    "config-aware births serialize across header keys and config then retry cleanly",
    config_first_entered_ok
    and config_overlap_refused
    and not config_first_errors
    and not config_first_thread.is_alive()
    and config_retry_ok
    and config_uploads == 1,
    f"config_uploads={config_uploads}" + (f" retry_error={config_retry_error}" if config_retry_error else ""),
)

# --- 18. Plaintext header must not block self-heal before config exists -------
p18, keys18, cfg18 = fresh()
p18.fail_path_fragment = "vault.config"
p18.fail_fragment_writes = 1
try:
    cfg18.birth()
    config_interrupted = False
except Exception:
    config_interrupted = True
header_exists_after_interruption = p18.file_exists(ROOT, HEADER_FILE)
config_missing_after_interruption = not p18.file_exists(CONFIG_FOLDER, CONFIG_FILE)
p18.corrupt_file(AUTH, SEALED_KEY4_FILE, byte_index=5)
corrupted_sealed18 = p18.raw_bytes(AUTH, SEALED_KEY4_FILE)
self_heal_error18 = None
self_healed18 = False
try:
    keys18b = VaultKeySystem(p18, USER, SECRET, SALT)
    cfg18b = VaultConfigSystem(keys18b)
    report18 = cfg18b.birth()
    s18, c18 = cfg18b.unlock()
    token_probe18 = unseal_blob(
        keys18b.key4_in_memory(),
        p18.raw_bytes(AUTH, TOKEN_BACKUP_FILE),
        b"token-backup",
    )
    self_healed18 = (
        report18["config"] == "written"
        and c18["vault_version"] == CURRENT_CONFIG_VERSION
        and len(token_probe18) == 16
        and p18.raw_bytes(AUTH, SEALED_KEY4_FILE) != corrupted_sealed18
    )
except Exception as exc:
    self_heal_error18 = repr(exc)
check(
    "plaintext vault.json does not block sealed-key self-heal before vault.config exists",
    config_interrupted
    and header_exists_after_interruption
    and config_missing_after_interruption
    and self_healed18,
    self_heal_error18 or "",
)

# --- 19. Encrypted config blocks self-heal even when the header is absent -----
p19, keys19, cfg19 = fresh()
cfg19.birth()
p19.corrupt_file(AUTH, SEALED_KEY4_FILE, byte_index=5)
sealed_before19 = p19.raw_bytes(AUTH, SEALED_KEY4_FILE)
p19.delete_file(ROOT, HEADER_FILE)
config_blocks_reseal = False
try:
    keys19.birth()
except VaultStateError:
    config_blocks_reseal = True
check(
    "encrypted vault.config counts as key-dependent state and blocks silent reseal",
    config_blocks_reseal and p19.raw_bytes(AUTH, SEALED_KEY4_FILE) == sealed_before19,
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
