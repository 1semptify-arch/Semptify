"""Initial migration - baseline schema

Revision ID: 4662caf39763
Revises:
Create Date: 2025-12-13 19:35:49.509575

This revision was originally shipped as an empty baseline because the production
database already contained the pre-Alembic schema. That made every fresh database
unreproducible: later revisions alter tables which nothing had created.

The table definitions below are the pre-Alembic schema snapshot reconstructed
from the ORM immediately before the first operational revision (ecfa5dc1^),
minus document_annotations because a later shipped migration explicitly owns
creating that table. They are intentionally frozen in time. Do not update them
to match current models; later migrations carry the schema forward. Existing
databases are already downstream of this revision and never execute it again.
An existing unstamped database must be stamped at the appropriate revision
instead of replaying this snapshot over live tables.

The PostgreSQL alembic_version table is widened here because several shipped
revision ids exceed Alembic's default VARCHAR(32). Alembic creates that table
immediately before executing this first revision, so this is the earliest safe
point at which a migration can correct its width.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '4662caf39763'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_BASELINE_DDL = (
    """
    CREATE TABLE users (
        id VARCHAR(24) NOT NULL,
        primary_provider VARCHAR(20) NOT NULL,
        storage_user_id VARCHAR(100) NOT NULL,
        default_role VARCHAR(20) NOT NULL,
        email VARCHAR(255),
        display_name VARCHAR(100),
        avatar_url VARCHAR(500),
        intensity_level VARCHAR(10) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        last_login TIMESTAMP WITH TIME ZONE,
        PRIMARY KEY (id),
        UNIQUE (email)
    )
    """,
    "CREATE INDEX ix_users_primary_provider ON users (primary_provider)",
    """
    CREATE TABLE sessions (
        user_id VARCHAR(24) NOT NULL,
        provider VARCHAR(20) NOT NULL,
        access_token_encrypted TEXT NOT NULL,
        refresh_token_encrypted TEXT,
        authenticated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE,
        last_activity TIMESTAMP WITH TIME ZONE NOT NULL,
        role_authorized_at TIMESTAMP WITH TIME ZONE,
        PRIMARY KEY (user_id)
    )
    """,
    """
    CREATE TABLE storage_configs (
        user_id VARCHAR(24) NOT NULL,
        primary_provider VARCHAR(20) NOT NULL,
        r2_bucket_name VARCHAR(100),
        r2_account_id VARCHAR(100),
        r2_access_key_encrypted TEXT,
        r2_secret_key_encrypted TEXT,
        vault_folder_path VARCHAR(500) NOT NULL,
        auto_organize BOOLEAN NOT NULL,
        sync_enabled BOOLEAN NOT NULL,
        sync_interval_minutes INTEGER NOT NULL,
        last_sync TIMESTAMP WITH TIME ZONE,
        connected_providers VARCHAR(200),
        backup_enabled BOOLEAN NOT NULL,
        backup_provider VARCHAR(20),
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (user_id)
    )
    """,
    """
    CREATE TABLE calendar_events (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        title VARCHAR(255) NOT NULL,
        description TEXT,
        start_datetime TIMESTAMP WITH TIME ZONE NOT NULL,
        end_datetime TIMESTAMP WITH TIME ZONE,
        all_day BOOLEAN NOT NULL,
        event_type VARCHAR(50) NOT NULL,
        is_critical BOOLEAN NOT NULL,
        reminder_days INTEGER,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_calendar_events_user_id ON calendar_events (user_id)",
    """
    CREATE TABLE certified_mail (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        tracking_number VARCHAR(50) NOT NULL,
        recipient_name VARCHAR(255) NOT NULL,
        recipient_address TEXT NOT NULL,
        mail_type VARCHAR(50) NOT NULL,
        subject VARCHAR(255) NOT NULL,
        status VARCHAR(50) NOT NULL,
        sent_date TIMESTAMP WITH TIME ZONE NOT NULL,
        delivered_date TIMESTAMP WITH TIME ZONE,
        document_id VARCHAR(36),
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_certified_mail_user_id ON certified_mail (user_id)",
    """
    CREATE TABLE complaints (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        agency_id VARCHAR(50) NOT NULL,
        complaint_type VARCHAR(50) NOT NULL,
        status VARCHAR(20) NOT NULL,
        subject VARCHAR(500) NOT NULL,
        summary VARCHAR(500) NOT NULL,
        detailed_description TEXT NOT NULL,
        incident_dates TEXT,
        damages_claimed FLOAT,
        relief_sought TEXT,
        target_type VARCHAR(50) NOT NULL,
        target_name VARCHAR(255),
        target_company VARCHAR(255),
        target_address TEXT,
        target_phone VARCHAR(50),
        attached_document_ids TEXT,
        timeline_included BOOLEAN NOT NULL,
        filed_with VARCHAR(255),
        filing_date TIMESTAMP WITH TIME ZONE,
        case_number VARCHAR(100),
        confirmation_number VARCHAR(100),
        notes TEXT,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_complaints_agency_id ON complaints (agency_id)",
    "CREATE INDEX ix_complaints_user_id ON complaints (user_id)",
    """
    CREATE TABLE contacts (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        contact_type VARCHAR(50) NOT NULL,
        role VARCHAR(100),
        name VARCHAR(255) NOT NULL,
        organization VARCHAR(255),
        title VARCHAR(100),
        phone VARCHAR(50),
        phone_alt VARCHAR(50),
        email VARCHAR(255),
        fax VARCHAR(50),
        address_line1 VARCHAR(255),
        address_line2 VARCHAR(255),
        city VARCHAR(100),
        state VARCHAR(50),
        zip_code VARCHAR(20),
        website VARCHAR(500),
        notes TEXT,
        tags VARCHAR(500),
        source VARCHAR(100),
        source_document_id VARCHAR(36),
        last_contact_date TIMESTAMP WITH TIME ZONE,
        interaction_count INTEGER NOT NULL,
        is_active BOOLEAN NOT NULL,
        is_starred BOOLEAN NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_contacts_contact_type ON contacts (contact_type)",
    "CREATE INDEX ix_contacts_name ON contacts (name)",
    "CREATE INDEX ix_contacts_user_id ON contacts (user_id)",
    """
    CREATE TABLE documents (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        filename VARCHAR(255) NOT NULL,
        original_filename VARCHAR(255) NOT NULL,
        file_path VARCHAR(500) NOT NULL,
        file_size INTEGER NOT NULL,
        mime_type VARCHAR(100) NOT NULL,
        sha256_hash VARCHAR(64) NOT NULL,
        certificate_path VARCHAR(500),
        document_type VARCHAR(50),
        description TEXT,
        tags VARCHAR(500),
        is_privileged BOOLEAN NOT NULL,
        is_work_product BOOLEAN NOT NULL,
        created_by_role VARCHAR(20),
        attorney_id VARCHAR(36),
        privilege_waived BOOLEAN NOT NULL,
        uploaded_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_documents_user_id ON documents (user_id)",
    "CREATE INDEX ix_documents_is_privileged ON documents (is_privileged)",
    """
    CREATE TABLE document_pipeline_index (
        id SERIAL NOT NULL,
        doc_id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id)
    )
    """,
    "CREATE UNIQUE INDEX ix_document_pipeline_index_doc_id ON document_pipeline_index (doc_id)",
    "CREATE INDEX ix_document_pipeline_index_user_id ON document_pipeline_index (user_id)",
    """
    CREATE TABLE fraud_analysis_results (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        analysis_type VARCHAR(50) NOT NULL,
        target_entity VARCHAR(255) NOT NULL,
        property_address VARCHAR(500),
        risk_score INTEGER NOT NULL,
        risk_level VARCHAR(20) NOT NULL,
        findings TEXT NOT NULL,
        indicators TEXT,
        recommendations TEXT,
        evidence_doc_ids TEXT,
        related_complaints TEXT,
        status VARCHAR(20) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_fraud_analysis_results_target_entity ON fraud_analysis_results (target_entity)",
    "CREATE INDEX ix_fraud_analysis_results_user_id ON fraud_analysis_results (user_id)",
    """
    CREATE TABLE linked_providers (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(24) NOT NULL,
        provider VARCHAR(20) NOT NULL,
        storage_user_id VARCHAR(100) NOT NULL,
        email VARCHAR(255),
        display_name VARCHAR(100),
        is_active BOOLEAN NOT NULL,
        linked_at TIMESTAMP WITH TIME ZONE NOT NULL,
        last_used TIMESTAMP WITH TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_linked_providers_user_id ON linked_providers (user_id)",
    """
    CREATE TABLE press_release_records (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        release_type VARCHAR(50) NOT NULL,
        title VARCHAR(500) NOT NULL,
        headline VARCHAR(500) NOT NULL,
        language VARCHAR(10) NOT NULL,
        content TEXT NOT NULL,
        target_outlets TEXT,
        target_region VARCHAR(100) NOT NULL,
        media_kit_id VARCHAR(36),
        status VARCHAR(20) NOT NULL,
        sent_count INTEGER NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        published_at TIMESTAMP WITH TIME ZONE,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_press_release_records_user_id ON press_release_records (user_id)",
    """
    CREATE TABLE rent_payments (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        amount INTEGER NOT NULL,
        payment_date TIMESTAMP WITH TIME ZONE NOT NULL,
        due_date TIMESTAMP WITH TIME ZONE NOT NULL,
        status VARCHAR(20) NOT NULL,
        payment_method VARCHAR(50),
        confirmation_number VARCHAR(100),
        receipt_document_id VARCHAR(36),
        notes TEXT,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_rent_payments_user_id ON rent_payments (user_id)",
    """
    CREATE TABLE research_profiles (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        entity_type VARCHAR(50) NOT NULL,
        entity_name VARCHAR(255) NOT NULL,
        property_id VARCHAR(100),
        assessor_data TEXT,
        recorder_data TEXT,
        ucc_data TEXT,
        dispatch_data TEXT,
        news_data TEXT,
        sos_data TEXT,
        bankruptcy_data TEXT,
        insurance_data TEXT,
        normalized_profile TEXT,
        fraud_flags TEXT,
        risk_score INTEGER NOT NULL,
        sources_checked TEXT,
        last_fetched_at TIMESTAMP WITH TIME ZONE,
        status VARCHAR(20) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_research_profiles_entity_name ON research_profiles (entity_name)",
    "CREATE INDEX ix_research_profiles_property_id ON research_profiles (property_id)",
    "CREATE INDEX ix_research_profiles_user_id ON research_profiles (user_id)",
    """
    CREATE TABLE timeline_events (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        event_type VARCHAR(50) NOT NULL,
        title VARCHAR(255) NOT NULL,
        description TEXT,
        event_date TIMESTAMP WITH TIME ZONE NOT NULL,
        event_date_end TIMESTAMP WITH TIME ZONE,
        event_status VARCHAR(20),
        parent_event_id VARCHAR(36),
        sequence_number INTEGER NOT NULL,
        source_extraction_id VARCHAR(20),
        footnote_number INTEGER,
        highlight_color VARCHAR(20),
        urgency VARCHAR(20) NOT NULL,
        is_deadline BOOLEAN NOT NULL,
        document_id VARCHAR(36),
        is_evidence BOOLEAN NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_timeline_events_event_date ON timeline_events (event_date)",
    "CREATE INDEX ix_timeline_events_user_id ON timeline_events (user_id)",
    """
    CREATE TABLE witness_statements (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        witness_name VARCHAR(255) NOT NULL,
        witness_relationship VARCHAR(100) NOT NULL,
        witness_contact VARCHAR(255),
        statement_text TEXT NOT NULL,
        statement_date TIMESTAMP WITH TIME ZONE NOT NULL,
        is_notarized BOOLEAN NOT NULL,
        document_id VARCHAR(36),
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    "CREATE INDEX ix_witness_statements_user_id ON witness_statements (user_id)",
    """
    CREATE TABLE contact_interactions (
        id VARCHAR(36) NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        contact_id VARCHAR(36) NOT NULL,
        interaction_type VARCHAR(50) NOT NULL,
        direction VARCHAR(20) NOT NULL,
        subject VARCHAR(255),
        summary TEXT,
        interaction_date TIMESTAMP WITH TIME ZONE NOT NULL,
        duration_minutes INTEGER,
        related_document_ids TEXT,
        follow_up_needed BOOLEAN NOT NULL,
        follow_up_date TIMESTAMP WITH TIME ZONE,
        follow_up_notes TEXT,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id),
        FOREIGN KEY(contact_id) REFERENCES contacts (id)
    )
    """,
    "CREATE INDEX ix_contact_interactions_contact_id ON contact_interactions (contact_id)",
    "CREATE INDEX ix_contact_interactions_user_id ON contact_interactions (user_id)",
)

_DROP_ORDER = (
    "contact_interactions",
    "witness_statements",
    "timeline_events",
    "research_profiles",
    "rent_payments",
    "press_release_records",
    "linked_providers",
    "fraud_analysis_results",
    "document_pipeline_index",
    "documents",
    "contacts",
    "complaints",
    "certified_mail",
    "calendar_events",
    "storage_configs",
    "sessions",
    "users",
)


def upgrade() -> None:
    """Create the frozen pre-Alembic schema snapshot."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(255)")

    for statement in _BASELINE_DDL:
        op.execute(statement)


def downgrade() -> None:
    """Drop the frozen baseline snapshot."""
    for table in _DROP_ORDER:
        op.execute(f"DROP TABLE IF EXISTS {table}")
