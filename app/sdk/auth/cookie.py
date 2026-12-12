"""
Semptify Auth SDK — Cookie Auth
================================
HMAC-signed user ID cookie: tamper-proof, zero overhead, no database hit.

Format:  <user_id>.<hmac_signature>
Example: GU7x9kM2pQ.a3f8c2d1e4b7...

Zero framework dependencies in the core logic.

Wraps app.core.cookie_auth — single source of truth stays in core. There is
no separate SDK cookie writer: issuance delegates to the core single issuing
authority so cookie name, lifetime, flags, and the atomic idle marker can
never diverge (see AGENTS.md — "Standing Security Rule: Cookie Issuance
Requires Fresh Cryptographic Proof").
"""

from app.core.cookie_auth import set_auth_cookie as _core_set_auth_cookie
from app.core.cookie_auth import sign_user_id, verify_user_id


class CookieAuth:
    """
    Stateless HMAC cookie auth helper.

    Usage:
        auth = CookieAuth(secret_key="your-secret")
        signed = auth.sign("GU7x9kM2pQ")
        user_id = auth.verify(cookie_value)  # None if tampered
    """

    def sign(self, user_id: str) -> str:
        """Sign a user_id for cookie storage."""
        return sign_user_id(user_id)

    def verify(self, cookie_value: str | None) -> str | None:
        """Verify cookie and return raw user_id, or None if invalid."""
        return verify_user_id(cookie_value)


def set_auth_cookie(response, user_id: str, secure: bool = True) -> str:
    """
    Set the HMAC-signed auth cookie on a response object.

    Compatibility adapter over ``app.core.cookie_auth.set_auth_cookie`` — the
    single issuing authority. All cookie attributes (name, lifetime, path,
    httponly, samesite) and the atomic idle-session marker are owned by core;
    this adapter adds nothing and subtracts nothing.

    Issuance is still restricted to the approved proof paths in the AGENTS.md
    standing rule — using this adapter does not make an endpoint an auth path.

    Works with FastAPI Response, Starlette Response, or any object
    with a set_cookie() method.

    Returns the signed cookie value.
    """
    signed = sign_user_id(user_id)
    _core_set_auth_cookie(response, user_id, secure=secure)
    return signed


def verify_auth_cookie(cookie_value: str | None) -> str | None:
    """
    Verify a semptify_uid cookie value.

    Returns raw user_id if valid, None if missing/tampered.
    """
    return verify_user_id(cookie_value)
