"""Legacy intake module registration helper — FunctionGroupContracts.

This module is NOT the production render_mvp upload door. Browser uploads use
Document Center's vault-first `/api/dc/intake/upload/auto`; these legacy intake
endpoints remain for non-MVP compatibility and still depend on the disk-backed
DocumentIntakeEngine if mounted.
"""

from app.core.module_contracts import ContractStage, FunctionGroupContract, register_function_group

# --- Upload Endpoints ---

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_upload",
        title="Legacy Intake Upload",
        description=(
            "LEGACY non-MVP single-file upload endpoint. Accepts a file, stores it, "
            "and queues it for processing through the disk-backed intake engine. "
            "Production tenant UI uploads use /api/dc/intake/upload/auto instead."
        ),
        inputs=("file", "user_id"),
        outputs=("doc_id", "filename", "status"),
        dependencies=("app.modules.intake.router",),
        deterministic=False,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_upload_auto",
        title="Legacy Intake Upload and Auto-Process",
        description=(
            "LEGACY non-MVP upload-and-process endpoint. Accepts a file, stores it, "
            "processes it immediately (classify, extract, detect issues), and "
            "returns the full result. Production 'Add Record' uploads use "
            "/api/dc/intake/upload/auto instead."
        ),
        inputs=("file", "user_id"),
        outputs=("doc_id", "document_type", "issues_found", "dates", "amounts", "parties", "status"),
        dependencies=("app.modules.intake.router", "app.modules.documents.router"),
        deterministic=False,
        # Grammar-to-UI proof of concept: one paragraph, one primary task.
        # subject + verb + object = the sentence the step renders;
        # next_condition = the rule that lets the paragraph continue.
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

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_upload_batch",
        title="Intake Batch Upload (legacy non-MVP)",
        description=(
            "LEGACY non-MVP batch upload endpoint. Accepts multiple files at once, "
            "stores and processes each, returns per-file results. "
            "Used when the tenant drops a folder of documents."
        ),
        inputs=("files", "user_id"),
        outputs=("results", "total", "succeeded", "failed"),
        dependencies=("app.modules.intake.router",),
        deterministic=False,
    )
)

# --- Processing ---

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_process_vault",
        title="Legacy Intake Process from Vault",
        description=(
            "LEGACY non-MVP process endpoint for a document already in the vault. "
            "Re-runs the disk-backed intake pipeline on an existing vault file. "
            "Production reprocessing uses /api/dc/intake/process/vault/{vault_id}."
        ),
        inputs=("doc_id", "user_id"),
        outputs=("doc_id", "document_type", "issues_found", "status"),
        dependencies=("app.modules.intake.router",),
        deterministic=False,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_process",
        title="Intake Process Document (legacy non-MVP)",
        description=(
            "LEGACY non-MVP processing of an uploaded document. Runs classification, "
            "extraction, and issue detection. Returns the processed document."
        ),
        inputs=("doc_id", "user_id"),
        outputs=("doc_id", "status", "document_type"),
        dependencies=("app.modules.intake.router",),
        deterministic=False,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_status",
        title="Intake Processing Status (legacy non-MVP)",
        description=(
            "LEGACY non-MVP status check for a processing document. Returns current "
            "status (queued, processing, completed, failed) and progress info."
        ),
        inputs=("doc_id",),
        outputs=("doc_id", "status", "progress"),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

