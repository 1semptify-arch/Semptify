"""Vault Key model — four-piece crypto prototype (sandbox proof, not production code).

Implements Brad's design as captured 2026-12-08 in the queue design log:

  piece1 — server secret (server-held, outside vault)
  piece2 — per-user salt (server DB, outside vault)
  piece3 — user key (inside vault, plaintext-at-rest, invisible, vault-bound)
  key4   — master content key; exists at rest only SEALED inside the vault;
           unsealed in memory for the milliseconds of the unlock, then gone.

Derivation order is FIXED and part of the security (correct order or nothing):
  server_fold = HKDF(ikm=piece1,            info="semptify-server-fold")
  unwrap_key  = HKDF(ikm=piece3, salt=piece2,
                     info="vault-master:" + user_id + ":" + server_fold)

Sealed key4  = AES-256-GCM(unwrap_key)[key4],  aad = user_id
Content files = AES-256-GCM(key4)[content],    aad = vault path
Every sealed blob is byte0=format version, bytes1-12=nonce, then
ciphertext+tag; the version byte is authenticated as part of the AAD.

Session token = minted at unlock: signed payload {id, user, expiry, scope},
HMAC-signed with the server secret. Modules present the token; the server
verifies — they never see key4.

Birth ceremony is RESUMABLE: it inspects artifact presence and completes
whatever is missing, never regenerating piece3 (regenerating it would orphan
the sealed key4 forever). Birth writes NO user content — content begins only
after the ceremony completes, so an interrupted birth never strands data.
Piece3 recovery is ordered before any write: a missing or corrupted piece3 may
be regenerated only when neither sealed key material nor key-dependent state
exists; otherwise birth refuses before touching it. Regeneration safety is
classification-based rather than location-based: registered operational
artifacts never block key4 resealing, while encrypted config, user content,
and every unclassified artifact fail closed. The sandbox token backup is a
recreatable probe; production token backups require their own explicit
classification before this model is adopted.

Birth is also SERIALIZED per user. Idempotency is sufficient only after
serialization: without a mutex, two overlapping births can write different
piece3 values and then interleave sealed-key writes so the final piece3 no
longer unseals the final key4. The minimum correct protection is therefore a
server-side per-user birth lock. No lock artifact is written to the vault;
production must inject a backend that is atomic across server instances and
crash-releasing (for example a database advisory lock or transactional row
lock). The sandbox default models that service for threads in this process.
If no lock backend is available, birth fails closed.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_mod
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ROOT = "Semptify5.0"
VAULT = f"{ROOT}/Vault"
SYSTEM = f"{ROOT}/.semptify"
AUTH = f"{SYSTEM}/auth"

PIECE3_FILE = "piece3.key"
SEALED_KEY4_FILE = "master.key.sealed"
TOKEN_BACKUP_FILE = "token.enc"

SESSION_TTL_SECONDS = 3600

SEALED_BLOB_FORMAT_VERSION = 1
SEALED_BLOB_VERSION_BYTE = bytes([SEALED_BLOB_FORMAT_VERSION])
SEALED_BLOB_NONCE_LEN = 12
SEALED_BLOB_TAG_LEN = 16
SEALED_BLOB_MIN_LEN = 1 + SEALED_BLOB_NONCE_LEN + SEALED_BLOB_TAG_LEN

KEY_SYSTEM_OPERATIONAL_FILES = frozenset({
    (AUTH, PIECE3_FILE),
    (AUTH, SEALED_KEY4_FILE),
    (AUTH, TOKEN_BACKUP_FILE),
})


class VaultError(Exception):
    """Base for all vault-key failures — never silent, always explicit."""


class VaultLockedError(VaultError):
    """Unlock failed — wrong pieces, tampering, or corruption."""


class VaultStateError(VaultError):
    """Vault state inconsistent — partial birth, missing artifacts."""


class VaultBlobFormatError(VaultError):
    """Sealed blob uses an unsupported format version."""


class VaultBirthLockError(VaultStateError):
    """Birth is already locked, or lock ownership cannot be proven."""


class ThreadingBirthLockBackend:
    """Thread-safe sandbox reference for the required server-side birth mutex.

    The production contract behind this interface must be atomic across every
    server instance and must release automatically if the holder dies (for
    example a Postgres advisory lock or transactional row lock held for the
    ceremony). This in-memory implementation models those semantics only for
    cooperating threads inside this sandbox process; it is not a distributed
    lock and is not itself the production design.
    """

    def __init__(self):
        self._mutex = threading.Lock()
        self._held: dict[str, str] = {}

    def acquire(self, user_id: str) -> str:
        """Take the per-user birth lock or fail immediately, never wait silently."""
        token = os.urandom(16).hex()
        with self._mutex:
            if user_id in self._held:
                raise VaultBirthLockError(
                    f"vault birth already in progress for user {user_id} — retry after the active ceremony finishes"
                )
            self._held[user_id] = token
        return token

    def release(self, user_id: str, token: str):
        """Release only the exact owned lock token; mismatches are loud."""
        with self._mutex:
            held = self._held.get(user_id)
            if held != token:
                raise VaultBirthLockError(
                    "birth lock ownership mismatch — refusing to release a lock owned by another ceremony"
                )
            del self._held[user_id]


# The sandbox has no database server, so this process-wide object models the
# singleton server-side lock service. Production must inject a real backend
# rather than treating this in-memory object as sufficient across processes.
SANDBOX_BIRTH_LOCK_BACKEND = ThreadingBirthLockBackend()


# ---------------------------------------------------------------------------
# Key derivation — fixed order, documented, not reorderable
# ---------------------------------------------------------------------------

def server_fold(piece1: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"semptify-server-fold"
    ).derive(piece1)


def derive_unwrap_key(piece1: bytes, piece2: bytes, piece3: bytes, user_id: str) -> bytes:
    fold = server_fold(piece1)
    info = b"vault-master:" + user_id.encode() + b":" + fold
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=piece2, info=info
    ).derive(piece3)


def _versioned_aad(aad: bytes, version: int = SEALED_BLOB_FORMAT_VERSION) -> bytes:
    return bytes([version]) + aad


def seal_blob(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    """Encrypt into byte0=version, bytes1-12=nonce, then ciphertext+tag."""
    nonce = os.urandom(SEALED_BLOB_NONCE_LEN)
    sealed = AESGCM(key).encrypt(nonce, plaintext, _versioned_aad(aad))
    return SEALED_BLOB_VERSION_BYTE + nonce + sealed


def unseal_blob(key: bytes, blob: bytes, aad: bytes) -> bytes:
    """Decrypt a versioned sealed blob, failing closed on unsupported formats."""
    if len(blob) < SEALED_BLOB_MIN_LEN:
        raise VaultLockedError(
            f"sealed blob truncated: expected at least {SEALED_BLOB_MIN_LEN} bytes, found {len(blob)}"
        )
    version = blob[0]
    if version != SEALED_BLOB_FORMAT_VERSION:
        raise VaultBlobFormatError(f"unsupported sealed blob format version: {version}")
    nonce = blob[1 : 1 + SEALED_BLOB_NONCE_LEN]
    ct = blob[1 + SEALED_BLOB_NONCE_LEN :]
    return AESGCM(key).decrypt(nonce, ct, _versioned_aad(aad, version))


# ---------------------------------------------------------------------------
# Session token — minted at unlock, HMAC-signed, expiring, user-bound
# ---------------------------------------------------------------------------

@dataclass
class SessionToken:
    token_id: str
    user_id: str
    expires_at: float
    scope: str
    signature: str


def _sign_session(payload: bytes, server_secret: bytes) -> str:
    return hmac_mod.new(server_secret, payload, hashlib.sha256).hexdigest()


def mint_session(user_id: str, server_secret: bytes, scope: str = "vault-rw",
                 ttl: int = SESSION_TTL_SECONDS, now: float | None = None) -> SessionToken:
    now = time.time() if now is None else now
    token_id = os.urandom(16).hex()
    expires = now + ttl
    payload = f"{token_id}|{user_id}|{expires}|{scope}".encode()
    return SessionToken(token_id, user_id, expires, scope, _sign_session(payload, server_secret))


def verify_session(token: SessionToken, user_id: str, server_secret: bytes,
                   now: float | None = None) -> bool:
    now = time.time() if now is None else now
    payload = f"{token.token_id}|{token.user_id}|{token.expires_at}|{token.scope}".encode()
    expected = _sign_session(payload, server_secret)
    if not hmac_mod.compare_digest(expected, token.signature):
        return False
    if token.user_id != user_id:
        return False
    if now >= token.expires_at:
        return False
    return True


# ---------------------------------------------------------------------------
# The vault key system
# ---------------------------------------------------------------------------

class VaultKeySystem:
    def __init__(self, provider, user_id: str, server_secret: bytes, user_salt: bytes | None = None,
                 server_secret_history: list[bytes] | None = None,
                 birth_lock_backend=SANDBOX_BIRTH_LOCK_BACKEND):
        self.provider = provider
        self.user_id = user_id
        self.server_secret = server_secret
        # piece2 — per-user salt, server-side. Generated once per user at birth.
        self.user_salt = user_salt
        self.server_secret_history = server_secret_history or []
        # Server-side birth mutex. The sandbox default models the singleton
        # lock service; production must inject a cross-instance backend. None
        # is not "unlocked" — it makes birth fail closed.
        self.birth_lock_backend = birth_lock_backend
        self._operational_files = set(KEY_SYSTEM_OPERATIONAL_FILES)
        self._key_dependent_state_files: set[tuple[str, str]] = set()
        # key4 lives here ONLY during an unlocked moment — never persisted.
        self._key4: bytes | None = None

    def register_operational_file(self, folder: str, name: str):
        """Declare an artifact key-independent or safely recreatable during birth."""
        artifact = (folder, name)
        self._key_dependent_state_files.discard(artifact)
        self._operational_files.add(artifact)

    def register_key_dependent_state_file(self, folder: str, name: str):
        """Declare non-recreatable state that key4 regeneration must never orphan."""
        artifact = (folder, name)
        self._operational_files.discard(artifact)
        self._key_dependent_state_files.add(artifact)

    # -- birth ceremony ----------------------------------------------------

    @contextmanager
    def _birth_lock(self):
        """Hold the mandatory per-user birth mutex for one complete ceremony."""
        backend = self.birth_lock_backend
        if backend is None:
            raise VaultStateError(
                "birth lock backend unavailable — refusing vault birth rather than racing key artifacts"
            )
        token = backend.acquire(self.user_id)
        try:
            yield
        finally:
            backend.release(self.user_id, token)

    def birth(self) -> dict:
        """Create the vault key structure under the per-user server-side lock.

        The lock is mandatory rather than optional defense-in-depth: idempotent
        artifact inspection fixes retry-after-completion, but it cannot stop two
        active ceremonies from generating different piece3 values and then
        interleaving sealed-key writes into a permanently mismatched pair. A
        missing backend is therefore a loud state failure, and an already-held
        lock is a loud in-progress failure. Either caller can retry after the
        active ceremony finishes; the artifact-level ceremony itself remains
        resumable and idempotent.
        """
        with self._birth_lock():
            return self._birth_locked()

    def _birth_locked(self) -> dict:
        """Artifact-level birth steps. Caller must hold the user birth lock.

        Resumable — safe to re-run after interruption; REFUSES nothing but
        never regenerates existing pieces. Order is load-bearing:
        structure -> piece3 -> key4 sealed -> token backup. No user content is
        ever written during birth.
        """
        report = {"resumed_from": None, "steps_completed": []}

        # Step 1 — structure (idempotent by provider contract)
        for folder in (ROOT, VAULT, SYSTEM, AUTH):
            self.provider.create_folder(folder)
        report["steps_completed"].append("structure")

        # Step 2 — piece3: create once, regenerate ONLY when neither sealed key
        # material nor key-dependent state exists. That check happens before
        # every write: overwriting a missing/corrupted piece3 first would destroy
        # the recovery evidence the later key4 refusal is meant to protect.
        piece3 = None
        sealed_key_exists = self.provider.file_exists(AUTH, SEALED_KEY4_FILE)
        if self.provider.file_exists(AUTH, PIECE3_FILE):
            piece3 = self.provider.download_file(AUTH, PIECE3_FILE)
            if len(piece3) != 32:
                if sealed_key_exists or self._key_dependent_state_exists():
                    raise VaultStateError(
                        f"piece3 corrupted: expected 32 bytes, found {len(piece3)} — "
                        "sealed key material or key-dependent state exists; "
                        "unrecoverable by design, NOT reseeded"
                    )
                piece3 = None  # no key-dependent state yet: safe to regenerate
            else:
                report["resumed_from"] = report["resumed_from"] or "piece3-exists"
        elif sealed_key_exists or self._key_dependent_state_exists():
            raise VaultStateError(
                "piece3 missing while sealed key material or key-dependent state exists — "
                "refusing birth regeneration; unrecoverable by design, NOT reseeded"
            )
        if piece3 is None:
            piece3 = os.urandom(32)
            self.provider.upload_file(AUTH, PIECE3_FILE, piece3)
        report["steps_completed"].append("piece3")

        # Step 3 — key4: generate in memory, seal, evaporate.
        # If a sealed key already exists, VERIFY it actually unseals before
        # accepting it — a crash mid-write leaves a plausible-looking corpse.
        # Missing or unreadable keys use one safety rule: regeneration is safe
        # only while no non-recreatable key-dependent state exists.
        need_seal = True
        if self.provider.file_exists(AUTH, SEALED_KEY4_FILE):
            try:
                self._unseal_key4()
                need_seal = False
                report["resumed_from"] = report["resumed_from"] or "sealed-key4-exists"
            except (VaultLockedError, VaultStateError):
                pass  # classified below before any regeneration is allowed
        if need_seal and self._key_dependent_state_exists():
            raise VaultStateError(
                "sealed master key is missing or fails authentication AND key-dependent state exists — "
                "never silently regenerating (that would destroy the data it protects); "
                "escalate to recovery tooling"
            )
        key4_rewritten = False
        if need_seal:
            key4 = os.urandom(32)
            if self.user_salt is None:
                self.user_salt = os.urandom(32)
            unwrap = derive_unwrap_key(self.server_secret, self.user_salt, piece3, self.user_id)
            sealed = seal_blob(unwrap, key4, self.user_id.encode())
            self.provider.upload_file(AUTH, SEALED_KEY4_FILE, sealed)
            key4 = None  # evaporate — never at rest in usable form
            del key4
            key4_rewritten = True
        report["steps_completed"].append("key4-sealed")

        # Step 4 — token backup placeholder (encrypted provider token would go
        # here in production; prototype proves the write ordering only). The
        # sandbox placeholder is recreatable operational state, so a key rewrite
        # must re-seal it instead of leaving bytes bound to the orphaned key.
        token_exists = self.provider.file_exists(AUTH, TOKEN_BACKUP_FILE)
        token_needs_write = key4_rewritten or not token_exists
        key4 = None
        if token_exists and not token_needs_write:
            key4 = self._unseal_key4()
            try:
                unseal_blob(
                    key4,
                    self.provider.download_file(AUTH, TOKEN_BACKUP_FILE),
                    b"token-backup",
                )
            except (VaultLockedError, InvalidTag):
                token_needs_write = True
        if token_needs_write:
            if key4 is None:
                key4 = self._unseal_key4()  # uses the pieces just written
            probe = os.urandom(16)
            enc = seal_blob(key4, probe, b"token-backup")
            self.provider.upload_file(AUTH, TOKEN_BACKUP_FILE, enc)
        if key4 is not None:
            key4 = None
            del key4
        report["steps_completed"].append("token-backup")
        return report

    # -- unlock ceremony ---------------------------------------------------

    def _read_piece3(self) -> bytes:
        try:
            piece3 = self.provider.download_file(AUTH, PIECE3_FILE)
        except FileNotFoundError:
            raise VaultStateError("piece3 missing — vault uninitialized or corrupted")
        if len(piece3) != 32:
            raise VaultStateError(f"piece3 corrupted: expected 32 bytes, found {len(piece3)}")
        return piece3

    def _unseal_key4(self, server_secret: bytes | None = None) -> bytes:
        secret = server_secret or self.server_secret
        piece3 = self._read_piece3()
        if self.user_salt is None:
            raise VaultStateError("user salt (piece2) unavailable — server-side state missing")
        try:
            sealed = self.provider.download_file(AUTH, SEALED_KEY4_FILE)
        except FileNotFoundError:
            raise VaultStateError("sealed master key missing — vault corrupted")
        unwrap = derive_unwrap_key(secret, self.user_salt, piece3, self.user_id)
        try:
            return unseal_blob(unwrap, sealed, self.user_id.encode())
        except VaultBlobFormatError:
            raise
        except Exception:
            raise VaultLockedError(
                "master key unseal failed — wrong pieces, wrong order, or tampering detected"
            )

    def unlock(self) -> SessionToken:
        """The ceremony: raw storage read of sealed bytes -> combine pieces in
        correct order -> unseal key4 in memory -> mint the session token.
        key4 stays in memory only, bound to this object for the session."""
        # try current secret, then history (rotation grace)
        secrets = [self.server_secret] + list(self.server_secret_history)
        last_err = None
        for secret in secrets:
            try:
                self._key4 = self._unseal_key4(secret)
                break
            except VaultLockedError as e:
                last_err = e
        else:
            raise last_err or VaultLockedError("unlock failed")
        return mint_session(self.user_id, self.server_secret)

    def lock(self):
        """End of the milliseconds — key4 evaporates."""
        self._key4 = None

    # -- content operations (require valid session) -------------------------

    def _check_session(self, session: SessionToken):
        if not verify_session(session, self.user_id, self.server_secret):
            raise VaultLockedError("session invalid, expired, forged, or wrong user")
        if self._key4 is None:
            raise VaultLockedError("vault locked — run the unlock ceremony")

    def write_content(self, session: SessionToken, folder: str, name: str, plaintext: bytes):
        self._check_session(session)
        if not self.provider.folder_exists(folder):
            self.provider.create_folder(folder)
        aad = f"{folder}/{name}".encode()
        sealed = seal_blob(self._key4, plaintext, aad)
        self.provider.upload_file(folder, name, sealed)

    def read_content(self, session: SessionToken, folder: str, name: str) -> bytes:
        self._check_session(session)
        blob = self.provider.download_file(folder, name)
        aad = f"{folder}/{name}".encode()
        try:
            return unseal_blob(self._key4, blob, aad)
        except VaultBlobFormatError:
            raise
        except Exception:
            raise VaultLockedError(
                f"content authentication failed for {folder}/{name} — "
                "tampering or corruption detected, NOT silent"
            )

    def _key_dependent_state_exists(self) -> bool:
        """True when resealing key4 could orphan non-recreatable state.

        Artifact classification is explicit and fail-closed: registered
        operational artifacts never block regeneration; registered key-dependent
        state always blocks it; unclassified files also block it because the
        safe failure is refusal, never silent data loss.
        """
        for folder in self.provider.list_folders():
            for name in self.provider.list_files(folder):
                artifact = (folder, name)
                if artifact in self._key_dependent_state_files:
                    return True
                if artifact in self._operational_files:
                    continue
                return True
        return False

    def _user_content_exists(self) -> bool:
        """Backward-compatible name for the key-dependent state safety check."""
        return self._key_dependent_state_exists()

    # -- forensics -----------------------------------------------------------

    def piece3_plaintext(self) -> bytes:
        """Test-only access to the raw piece3 — proves what is (and isn't) at rest."""
        return self.provider.raw_bytes(AUTH, PIECE3_FILE)

    def key4_in_memory(self) -> bytes | None:
        """Test-only — proves when key4 does and doesn't exist."""
        return self._key4
