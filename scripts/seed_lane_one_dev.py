"""Seed a lane-one dev user with god-mode storage + one unreviewed document.
Idempotent enough for repeated local runs. Not for production."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

USER_ID = "GUlaneone1"

LEASE = b"""LEASE AGREEMENT

This lease is entered into on January 15, 2026 between landlord
John Smith and tenant Jane Doe for the property at 123 Main Street,
Fargo, ND 58102.

Monthly rent: $950.00 due on the first of each month.
Security deposit: $950.00.
Lease term: February 1, 2026 through January 31, 2027.
"""


async def main() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.database import get_engine
    from app.core.key_derivation import encrypt_value as enc
    from app.core.oauth_token_manager import OAuthToken, token_manager
    from app.core.utc import utc_now
    from datetime import timedelta
    from app.models.models import Session as SessionModel, StorageConfig, User
    from app.services.storage.local_disk import DEV_TOKEN

    engine = get_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        existing = await s.get(User, USER_ID)
        if not existing:
            s.add(User(id=USER_ID, primary_provider="google_drive", storage_user_id=USER_ID, default_role="user"))
        from sqlalchemy import select

        sess = (await s.execute(select(SessionModel).where(SessionModel.user_id == USER_ID))).scalars().first()
        # expires_at must be far in the future: auto_refresh treats a NULL
        # expiry as immediately expired and attempts a real provider refresh,
        # which fails in god-mode dev and leaves overlay reads tokenless.
        far_future = utc_now() + timedelta(days=3650)
        if not sess:
            s.add(
                SessionModel(
                    user_id=USER_ID,
                    provider="google_drive",
                    access_token_encrypted=enc(DEV_TOKEN, USER_ID),
                    refresh_token_encrypted=enc("dev-refresh", USER_ID),
                    authenticated_at=utc_now(),
                    last_activity=utc_now(),
                    expires_at=far_future,
                )
            )
        else:
            sess.expires_at = far_future
        cfg = (await s.execute(select(StorageConfig).where(StorageConfig.user_id == USER_ID))).scalars().first()
        if not cfg:
            s.add(StorageConfig(user_id=USER_ID, primary_provider="google_drive", connected_providers="google_drive"))
        await s.commit()

    token_manager.store_token(
        USER_ID,
        OAuthToken(access_token=DEV_TOKEN, refresh_token="dev-refresh", expires_at=None, provider="google_drive"),
    )

    from app.services.vault_upload_service import get_vault_service

    service = get_vault_service()
    docs = []
    if not docs:
        import time as _t
        doc = await service.upload(
            user_id=USER_ID,
            filename=f"lease-{int(_t.time())}.txt",
            content=LEASE,
            mime_type="text/plain",
            storage_provider="local",
            access_token=DEV_TOKEN,
            source_module="seed",
        )
        print(f"seeded doc: {doc.vault_id}")
    else:
        print(f"doc already present: {docs[0].vault_id}")

    from app.core.cookie_auth import sign_user_id

    print(f"cookie: semptify_uid={sign_user_id(USER_ID)}")


asyncio.run(main())
