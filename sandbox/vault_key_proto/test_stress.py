"""Stress suite for the vault-key prototype — every skeptical angle Brad ordered.

Run:  venv311/python sandbox/vault_key_proto/test_stress.py
Each check prints PASS/FAIL. Failure modes covered:

  happy path, no-plaintext-at-rest proof, key4 memory lifecycle,
  wrong-order derivation, wrong server secret, missing/corrupted piece3,
  bit-flip tampering on sealed key4 and on content, interrupted birth
  at every step, re-birth idempotency, session expiry/forgery/wrong-user,
  rotation grace, attacker-with-provider-access-only, attacker-with-server-only,
  provider offline mid-operation, silent truncation, and simultaneous-birth
  concurrency with and without the required server-side lock.
"""

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402
from mock_provider import MockProvider  # noqa: E402
from vault_keys import (  # noqa: E402
    AUTH,
    PIECE3_FILE,
    SEALED_BLOB_FORMAT_VERSION,
    SEALED_KEY4_FILE,
    SYSTEM,
    TOKEN_BACKUP_FILE,
    VAULT,
    SessionToken,
    ThreadingBirthLockBackend,
    VaultBlobFormatError,
    VaultBirthLockError,
    VaultKeySystem,
    VaultLockedError,
    VaultStateError,
    derive_unwrap_key,
    unseal_blob,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS" if ok else "FAIL"), "-", name, ("| " + detail) if detail else "")


def fresh_system(user="user-test-01", secret=b"server-secret-v1", salt=b"salt-0123456789abcdef01234567"):
    p = MockProvider()
    return p, VaultKeySystem(p, user, secret, salt)


SECRET = b"server-secret-v1"
SALT = b"salt-0123456789abcdef01234567"
USER = "user-test-01"

# --- 1. Happy path: birth -> unlock -> write -> read byte-identical ----------
p, v = fresh_system()
v.birth()
s = v.unlock()
v.write_content(s, VAULT, "lease.pdf", b"LEASE-CONTENT-SECRET")
back = v.read_content(s, VAULT, "lease.pdf")
check("happy path: write/read byte-identical", back == b"LEASE-CONTENT-SECRET")
check(
    "format version byte is byte 0 of master key, token backup, and content blobs",
    p.raw_bytes(AUTH, SEALED_KEY4_FILE)[0] == SEALED_BLOB_FORMAT_VERSION
    and p.raw_bytes(AUTH, TOKEN_BACKUP_FILE)[0] == SEALED_BLOB_FORMAT_VERSION
    and p.raw_bytes(VAULT, "lease.pdf")[0] == SEALED_BLOB_FORMAT_VERSION,
)
piece3 = v.piece3_plaintext()
master_wire = p.raw_bytes(AUTH, SEALED_KEY4_FILE)
token_wire = p.raw_bytes(AUTH, TOKEN_BACKUP_FILE)
content_wire = p.raw_bytes(VAULT, "lease.pdf")
wire_unwrap = derive_unwrap_key(SECRET, SALT, piece3, USER)
wire_key4 = AESGCM(wire_unwrap).decrypt(
    master_wire[1:13], master_wire[13:], master_wire[:1] + USER.encode()
)
wire_content = AESGCM(wire_key4).decrypt(
    content_wire[1:13], content_wire[13:], content_wire[:1] + f"{VAULT}/lease.pdf".encode()
)
check(
    "wire layout is version byte + 12-byte nonce + ciphertext/tag",
    wire_content == b"LEASE-CONTENT-SECRET"
    and len(master_wire) == 1 + 12 + 32 + 16
    and len(token_wire) == 1 + 12 + 16 + 16
    and len(content_wire) == 1 + 12 + len(b"LEASE-CONTENT-SECRET") + 16,
)

# --- 2. No plaintext at rest: content nor key4 plaintext anywhere in vault ---
blob = p.all_content_bytes()
check(
    "no plaintext at rest: secret content never appears anywhere in vault",
    b"LEASE-CONTENT-SECRET" not in blob,
)
key4_now = v.key4_in_memory()
check(
    "no plaintext at rest: key4 never appears anywhere in vault storage",
    key4_now is not None and key4_now not in blob,
)

# --- 3. key4 memory lifecycle: exists during session, gone after lock() ------
check("key4 in memory during unlocked session", key4_now is not None)
v.lock()
check("key4 evaporates after lock()", v.key4_in_memory() is None)
try:
    v.write_content(s, VAULT, "x", b"x")
    check("write after lock() refused", False)
except VaultLockedError:
    check("write after lock() refused", True)

# --- 4. Wrong derivation order: permuted pieces must NOT unseal --------------
wrong = None
try:
    # swap piece1 and piece3 positions — wrong order
    k = derive_unwrap_key(piece3, SALT, SECRET, USER)
    sealed = p.raw_bytes(AUTH, SEALED_KEY4_FILE)
    unseal_blob(k, sealed, USER.encode())
    wrong = "unsealed(!)"
except Exception:
    wrong = "failed-as-required"
check("wrong-order derivation cannot unseal key4", wrong == "failed-as-required")

# --- 5. Wrong server secret cannot unlock ------------------------------------
p2, v2 = fresh_system()
v2.birth()
evil = VaultKeySystem(p2, USER, b"wrong-secret", SALT)
try:
    evil.unlock()
    check("wrong server secret cannot unlock", False)
except VaultLockedError:
    check("wrong server secret cannot unlock", True)

# --- 6. Attacker with provider access only (has piece3 + all ciphertext) -----
# simulates full compromise of the user's cloud account: everything visible,
# but no server pieces. Attempt every derivation lacking correct piece1/piece2.
compromised_blob = p2.all_content_bytes()
attacker_can_read_plaintext = b"LEASE" in compromised_blob  # nothing plaintext written yet anyway
try:
    k = derive_unwrap_key(b"attacker-guess", SALT, piece3, USER)
    sealed = p2.raw_bytes(AUTH, SEALED_KEY4_FILE)
    unseal_blob(k, sealed, USER.encode())
    provider_only = "unsealed(!)"
except Exception:
    provider_only = "failed-as-required"
check("attacker with full cloud compromise but no server secret: cannot unseal",
      provider_only == "failed-as-required")

# --- 7. Attacker with server breach only (piece1+piece2, no vault access) ----
# has correct secret+salt but no piece3 — substitute random bytes for piece3
try:
    k = derive_unwrap_key(SECRET, SALT, b"\x00" * 32, USER)
    sealed = p2.raw_bytes(AUTH, SEALED_KEY4_FILE)
    unseal_blob(k, sealed, USER.encode())
    server_only = "unsealed(!)"
except Exception:
    server_only = "failed-as-required"
check("attacker with full server breach but no vault access: cannot unseal",
      server_only == "failed-as-required")

# --- 8. Bit-flip tampering on sealed key4: detected, never silent ------------
p3, v3 = fresh_system()
v3.birth()
p3.corrupt_file(AUTH, SEALED_KEY4_FILE, byte_index=20)
try:
    v3.unlock()
    check("bit-flipped sealed key4 detected at unlock (not silent)", False)
except VaultLockedError:
    check("bit-flipped sealed key4 detected at unlock (not silent)", True)

pfmt, vfmt = fresh_system()
vfmt.birth()
pfmt.corrupt_file(AUTH, SEALED_KEY4_FILE, byte_index=0)
fmt_before = pfmt.raw_bytes(AUTH, SEALED_KEY4_FILE)
fmt_unlock_closed = False
try:
    vfmt.unlock()
except VaultBlobFormatError:
    fmt_unlock_closed = True
fmt_birth_closed = False
try:
    vfmt.birth()
except VaultBlobFormatError:
    fmt_birth_closed = True
check(
    "unsupported sealed-blob format version fails closed and is never resealed",
    fmt_unlock_closed
    and fmt_birth_closed
    and pfmt.raw_bytes(AUTH, SEALED_KEY4_FILE) == fmt_before,
)

# --- 9. Bit-flip tampering on content: detected at read ----------------------
p4, v4 = fresh_system()
v4.birth()
s4 = v4.unlock()
v4.write_content(s4, VAULT, "evidence.jpg", b"EVIDENCE-BYTES")
p4.corrupt_file(VAULT, "evidence.jpg", byte_index=15)
try:
    v4.read_content(s4, VAULT, "evidence.jpg")
    check("bit-flipped content detected at read (not silent)", False)
except VaultLockedError:
    check("bit-flipped content detected at read (not silent)", True)

# --- 10. Corrupted piece3 (truncated): loud error -----------------------------
p5, v5 = fresh_system()
v5.birth()
p5.upload_file.__wrapped__ if False else None  # no-op guard
p5._folders[AUTH][PIECE3_FILE] = b"\x01\x02\x03"  # truncate brutally
try:
    v5.unlock()
    check("corrupted piece3 raises loud error", False)
except (VaultStateError, VaultLockedError):
    check("corrupted piece3 raises loud error", True)

# --- 11. Interrupted birth at every step: resume completes correctly ---------
# Simulate crash after structure only: folders exist, nothing else.
p6 = MockProvider()
v6 = VaultKeySystem(p6, USER, SECRET, SALT)
for f in ("Semptify5.0", VAULT, f"Semptify5.0/.semptify", AUTH):
    p6.create_folder(f)
# crash happened here — now resume with a fresh object (new process)
v6b = VaultKeySystem(p6, USER, SECRET, SALT)
rep = v6b.birth()
s6 = v6b.unlock()
v6b.write_content(s6, VAULT, "doc", b"AFTER-RESUME")
ok_resume = v6b.read_content(s6, VAULT, "doc") == b"AFTER-RESUME"
check("interrupted birth (structure only) resumes and completes", ok_resume,
      f"resumed_from={rep['resumed_from']}")

# resume from piece3-exists (crash mid-sealing)
p7 = MockProvider()
v7 = VaultKeySystem(p7, USER, SECRET, SALT)
for f in ("Semptify5.0", VAULT, "Semptify5.0/.semptify", AUTH):
    p7.create_folder(f)
import os
p7.upload_file(AUTH, PIECE3_FILE, os.urandom(32))
v7b = VaultKeySystem(p7, USER, SECRET, SALT)
rep7 = v7b.birth()
piece3_preserved = p7.raw_bytes(AUTH, PIECE3_FILE)
s7 = v7b.unlock()
v7b.write_content(s7, VAULT, "doc", b"RESUME2")
check("interrupted birth (piece3 written) resumes WITHOUT regenerating piece3",
      rep7["resumed_from"] == "piece3-exists"
      and v7b.read_content(s7, VAULT, "doc") == b"RESUME2"
      and p7.raw_bytes(AUTH, PIECE3_FILE) == piece3_preserved)

# --- 12. Re-birth idempotency: second birth must not brick the vault ---------
p8, v8 = fresh_system()
v8.birth()
s8 = v8.unlock()
v8.write_content(s8, VAULT, "original", b"ORIGINAL-DATA")
original_piece3 = p8.raw_bytes(AUTH, PIECE3_FILE)
original_sealed = p8.raw_bytes(AUTH, SEALED_KEY4_FILE)
v8.lock()
# re-run birth (e.g. user re-visits onboarding, retry loop, double-click)
v8again = VaultKeySystem(p8, USER, SECRET, SALT)
v8again.birth()
same_pieces = (p8.raw_bytes(AUTH, PIECE3_FILE) == original_piece3
               and p8.raw_bytes(AUTH, SEALED_KEY4_FILE) == original_sealed)
s8b = v8again.unlock()
still_readable = v8again.read_content(s8b, VAULT, "original") == b"ORIGINAL-DATA"
check("re-birth is idempotent — pieces untouched, content still decrypts",
      same_pieces and still_readable)

# --- 13. Session expiry: after TTL, everything refused ------------------------
p9, v9 = fresh_system()
v9.birth()
s9 = v9.unlock()
future = time.time() + 3700
import vault_keys as vk
orig_verify = vk.verify_session
vk.verify_session = lambda t, u, sec: orig_verify(t, u, sec, now=future)
try:
    v9.write_content(s9, VAULT, "late", b"LATE")
    expired_refused = False
except VaultLockedError:
    expired_refused = True
finally:
    vk.verify_session = orig_verify
check("expired session token refused", expired_refused)

# --- 14. Forged session token: rejected ---------------------------------------
forgery = SessionToken("deadbeef", USER, time.time() + 1000, "vault-rw", "forgedsig")
try:
    v9.write_content(forgery, VAULT, "hack", b"HACK")
    forged_refused = False
except VaultLockedError:
    forged_refused = True
check("forged session token rejected", forged_refused)

# --- 15. Session token for wrong user: rejected --------------------------------
p10, v10 = fresh_system()
v10.birth()
s10 = v10.unlock()
other = VaultKeySystem(p10, "user-OTHER", SECRET, SALT)
try:
    other.write_content(s10, VAULT, "cross", b"CROSS")
    cross_refused = False
except VaultLockedError:
    cross_refused = True
except Exception:
    cross_refused = True
check("session token cannot be used against another user's context", cross_refused)

# --- 16. Wrong user_id in unlock: fails (user-binding) -------------------------
evil_user = VaultKeySystem(p10, "user-OTHER", SECRET, SALT)
try:
    evil_user.unlock()
    wrong_user_fails = False
except (VaultLockedError, VaultStateError):
    wrong_user_fails = True
check("unlock with wrong user_id fails (key is user-bound)", wrong_user_fails)

# --- 17. Rotation grace: new secret + history still unlocks --------------------
p11, v11 = fresh_system()
v11.birth()
s11 = v11.unlock()
v11.write_content(s11, VAULT, "pre-rotation", b"PRE-ROT")
v11.lock()
rotated = VaultKeySystem(p11, USER, b"server-secret-v2", SALT,
                         server_secret_history=[SECRET])
try:
    s11b = rotated.unlock()
    rot_ok = rotated.read_content(s11b, VAULT, "pre-rotation") == b"PRE-ROT"
except Exception as e:
    rot_ok = False
check("rotation: old content still unlocks during grace (history)", rot_ok)

# --- 18. Rotation without history: fails (expected) then history saves ---------
rot_bad = VaultKeySystem(p11, USER, b"server-secret-v2", SALT)  # no history
try:
    rot_bad.unlock()
    nohist_fails = False
except VaultLockedError:
    nohist_fails = True
check("rotation without history correctly fails (proves binding to secret)", nohist_fails)

# --- 19. Provider offline mid-write: loud, not silent --------------------------
p12, v12 = fresh_system()
v12.birth()
s12 = v12.unlock()
p12.fail_next_writes = 1
try:
    v12.write_content(s12, VAULT, "during-outage", b"X")
    offline_loud = False
except ConnectionError:
    offline_loud = True
check("provider write failure surfaces loud (no silent swallow)", offline_loud)

# --- 20. Silent truncation by provider: detected at read -----------------------
p13, v13 = fresh_system()
v13.birth()
s13 = v13.unlock()
p13.truncate_next_write = True
v13.write_content(s13, VAULT, "truncated", b"TRUNCATE-ME-PLEASE")
try:
    v13.read_content(s13, VAULT, "truncated")
    trunc_detected = False
except VaultLockedError:
    trunc_detected = True
except Exception:
    trunc_detected = True
check("silent provider truncation detected at read (GCM auth)", trunc_detected)

# --- 21. Missing sealed key entirely: clear state error ------------------------
p14, v14 = fresh_system()
v14.birth()
p14.delete_file(AUTH, SEALED_KEY4_FILE)
try:
    v14.unlock()
    missing_loud = False
except VaultStateError:
    missing_loud = True
check("missing sealed key raises clear state error", missing_loud)

# --- 22. Two independent users, same server: total isolation -------------------
pA = MockProvider()
alice = VaultKeySystem(pA, "alice", SECRET, b"alice-salt-01234567890123456789")
alice.birth()
sA = alice.unlock()
alice.write_content(sA, VAULT, "a-doc", b"ALICE-SECRET")
# bob on same server secret, his own vault (separate provider account)
pB = MockProvider()
bob = VaultKeySystem(pB, "bob", SECRET, b"bob-salt-0123456789012345678901")
bob.birth()
# bob tries to derive with alice's piece3 (cross-user attack with server access)
try:
    k = derive_unwrap_key(SECRET, b"bob-salt-0123456789012345678901",
                          alice.piece3_plaintext(), "bob")
    sealedA = pA.raw_bytes(AUTH, SEALED_KEY4_FILE)
    unseal_blob(k, sealedA, b"bob")
    cross = "unsealed(!)"
except Exception:
    cross = "failed-as-required"
check("cross-user attack fails even with server access (user+salt binding)",
      cross == "failed-as-required")


# ===========================================================================
# ROUND 2 — bugs found in self-audit of coverage. These EXPOSE flaws; they
# must FAIL before the fix and PASS after.
# ===========================================================================

# --- 23. Crash DURING sealed-key write: resume must self-heal, not brick ----
p15 = MockProvider()
v15 = VaultKeySystem(p15, USER, SECRET, SALT)
for f in ("Semptify5.0", VAULT, "Semptify5.0/.semptify", AUTH):
    p15.create_folder(f)
import os as _os
p15.upload_file(AUTH, PIECE3_FILE, _os.urandom(32))
# crash mid-write: sealed file exists but is truncated garbage
p15.upload_file(AUTH, SEALED_KEY4_FILE, _os.urandom(10))  # too short to ever unseal
v15b = VaultKeySystem(p15, USER, SECRET, SALT)
healed = False
try:
    v15b.birth()  # must detect the unsealable file and re-seal safely
    s15 = v15b.unlock()
    v15b.write_content(s15, VAULT, "post-heal", b"HEALED")
    healed = v15b.read_content(s15, VAULT, "post-heal") == b"HEALED"
except Exception as e:
    healed = False
check("crash mid-seal: birth self-heals instead of bricking the vault", healed)

# --- 24. Crash DURING piece3 write (pre-seal): regeneration is safe ----------
p16 = MockProvider()
v16 = VaultKeySystem(p16, USER, SECRET, SALT)
for f in ("Semptify5.0", VAULT, "Semptify5.0/.semptify", AUTH):
    p16.create_folder(f)
p16._folders[AUTH][PIECE3_FILE] = b"\x01\x02"  # truncated partial write, no sealed key yet
v16b = VaultKeySystem(p16, USER, SECRET, SALT)
healed2 = False
try:
    v16b.birth()  # truncated piece3 + NO sealed key = safe to regenerate
    s16 = v16b.unlock()
    v16b.write_content(s16, VAULT, "post-heal", b"HEALED2")
    healed2 = v16b.read_content(s16, VAULT, "post-heal") == b"HEALED2"
except Exception:
    healed2 = False
check("crash mid-piece3-write (pre-seal): safe regeneration, birth completes", healed2)

# --- 24b. Missing piece3 WITH sealed key: refusal happens before any rewrite --
p16b = MockProvider()
v16sealed = VaultKeySystem(p16b, USER, SECRET, SALT)
v16sealed.birth()
sealed_before16b = p16b.raw_bytes(AUTH, SEALED_KEY4_FILE)
p16b.delete_file(AUTH, PIECE3_FILE)
calls_before16b = len(p16b.calls)
missing_piece3_sealed_error = None
try:
    VaultKeySystem(p16b, USER, SECRET, SALT).birth()
except VaultStateError as exc:
    missing_piece3_sealed_error = str(exc)
piece3_uploads16b = sum(
    1
    for op, path in p16b.calls[calls_before16b:]
    if op == "upload_file" and path == f"{AUTH}/{PIECE3_FILE}"
)
check(
    "missing piece3 + sealed key material: birth refuses before regenerating piece3",
    missing_piece3_sealed_error is not None
    and "piece3 missing" in missing_piece3_sealed_error
    and piece3_uploads16b == 0
    and not p16b.file_exists(AUTH, PIECE3_FILE)
    and p16b.raw_bytes(AUTH, SEALED_KEY4_FILE) == sealed_before16b,
)

# --- 24c. Missing piece3 WITH key-dependent state but no sealed key -----------
p16c = MockProvider()
v16c = VaultKeySystem(p16c, USER, SECRET, SALT)
v16c.birth()
s16c = v16c.unlock()
v16c.write_content(s16c, VAULT, "precious-missing-piece3", b"USER-EVIDENCE")
content_before16c = p16c.raw_bytes(VAULT, "precious-missing-piece3")
p16c.delete_file(AUTH, PIECE3_FILE)
p16c.delete_file(AUTH, SEALED_KEY4_FILE)
calls_before16c = len(p16c.calls)
missing_piece3_state_error = None
try:
    VaultKeySystem(p16c, USER, SECRET, SALT).birth()
except VaultStateError as exc:
    missing_piece3_state_error = str(exc)
piece3_uploads16c = sum(
    1
    for op, path in p16c.calls[calls_before16c:]
    if op == "upload_file" and path == f"{AUTH}/{PIECE3_FILE}"
)
check(
    "missing piece3 + key-dependent state: birth refuses before regenerating piece3",
    missing_piece3_state_error is not None
    and "piece3 missing" in missing_piece3_state_error
    and piece3_uploads16c == 0
    and not p16c.file_exists(AUTH, PIECE3_FILE)
    and not p16c.file_exists(AUTH, SEALED_KEY4_FILE)
    and p16c.raw_bytes(VAULT, "precious-missing-piece3") == content_before16c,
)

# --- 24d. Corrupted piece3 WITH key-dependent state but no sealed key ---------
p16d = MockProvider()
v16d = VaultKeySystem(p16d, USER, SECRET, SALT)
v16d.birth()
s16d = v16d.unlock()
v16d.write_content(s16d, VAULT, "precious-corrupt-piece3", b"USER-EVIDENCE")
content_before16d = p16d.raw_bytes(VAULT, "precious-corrupt-piece3")
p16d.delete_file(AUTH, SEALED_KEY4_FILE)
p16d._folders[AUTH][PIECE3_FILE] = b"\x01\x02"
corrupted_piece3_before16d = p16d.raw_bytes(AUTH, PIECE3_FILE)
calls_before16d = len(p16d.calls)
corrupted_piece3_state_error = None
try:
    VaultKeySystem(p16d, USER, SECRET, SALT).birth()
except VaultStateError as exc:
    corrupted_piece3_state_error = str(exc)
piece3_uploads16d = sum(
    1
    for op, path in p16d.calls[calls_before16d:]
    if op == "upload_file" and path == f"{AUTH}/{PIECE3_FILE}"
)
check(
    "corrupted piece3 + key-dependent state: birth refuses before regenerating piece3",
    corrupted_piece3_state_error is not None
    and "piece3 corrupted" in corrupted_piece3_state_error
    and piece3_uploads16d == 0
    and p16d.raw_bytes(AUTH, PIECE3_FILE) == corrupted_piece3_before16d
    and p16d.raw_bytes(VAULT, "precious-corrupt-piece3") == content_before16d,
)

# --- 25. Corrupt sealed key WITH existing content: must NOT regenerate -------
# (regenerating would orphan real user data forever — loud error is the only
# acceptable outcome; silent "repair" is data destruction)
p17 = MockProvider()
v17 = VaultKeySystem(p17, USER, SECRET, SALT)
v17.birth()
s17 = v17.unlock()
v17.write_content(s17, VAULT, "precious", b"USER-EVIDENCE")
v17.lock()
p17.corrupt_file(AUTH, SEALED_KEY4_FILE, byte_index=5)
sealed_before = p17.raw_bytes(AUTH, SEALED_KEY4_FILE)
v17b = VaultKeySystem(p17, USER, SECRET, SALT)
raised = False
try:
    v17b.birth()
except VaultStateError:
    raised = True
except Exception:
    raised = True
untouched = p17.raw_bytes(AUTH, SEALED_KEY4_FILE) == sealed_before
check("corrupt key + existing content: loud error, sealed file never silently replaced",
      raised and untouched)

# --- 25b. Missing sealed key WITH existing content: also must NOT regenerate --
p17m = MockProvider()
v17m = VaultKeySystem(p17m, USER, SECRET, SALT)
v17m.birth()
s17m = v17m.unlock()
v17m.write_content(s17m, VAULT, "precious-missing-key", b"USER-EVIDENCE")
v17m.lock()
p17m.delete_file(AUTH, SEALED_KEY4_FILE)
v17mb = VaultKeySystem(p17m, USER, SECRET, SALT)
missing_raised = False
try:
    v17mb.birth()
except VaultStateError:
    missing_raised = True
check("missing key + existing content: loud error, key never silently replaced",
      missing_raised and not p17m.file_exists(AUTH, SEALED_KEY4_FILE))

# --- 25c. Failed token-backup rewrite during self-heal resumes correctly -----
p17t = MockProvider()
v17t = VaultKeySystem(p17t, USER, SECRET, SALT)
v17t.birth()
p17t.corrupt_file(AUTH, SEALED_KEY4_FILE, byte_index=5)
p17t.fail_path_fragment = "token.enc"
p17t.fail_fragment_writes = 1
first_rewrite_failed = False
try:
    VaultKeySystem(p17t, USER, SECRET, SALT).birth()
except ConnectionError:
    first_rewrite_failed = True
token_rewrite_error = None
token_valid_after_retry = False
try:
    v17tc = VaultKeySystem(p17t, USER, SECRET, SALT)
    v17tc.birth()
    key4 = v17tc._unseal_key4()
    unseal_blob(key4, p17t.raw_bytes(AUTH, TOKEN_BACKUP_FILE), b"token-backup")
    token_valid_after_retry = True
except Exception as exc:
    token_rewrite_error = repr(exc)
check("token backup orphaned during self-heal is re-sealed on retry",
      first_rewrite_failed and token_valid_after_retry,
      token_rewrite_error or "")

# --- 25d. Truncated token backup is recreatable operational state ------------
p17u = MockProvider()
v17u = VaultKeySystem(p17u, USER, SECRET, SALT)
v17u.birth()
sealed_before17u = p17u.raw_bytes(AUTH, SEALED_KEY4_FILE)
p17u.upload_file(AUTH, TOKEN_BACKUP_FILE, _os.urandom(10))
truncated_token_error = None
truncated_token_healed = False
try:
    v17ub = VaultKeySystem(p17u, USER, SECRET, SALT)
    v17ub.birth()
    key4 = v17ub._unseal_key4()
    unseal_blob(key4, p17u.raw_bytes(AUTH, TOKEN_BACKUP_FILE), b"token-backup")
    truncated_token_healed = True
except Exception as exc:
    truncated_token_error = repr(exc)
check("truncated token backup is re-sealed without touching valid key material",
      truncated_token_healed and p17u.raw_bytes(AUTH, SEALED_KEY4_FILE) == sealed_before17u,
      truncated_token_error or "")

# --- 25e. Unknown system artifacts fail closed instead of being skipped ------
p17x = MockProvider()
v17x = VaultKeySystem(p17x, USER, SECRET, SALT)
v17x.birth()
p17x.upload_file(SYSTEM, "unknown-system-artifact.bin", b"UNCLASSIFIED")
p17x.corrupt_file(AUTH, SEALED_KEY4_FILE, byte_index=5)
sealed_before17x = p17x.raw_bytes(AUTH, SEALED_KEY4_FILE)
unknown_blocks = False
try:
    VaultKeySystem(p17x, USER, SECRET, SALT).birth()
except VaultStateError:
    unknown_blocks = True
check("unclassified system artifact blocks silent key regeneration",
      unknown_blocks and p17x.raw_bytes(AUTH, SEALED_KEY4_FILE) == sealed_before17x)

# ===========================================================================
# ROUND 3 — birth concurrency. The control case proves why the lock exists;
# the locked case proves the minimum protection and the retry path.
# ===========================================================================

def _wait_event(event, label):
    if not event.wait(5):
        raise RuntimeError(f"timed out waiting for {label}")


# --- 26. Missing lock backend fails closed before any provider write --------
p18 = MockProvider()
v18 = VaultKeySystem(p18, USER, SECRET, SALT, birth_lock_backend=None)
missing_backend_refused = False
try:
    v18.birth()
except VaultStateError as exc:
    missing_backend_refused = "birth lock backend unavailable" in str(exc)
check(
    "missing birth lock backend fails closed before any writes",
    missing_backend_refused and p18.list_folders() == [],
)

# --- 27. Control: without a lock, overlapping births can brick the vault ----
# This is deterministic choreography of the dangerous interleaving:
# both observe piece3 absent; A writes piece3-A, B overwrites piece3-B;
# B writes sealed-key(B), then A overwrites sealed-key(A). Final storage has
# piece3-B plus sealed-key(A), which can never unseal.
class InsecureNoBirthLockBackend:
    """Test-only control backend: satisfies the shape but provides no mutex."""

    def acquire(self, user_id):
        return "insecure-control-token"

    # stub-detector: ignore -- control backend intentionally omits mutex release
    def release(self, user_id, token):
        return


pc = MockProvider()
no_lock_backend = InsecureNoBirthLockBackend()
va = VaultKeySystem(pc, USER, SECRET, SALT, birth_lock_backend=no_lock_backend)
vb = VaultKeySystem(pc, USER, SECRET, SALT, birth_lock_backend=no_lock_backend)
piece3_upload_barrier = threading.Barrier(2)
a_piece3_written = threading.Event()
b_piece3_written = threading.Event()
b_sealed_written = threading.Event()
orig_pc_upload = pc.upload_file


def coordinated_upload(folder_path, name, content):
    thread_name = threading.current_thread().name
    if folder_path == AUTH and name == PIECE3_FILE:
        # Reaching this upload means each thread independently decided piece3
        # was absent. The barrier holds both before either write lands, so the
        # overlap is deterministic rather than scheduler-dependent.
        piece3_upload_barrier.wait(5)
        if thread_name == "birth-a":
            ok = orig_pc_upload(folder_path, name, content)
            a_piece3_written.set()
            return ok
        if thread_name == "birth-b":
            _wait_event(a_piece3_written, "piece3 write A")
            ok = orig_pc_upload(folder_path, name, content)
            b_piece3_written.set()
            return ok
    if folder_path == AUTH and name == SEALED_KEY4_FILE:
        if thread_name == "birth-b":
            _wait_event(b_piece3_written, "piece3 write B")
            ok = orig_pc_upload(folder_path, name, content)
            b_sealed_written.set()
            return ok
        if thread_name == "birth-a":
            _wait_event(b_piece3_written, "piece3 write B")
            _wait_event(b_sealed_written, "sealed key write B")
            return orig_pc_upload(folder_path, name, content)
    return orig_pc_upload(folder_path, name, content)


pc.upload_file = coordinated_upload
control_errors = []


def run_control_birth(system):
    try:
        system.birth()
    except Exception as exc:
        control_errors.append(exc)


control_threads = [
    threading.Thread(target=run_control_birth, args=(va,), name="birth-a"),
    threading.Thread(target=run_control_birth, args=(vb,), name="birth-b"),
]
for thread in control_threads:
    thread.start()
for thread in control_threads:
    thread.join(8)
control_threads_finished = not any(thread.is_alive() for thread in control_threads)
control_verifier = VaultKeySystem(pc, USER, SECRET, SALT)
try:
    control_verifier.unlock()
    control_bricked = False
except VaultLockedError:
    control_bricked = True
check(
    "control without birth lock interleaves piece3/key4 into an unsealable vault",
    control_threads_finished and control_bricked,
    f"birth_errors={len(control_errors)}",
)

# --- 28. Locked overlap refuses the second birth, then retry succeeds --------
pl = MockProvider()
birth_lock_backend = ThreadingBirthLockBackend()
first = VaultKeySystem(pl, USER, SECRET, SALT, birth_lock_backend=birth_lock_backend)
second = VaultKeySystem(pl, USER, SECRET, SALT, birth_lock_backend=birth_lock_backend)
first_piece3_entered = threading.Event()
allow_first_piece3 = threading.Event()
orig_pl_upload = pl.upload_file


def paused_first_piece3_upload(folder_path, name, content):
    if (
        folder_path == AUTH
        and name == PIECE3_FILE
        and threading.current_thread().name == "birth-first"
    ):
        first_piece3_entered.set()
        _wait_event(allow_first_piece3, "release of first piece3 write")
    return orig_pl_upload(folder_path, name, content)


pl.upload_file = paused_first_piece3_upload
first_errors = []


def run_first_birth():
    try:
        first.birth()
    except Exception as exc:
        first_errors.append(exc)


first_thread = threading.Thread(target=run_first_birth, name="birth-first")
first_thread.start()
first_entered = first_piece3_entered.wait(5)
overlap_refused = False
if first_entered:
    try:
        second.birth()
    except VaultBirthLockError:
        overlap_refused = True
allow_first_piece3.set()
first_thread.join(8)
retry_unlocked = False
retry_error = None
try:
    second.birth()
    retry_session = second.unlock()
    retry_unlocked = retry_session.user_id == USER
except Exception as exc:
    retry_error = repr(exc)
piece3_uploads = sum(
    1 for op, path in pl.calls if op == "upload_file" and path == f"{AUTH}/{PIECE3_FILE}"
)
check(
    "server-side birth lock refuses overlap and retry preserves consistent pieces",
    first_entered
    and overlap_refused
    and not first_errors
    and not first_thread.is_alive()
    and retry_unlocked
    and piece3_uploads == 1,
    f"piece3_uploads={piece3_uploads}" + (f" retry_error={retry_error}" if retry_error else ""),
)

# --- 29. Lock ownership is verified on release --------------------------------
ownership_backend = ThreadingBirthLockBackend()
owned_token = ownership_backend.acquire("ownership-user")
wrong_release_refused = False
try:
    ownership_backend.release("ownership-user", "not-the-owner")
except VaultBirthLockError:
    wrong_release_refused = True
still_locked = False
try:
    ownership_backend.acquire("ownership-user")
except VaultBirthLockError:
    still_locked = True
ownership_backend.release("ownership-user", owned_token)
reacquired = False
try:
    next_token = ownership_backend.acquire("ownership-user")
    ownership_backend.release("ownership-user", next_token)
    reacquired = True
except VaultBirthLockError:
    reacquired = False
check(
    "birth lock release requires ownership and releases cleanly",
    wrong_release_refused and still_locked and reacquired,
)

# -----------------------------------------------------------------------------
print()
passed = sum(1 for _, ok, _ in results if ok)
print(f"RESULT: {passed}/{len(results)} checks passed")
if passed != len(results):
    print("FAILURES:")
    for n, ok, d in results:
        if not ok:
            print("  FAIL -", n, d)
    sys.exit(1)
