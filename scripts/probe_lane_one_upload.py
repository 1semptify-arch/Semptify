"""Lane-one probe (2026-12-10): replicate the onboarding upload pipeline locally
and inspect what state exists afterward. Throwaway diagnostic — not shipped.

Questions (from handoffs/module-architecture-attack-and-plan-2026-12-10.md):
1. Which overlays exist for the vault doc right after upload+pipeline?
2. Does the intake record still hold extraction after a fresh engine load?
3. Is any DocumentPipelineIndex row created by this path?
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["SECURITY_MODE"] = "open"
os.environ["SEMPTIFY_ENV"] = "development"
os.environ["TESTING"] = "true"
_tmp = tempfile.mkdtemp(prefix="laneone_probe_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/probe.db"
os.environ["VAULT_DIR"] = f"{_tmp}/vault"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SAMPLE = b"""LEASE AGREEMENT

This lease is entered into on January 15, 2026 between landlord
John Smith and tenant Jane Doe for the property at 123 Main Street,
Fargo, ND 58102.

Monthly rent: $950.00 due on the first of each month.
Security deposit: $950.00.
Lease term: February 1, 2026 through January 31, 2027.

Late fee of $50 applies after the 5th of the month.
Tenant must give 30 days written notice before moving out.
"""


async def main() -> None:
    from app.core.database import Base, get_engine
    from app.models import models  # noqa: F401

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    user_id = "probe-user-1"

    # --- Step 1: upload exactly as onboarding verify does -------------------
    from app.services.vault_upload_service import VaultUploadService

    vault_service = VaultUploadService()
    doc = await vault_service.upload(
        user_id=user_id,
        filename="lease.txt",
        content=SAMPLE,
        mime_type="text/plain",
        storage_provider="local",
        source_module="probe",
    )
    print(f"[1] uploaded vault_id={doc.vault_id} safe_filename={doc.safe_filename}")

    # --- Step 2: background pipeline exactly as _ensure_pipeline does -------
    from app.services.document_intake import DocumentIntakeEngine
    from app.services.document_flow_orchestrator import DocumentFlowOrchestrator

    eng = DocumentIntakeEngine()
    intake_doc = await eng.intake_document(
        user_id=user_id,
        file_content=SAMPLE,
        filename="lease.txt",
        mime_type="text/plain",
        vault_id=doc.vault_id,
    )
    await eng.process_document(intake_doc.id)
    orch = DocumentFlowOrchestrator()
    flow = await orch.process_document_complete(doc_id=intake_doc.id, user_id=user_id)
    print(f"[2] pipeline flow status={flow['status']} stages={list(flow['stages'])}")

    # --- Q1: which overlays exist? -------------------------------------------
    overlays = []
    try:
        from app.services.storage import get_provider
        from app.services.storage.local_disk import DEV_TOKEN
        from app.services.unified_overlay_manager import get_unified_overlay_manager

        storage = get_provider("local", access_token=DEV_TOKEN)
        manager = await get_unified_overlay_manager(storage, user_id)
        resp = await manager.get_overlays(document_id=doc.safe_filename)
        overlays = getattr(resp, "overlays", None) or []
    except Exception as exc:
        print(f"[Q1] overlay fetch error: {exc}")
    types = []
    for ov in overlays:
        t = ov.overlay_type.value if hasattr(ov.overlay_type, "value") else str(ov.overlay_type)
        types.append(t)
    print(f"[Q1] overlays after upload+pipeline: {types or 'NONE'}")

    # --- Q2: extraction survival across engine reload ------------------------
    in_mem = eng.get_document(intake_doc.id)
    print(f"[Q2a] same-engine extraction present: {in_mem.extraction is not None}")
    fresh = DocumentIntakeEngine()
    reloaded = next((d for d in fresh.get_user_documents(user_id) if d.vault_id == doc.vault_id), None)
    if reloaded is None:
        print("[Q2b] fresh engine: NO intake record at all")
    else:
        print(f"[Q2b] fresh engine: record exists, extraction present: {reloaded.extraction is not None}, status={reloaded.status}")

    # --- Q2c: what is on server disk? ----------------------------------------
    disk = Path("data/intake/documents.json")
    if disk.exists():
        data = json.loads(disk.read_text())
        probe_docs = {k: v for k, v in data.items() if v.get("user_id") == user_id}
        for k, v in probe_docs.items():
            ext = v.get("extraction") or {}
            print(
                f"[Q2c] documents.json record: keys={sorted(v.keys())[:8]}..., "
                f"extraction_full_text_len={len((ext.get('full_text') or ''))}, "
                f"has_issues={'issues' in ext and bool(ext['issues'])}"
            )
    else:
        print("[Q2c] data/intake/documents.json does not exist")

    # --- Q3: pipeline index rows ---------------------------------------------
    from sqlalchemy import select

    from app.core.database import get_db_session
    from app.models.models import DocumentPipelineIndex

    async with get_db_session() as db:
        rows = (await db.execute(select(DocumentPipelineIndex))).scalars().all()
    print(f"[Q3] DocumentPipelineIndex rows: {len(rows)}")

    # --- Q4: what did the orchestrator write to server DB? --------------------
    try:
        from app.models.models import Contact, FormData  # type: ignore
        async with get_db_session() as db:
            for model, name in ((FormData, "FormData"), (Contact, "Contact")):
                try:
                    rows = (await db.execute(select(model))).scalars().all()
                    print(f"[Q4] {name} rows: {len(rows)}")
                except Exception as exc:
                    print(f"[Q4] {name} query error: {exc}")
    except ImportError as exc:
        print(f"[Q4] model import: {exc}")

    print(f"[done] artifacts in {_tmp}")


asyncio.run(main())
