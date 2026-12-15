"""First-read overlay roundtrip probe — does DOCUMENT_EXTRACTION write+read work
through the real overlay manager on the local provider?"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ["SECURITY_MODE"] = "open"
os.environ["SEMPTIFY_ENV"] = "development"
os.environ["TESTING"] = "true"
_tmp = tempfile.mkdtemp(prefix="firstread_probe_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/probe.db"
os.environ["VAULT_DIR"] = f"{_tmp}/vault"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

LEASE = b"""LEASE AGREEMENT

This lease is entered into on January 15, 2026 between landlord
John Smith and tenant Jane Doe for the property at 123 Main Street,
Fargo, ND 58102.

Monthly rent: $950.00 due on the first of each month.
Security deposit: $950.00.
"""


async def main() -> None:
    from app.core.database import Base, get_engine
    from app.models import models  # noqa: F401

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    user_id = "probe-user-fr"
    from app.services.storage.local_disk import DEV_TOKEN
    from app.services.vault_upload_service import get_vault_service

    vault_service = get_vault_service()
    doc = await vault_service.upload(
        user_id=user_id,
        filename="lease.txt",
        content=LEASE,
        mime_type="text/plain",
        storage_provider="local",
        access_token=DEV_TOKEN,
        source_module="probe",
    )
    print(f"[1] uploaded {doc.vault_id}")

    # Direct: does mark_processed write a readable DOCUMENT_EXTRACTION overlay?
    from app.modules.document_center.public import build_descriptive_payload

    payload = build_descriptive_payload(LEASE.decode(), "lease.txt")
    out = await vault_service.mark_processed(
        vault_id=doc.vault_id,
        extracted_data=payload,
        access_token=DEV_TOKEN,
        storage_provider="local",
    )
    print(f"[2] mark_processed returned doc: {out is not None}")

    from app.services.storage import get_provider
    from app.services.unified_overlay_manager import get_unified_overlay_manager

    storage = get_provider("local", access_token=DEV_TOKEN)
    manager = await get_unified_overlay_manager(storage, user_id)
    resp = await manager.get_overlays(document_id=doc.safe_filename)
    overlays = getattr(resp, "overlays", None) or []
    types = [
        (ov.overlay_type.value if hasattr(ov.overlay_type, "value") else str(ov.overlay_type))
        for ov in overlays
    ]
    print(f"[3] overlay types now present: {types}")

    from app.modules.document_center.public import extraction_overlay_payload

    found = extraction_overlay_payload(overlays)
    if found:
        keys = sorted(found.keys())
        print(f"[4] extraction payload keys: {keys}")
        print(f"[5] summary: {found.get('summary')!r}")
        banned = {"issues", "recommended_action", "legal_basis", "key_points", "clauses"}
        print(f"[6] banned keys present: {sorted(banned & set(found.keys())) or 'NONE'}")
        print(f"[7] date entries have urgency fields: {any('days_until' in d or 'is_deadline' in d for d in found.get('dates', []))}")
    else:
        print("[4] NO extraction overlay payload found — ROUNDTRIP FAILED")


asyncio.run(main())
