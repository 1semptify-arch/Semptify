"""Document Center module contracts — SSOT for DC API signatures.

Read these before calling any DC endpoint. If a method or field is not here,
it does not exist. Do not invent signatures.
"""

from app.core.module_contracts import ContractStage, FunctionGroupContract, register_function_group

register_function_group(
    FunctionGroupContract(
        module="document_center",
        group_name="dc_list",
        title="Document Center List (SSOT)",
        description=(
            "CANONICAL document list for the DC left rail. Reads the tenant's vault.db "
            "`documents` index (canonical — written only by the intake pipeline) merged "
            "with the Postgres vault file index. `documents` is the filed list: only docs "
            "whose required fields have been answered (verification_state != 'unverified'). "
            "`pending_documents` holds indexed-but-unanswered docs and stored files ingest "
            "has not registered — the resumable 'still needs your answers' lane. "
            "`processed_document_count` comes from vault_meta (no per-render COUNT(*)). "
            "Each item: id, filename, uploaded_at, document_type, overlay_count "
            "(null — real count requires per-doc cloud fetch), verification_state "
            "('unverified'|'in_review'|'verified'|'mismatched'). "
            "Call dc_overlays for the authoritative overlay count per document."
        ),
        inputs=("user_id",),
        outputs=(
            "documents",
            "pending_documents",
            "processed_document_count",
            "total",
            "generated_at",
        ),
        dependencies=("app.modules.document_center.router", "app.services.vault_upload_service"),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="document_center",
        group_name="dc_unlocks",
        title="Document Center Unlocks (SSOT)",
        description=(
            "CANONICAL unlock state computation for DC feature modules. "
            "Iterates all VaultDocuments for a user, synthesizes overlay scores in memory (no cloud I/O), "
            "and checks four thresholds: Timeline (1 doc Dates+Parties>=80%), "
            "Journal (2+ docs overall>=60%), Contact Manager (Parties==100%), "
            "Case Builder (3+ docs overall>=80%). "
            "Returns unlocks list with name/icon/threshold/unlocked/progress per item."
        ),
        inputs=("user_id",),
        outputs=("unlocks", "doc_count", "generated_at"),
        dependencies=("app.modules.document_center.router", "app.services.vault_upload_service"),
        deterministic=False,
    )
)

register_function_group(
    FunctionGroupContract(
        module="document_center",
        group_name="dc_overlays",
        title="Document Center Overlays (SSOT)",
        description=(
            "CANONICAL overlay progress data for the DC right panel. "
            "Reads REAL overlays from UnifiedOverlayManager.get_overlays() in the user's "
            "cloud storage, keyed by document_id = doc.safe_filename. "
            "Maps real overlay payloads to 6 progress items: Certified Upload, Document Type, "
            "Text Extraction, Dates, Parties, Amounts. "
            "NO DB FALLBACK. If no real overlays exist or cloud is unavailable, returns "
            "an honest status message derived from DocumentPipelineIndex.deep_ocr_status "
            "(pending/processing/complete/failed/needs_reprocess) with overlay_source='pipeline'. "
            "Returns has_data, overall_pct, overlays, overlay_count, overlay_source "
            "('real'|'pipeline'), status, message, detail."
        ),
        inputs=("vault_id", "user_id"),
        outputs=("has_data", "overall_pct", "overlays", "overlay_count", "overlay_source", "status"),
        dependencies=(
            "app.modules.document_center.router",
            "app.services.vault_upload_service",
            "app.services.unified_overlay_manager",
            "app.core.oauth_token_manager",
        ),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="document_center",
        group_name="dc_view",
        title="Document Center View (SSOT)",
        description=(
            "CANONICAL inline document stream for the DC viewer iframe. "
            "Authenticates via session cookie (same-origin iframe). "
            "Fetches file bytes from vault storage and returns them with "
            "Content-Disposition: inline so the browser renders PDF/image natively. "
            "Returns 503 if the user's OAuth token is missing (needs reconnect)."
        ),
        inputs=("vault_id", "user_id"),
        outputs=("file_bytes", "mime_type", "filename"),
        dependencies=(
            "app.modules.document_center.router",
            "app.services.vault_upload_service",
            "app.core.oauth_token_manager",
        ),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="document_center",
        group_name="dc_set_type",
        title="Document Center Set Document Type (SSOT)",
        description=(
            "CANONICAL document type setter for the DC viewer dropdown. "
            "Called when the tenant identifies or corrects a document's type. "
            "Validates against the allowed set: lease, notice_to_vacate, repair_request, "
            "rent_receipt, move_in_inspection, court_summons, correspondence, other. "
            "Persistence (vault update + overlay creation) is wired in Slice 4."
        ),
        inputs=("doc_id", "document_type", "user_id"),
        outputs=("ok", "doc_id", "document_type", "note"),
        dependencies=("app.modules.document_center.router",),
        deterministic=False,
    )
)

