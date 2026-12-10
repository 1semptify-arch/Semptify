from datetime import UTC, datetime, timedelta

from app.core.oauth_token_manager import OAuthToken
from app.core.utc import utc_now


def test_oauth_token_from_dict_session_shape():
    expires = utc_now() + timedelta(hours=1)
    token = OAuthToken.from_dict(
        {
            "user_id": "GUtest1234",
            "provider": "google_drive",
            "access_token": "token-abc",
            "refresh_token": "refresh-abc",
            "expires_at": expires.isoformat(),
        }
    )

    assert token.access_token == "token-abc"
    assert token.refresh_token == "refresh-abc"
    assert token.provider == "google_drive"
    assert token.expires_at is not None
    assert token.expires_at.tzinfo is not None
    assert not token.is_expired()


def test_oauth_token_from_dict_accepts_naive_datetime_as_utc():
    naive = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    token = OAuthToken.from_dict({"access_token": "token-abc", "expires_at": naive})

    assert token.expires_at is not None
    assert token.expires_at.tzinfo is not None
    assert not token.is_expired()