# --- Retrieval ---

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_list_documents",
        title="Intake List Documents (legacy non-MVP)",
        description=(
            "LEGACY non-MVP list of intake documents for a user. Supports filtering by "
            "status. Returns document summaries with processing status."
        ),
        inputs=("user_id", "status?"),
        outputs=("documents",),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_get_document",
        title="Intake Get Document (legacy non-MVP)",
        description=(
            "LEGACY non-MVP retrieval of a specific intake document with all extraction "
            "results. Returns the full document record."
        ),
        inputs=("doc_id",),
        outputs=("document",),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_get_issues",
        title="Intake Document Issues (legacy non-MVP)",
        description=(
            "LEGACY non-MVP list of detected issues for a document. Returns issues "
            "with severity, description, and suggested actions."
        ),
        inputs=("doc_id",),
        outputs=("issues",),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_get_dates",
        title="Intake Document Dates (legacy non-MVP)",
        description=(
            "LEGACY non-MVP list of dates extracted from a document. Returns dates "
            "with context (what the date refers to) and confidence."
        ),
        inputs=("doc_id",),
        outputs=("dates",),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_get_amounts",
        title="Intake Document Amounts (legacy non-MVP)",
        description=(
            "LEGACY non-MVP list of monetary amounts extracted from a document. "
            "Returns amounts with context (fees, rent, deposits, charges)."
        ),
        inputs=("doc_id",),
        outputs=("amounts",),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_get_parties",
        title="Intake Document Parties (legacy non-MVP)",
        description=(
            "LEGACY non-MVP list of parties extracted from a document. Returns parties "
            "with role (landlord, tenant, witness, agency) and contact info."
        ),
        inputs=("doc_id",),
        outputs=("parties",),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_get_text",
        title="Intake Document Text (legacy non-MVP)",
        description=(
            "LEGACY non-MVP full extracted text for a document. Returns the text content extracted during processing."
        ),
        inputs=("doc_id",),
        outputs=("text",),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

# --- Analysis ---

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_critical_issues",
        title="Intake Critical Issues (legacy non-MVP)",
        description=(
            "LEGACY non-MVP list of all CRITICAL issues across all of a user's documents. "
            "Used by the tenant dashboard's critical alerts section."
        ),
        inputs=("user_id",),
        outputs=("issues", "total"),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_upcoming_deadlines",
        title="Intake Upcoming Deadlines (legacy non-MVP)",
        description=(
            "LEGACY non-MVP list of upcoming deadlines extracted from documents. "
            "Returns deadlines within the next N days (default 14). "
            "Used by the tenant dashboard's deadlines section."
        ),
        inputs=("user_id", "days?"),
        outputs=("deadlines", "total"),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_summary",
        title="Intake User Summary (legacy non-MVP)",
        description=(
            "LEGACY non-MVP summary of all intake documents for a user. Returns counts "
            "by status, total issues, critical issues, and upcoming deadlines. "
            "Used by the tenant dashboard."
        ),
        inputs=("user_id",),
        outputs=("total_documents", "by_status", "total_issues", "critical_issues", "upcoming_deadlines"),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

# --- Notarization & Verification ---

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_verify_notarization",
        title="Intake Verify Notarization (legacy non-MVP)",
        description=(
            "LEGACY non-MVP verification of a notarization ID. Returns whether the "
            "privacy-minimized notarization is valid, its content hash and size, "
            "and the storage provider category. Original filenames, usernames, "
            "storage paths, IP addresses, and free-text upload metadata are not "
            "retained or returned."
        ),
        inputs=("notarization_id",),
        outputs=("status", "verified", "document_id", "file_hash", "file_size", "notarized_at", "storage_location"),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_chain_of_custody",
        title="Intake Chain of Custody (legacy non-MVP)",
        description=(
            "LEGACY non-MVP chain of custody retrieval for a notarized document. "
            "Returns privacy-minimized custody events from upload to notarization, "
            "identifying only the pseudonymous uploader and storage provider "
            "category. Original filenames, usernames, storage paths, IP addresses, "
            "device information, and free-text tenant metadata are not retained "
            "or returned."
        ),
        inputs=("notarization_id",),
        outputs=("events", "notarization_id"),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)

# --- Enums (for frontend) ---

register_function_group(
    FunctionGroupContract(
        module="intake",
        group_name="intake_enums",
        title="Intake Enums (legacy non-MVP)",
        description=(
            "LEGACY non-MVP enumeration values for document types, intake statuses, "
            "issue severities, and supported languages. Used by the frontend to "
            "populate dropdowns and filters."
        ),
        inputs=(),
        outputs=("document_types", "intake_statuses", "issue_severities", "languages"),
        dependencies=("app.modules.intake.router",),
        deterministic=True,
    )
)