register_function_group(
    FunctionGroupContract(
        module="document_center",
        group_name="first_read",
        title="First Read — Descriptive Quick Read (SSOT)",
        description=(
            "CANONICAL lane-one quick read. ensure_first_read(user_id, vault_id) is an "
            "idempotent step: if a DOCUMENT_EXTRACTION overlay exists in the user's vault "
            "it returns it; otherwise it starts extraction from the vault bytes in the "
            "background and returns pending (the caller polls). read_summary(user_id, vault_id) "
            "returns the stored read plus the tenant's confirmation state, or None when no "
            "read exists. The read is DESCRIPTIVE ONLY — document type, plain summary, dates, "
            "amounts, party names as written, counts, extracted text — enforced by "
            "DESCRIPTIVE_ALLOWLIST in app/modules/document_center/public.py. Never issues, "
            "recommendations, legal references, or urgency scores. Nothing is written to "
            "data/intake/documents.json, no DocumentPipelineIndex row is created, and no "
            "extracted content touches Postgres. `confirmed` is the MD1 gate: a share bundle "
            "may include the read ONLY when the tenant has tapped 'Looks right'."
        ),
        inputs=("user_id", "vault_id"),
        outputs=("status", "read", "confirmed"),
        dependencies=(
            "app.modules.document_center.public",
            "app.services.vault_upload_service",
            "app.services.document_intake",
        ),
        deterministic=False,
    )
)

register_function_group(
    FunctionGroupContract(
        module="document_center",
        group_name="dc_vault_intake",
        title="Document Center Vault Intake (SSOT)",
        description=(
            "CANONICAL production upload/process surface for browser document intake. "
            "POST /api/dc/intake/upload/auto accepts multipart file bytes, stores the original "
            "through VaultUploadService, analyzes those same bytes in memory with Pass 1 "
            "classifier/extractor logic, writes only vault overlays/index state, and returns "
            "the legacy-compatible id/vault_id/doc_type/issues_found/extracted_data response. "
            "POST /api/dc/intake/process/vault/{vault_id} reprocesses bytes fetched transiently "
            "from the tenant's vault. Neither endpoint creates data/intake files, "
            "documents.json records, or DocumentPipelineIndex rows. overlay_record_ids is retained "
            "for response-shape compatibility but is empty because mark_processed does not return "
            "created overlay ids; no production browser caller consumes it. Detailed issue lists are "
            "ephemeral response data; persisted extraction overlays remain descriptive-only "
            "under the lane-one first-read boundary."
        ),
        inputs=(
            "file",
            "vault_id?",
            "document_type?",
            "description?",
            "tags?",
            "access_token?",
            "storage_provider?",
            "user_id",
        ),
        outputs=(
            "id",
            "vault_id",
            "filename",
            "status",
            "doc_type",
            "message",
            "overlay_record_ids",
            "extracted_data",
            "segments",
            "timeline_events",
            "issues_found",
        ),
        dependencies=(
            "app.modules.document_center.intake_router",
            "app.modules.document_center.vault_intake",
            "app.services.vault_upload_service",
            "app.services.document_intake",
        ),
        deterministic=False,
        stages=(
            ContractStage(
                id="upload_file",
                label="Choose a document",
                action="Add document",
                requires=("file",),
                subject="user",
                verb="upload",
                object="a document",
                ui_component="pages/intake_upload_guide.html",
                next_condition="file_selected == true",
            ),
            ContractStage(
                id="read_document",
                label="Semptify reads it",
                action="Continue",
                subject="system",
                verb="reads",
                object="the document",
                next_condition="processing_complete == true",
            ),
            ContractStage(
                id="check_record",
                label="Check the record",
                action="Done",
                subject="user",
                verb="check",
                object="the saved record",
                next_condition="record_reviewed == true",
            ),
        ),
    )
)
