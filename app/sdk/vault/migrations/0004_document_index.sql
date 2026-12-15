-- @fk_off
-- ============================================================================
-- Vault DB migration 0004 — documents table becomes the tenant-owned manifest
--
-- Zero-possession teardown: the server-side vault_index family is replaced by
-- this per-tenant index. The rebuild makes doc_type nullable (unclassified is
-- a real state distinct from tenant-confirmed 'other') and adds the manifest
-- columns the server index used to hold. No user_id column exists here: this
-- file already lives inside the tenant's own vault. The CHECK list below must
-- exactly match the canonical vocabulary owned by app/core/document_types.py;
-- tests/test_document_type_taxonomy.py enforces exact parity.
--
-- Requires @fk_off: document_fields/overlays/share_tokens/etc. reference
-- documents(id); with FK enforcement ON the DROP below would cascade-delete
-- child rows. The runner toggles the pragma outside the transaction.
-- ============================================================================

CREATE TABLE documents_v3 (
  id                  TEXT PRIMARY KEY,
  name                TEXT NOT NULL,
  doc_type            TEXT CHECK (doc_type IS NULL OR doc_type IN (
                         'lease','eviction_notice','notice_to_vacate',
                         'repair_request','payment_record',
                         'inspection_report','correspondence','house_rules',
                         'rent_receipt','move_in_inspection',
                         'court_summons','other'
                       )),
  verification_state  TEXT NOT NULL DEFAULT 'unverified' CHECK (verification_state IN (
                         'unverified','in_review','verified','mismatched'
                       )),
  event_date          TEXT,
  received_date       TEXT,
  uploaded_at         TEXT NOT NULL,
  storage_ref         TEXT NOT NULL,
  has_text_layer      INTEGER,
  -- manifest columns absorbed from the retired server-side vault_index --
  safe_filename       TEXT,
  file_size           INTEGER,
  mime_type           TEXT,
  sha256_hash         TEXT,
  provider_file_id    TEXT,
  storage_provider    TEXT,
  certificate_id      TEXT,
  registry_id         TEXT,
  integrity_status    TEXT NOT NULL DEFAULT 'unverified',
  processed           INTEGER NOT NULL DEFAULT 0,
  source_module       TEXT NOT NULL DEFAULT 'direct',
  description         TEXT,
  tags_json           TEXT,
  review_state_json   TEXT,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL
);

INSERT INTO documents_v3 (
  id, name, doc_type, verification_state, event_date, received_date,
  uploaded_at, storage_ref, has_text_layer, created_at, updated_at
)
  SELECT id, name, doc_type, verification_state, event_date, received_date,
         uploaded_at, storage_ref, has_text_layer, created_at, updated_at
    FROM documents;

DROP TABLE documents;
ALTER TABLE documents_v3 RENAME TO documents;

CREATE INDEX idx_documents_type     ON documents(doc_type);
CREATE INDEX idx_documents_state    ON documents(verification_state);
CREATE INDEX idx_documents_sha256   ON documents(sha256_hash);
CREATE INDEX idx_documents_uploaded ON documents(uploaded_at);
