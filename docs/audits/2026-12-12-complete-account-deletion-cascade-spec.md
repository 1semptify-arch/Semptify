# Complete-Account Deletion — Data Model Audit and Exact Cascade Repair Spec

**Task:** task-8be1e3eb (promoted from intake-6fccc69c, spun out of task-a718aa3d)
**Date:** 2026-12-12 — crew-backend, headless
**Status:** REPAIR SPECIFICATION — written for implementation after Brad's privacy sign-off.
No production writes were made. Production schema facts below were verified by read-only
`information_schema` queries against Neon project `flat-block-24520481` (alembic head
`20261110_voice_post_flags`). No tenant rows were read.

---

## 0. Verdict

The intake report is confirmed and is worse than stated:

1. `_delete_user_data` does not delete any server-side row. It appends the string
   `"user_database_record"` to an in-memory list and logs `"Deleted user database record"`
   to an in-memory audit log (`app/core/data_deletion.py:229-270`). `User`, `Session`,
   `StorageConfig`, `OAuthState`, and all 33 FK-dependent tables are untouched.
2. Even the audit trail is fictitious: `DataDeletionManager.requests` is a plain in-memory
   dict. Restarting the process erases every deletion request, its status, and its audit
   log. There is no durable proof-of-erasure at all.
3. There is no live entry point. `request_account_deletion`/`execute_deletion_request` are
   called from exactly one place — `GDPRComplianceManager._process_deletion_request`
   (`app/core/gdpr_compliance.py:292-298`) — and **nothing in the app imports or routes to
   the GDPR manager**. Complete-account deletion is unreachable dead code that, if ever
   reached, would report success while deleting nothing.
4. In production, deleting a `users` row is physically impossible today: **33 foreign keys
   reference `users.id`, every one of them `NO ACTION`** (verified in prod — see §2). Any
   `DELETE FROM users` with even one dependent row raises `ForeignKeyViolation`.
5. The one-line fix tempting every implementer — rely on ORM cascades — cannot work: only
   7 of the 33 FK tables have ORM `cascade="all, delete-orphan"` relationships, and the
   remaining 26 prod FKs still block the delete. Meanwhile SQLite test databases **never
   enforce foreign keys** (no `PRAGMA foreign_keys=ON` anywhere in `app/core/database.py`
   or `tests/conftest.py`), so a test suite can pass a cascade that production rejects.
   This is the central test-fidelity trap of the repair.

---

## 1. Current behavior, verified line by line

`app/core/data_deletion.py` (410 lines, canonical `f9844b48`):

| Scope | Method | What it actually does |
|---|---|---|
| `SINGLE_DOCUMENT` | `_delete_single_document` (L143-179) | Calls `vault_service.delete_document(...)` — **a method that does not exist** on `VaultUploadService` at this commit. Every call raises `AttributeError`, caught by `execute_deletion`'s broad `except`, marked FAILED — unless the exception path itself is swallowed by callers. (Repaired on in-flight branch `crew-backend/task-a718aa3d-data-deletion` commit `5b7e6b52`, not yet merged.) |
| `ALL_DOCUMENTS` | `_delete_all_documents` (L181-227) | Calls async `vault_service.get_user_documents(...)` **synchronously** — receives a coroutine, iterates it, raises `TypeError`. Same dead-broken state at base; repaired on the same in-flight branch. |
| `USER_DATA` | `_delete_user_data` (L229-270) | **The pretense at the heart of this task.** Appends `"user_database_record"` to `deleted_items` and logs `"Deleted user database record"` *inside a `try` with no database interaction at all* — the comment literally says "For now, just log the action". Deletes `cache/user_{uid}` and `temp/user_{uid}` directories if they happen to exist. Returns `True` unconditionally. |
| `COMPLETE_ACCOUNT` | `_delete_complete_account` (L272-307) | Calls the broken `_delete_all_documents`, then the pretend `_delete_user_data`, then `shutil.rmtree` on three more guessed directories (`uploads/`, `processing/`, `backups/`). Returns `docs_success and data_success` — where `data_success` is always `True` because nothing is attempted. |

In-memory stores that evaporate on restart and must be swept in-process at deletion time:

- `deletion_manager.requests` (`data_deletion.py:65`)
- `token_manager.tokens` — **live access+refresh tokens in RAM** (`oauth_token_manager.py:68`)
- `gdpr_compliance` `user_consents` / `data_requests` dicts

Retention-policy conflict to resolve at sign-off: `gdpr_compliance.py` declares retention
of `user_data` 7 years, `audit_logs` 3 years, `consent_records` 10 years. GDPR erasure
requests and these retention windows are in tension; the spec adopts erasure-with-proof
(tombstone, not retention) and Brad must confirm or amend (decision D7).

### In-flight sibling work this spec composes with

Branch `crew-backend/task-a718aa3d-data-deletion` (commit `5b7e6b52`, resolved, unmerged)
repairs the document-erasure half: adds real `VaultUploadService.delete_document` with
ownership check, storage-confirmed deletion, index/share/hash row cleanup, and converts
`execute_deletion` to **async**. Branch `crew-backend/task-65e4c25a-vault-delete-endpoint`
(commit `56d42c7f`) layers red-access gating on top. This spec assumes those land first —
the account cascade **must reuse** `_delete_all_documents` rather than re-implement cloud
erasure, and must adopt the async signature (note: `gdpr_compliance._process_deletion_request`
currently calls `execute_deletion_request` synchronously; whoever merges a718aa3d must
convert that call site or the GDPR path breaks — call out in implementation).

---

## 2. The production data model (verified read-only against Neon prod, 2026-12-12)

Prod has 80 tables. Alembic head `20261110_voice_post_flags` is applied, but the schema is
a **hybrid**: `users`, `sessions`, `storage_configs`, `oauth_states` and most core tables
are created by `create_all` from SQLAlchemy metadata (the alembic baseline migration is an
empty `pass`); alembic owns the later feature tables. Do not assume alembic text == prod
reality — prod was queried directly for everything below.

### 2.1 The 33 FK references to `users.id` — ALL `NO ACTION` in prod

Verified constraint list (child_table.child_column), grouped by verdict-relevant cluster:

**Vault/documents cluster (10):**
`vault_index.user_id`, `vault_user_index.user_id`, `vault_hash_index.user_id`,
`vault_items.user_id`, `documents.user_id`, `document_annotations.user_id`,
`document_shares.owner_user_id` (+ `document_shares.vault_id → vault_index` NO ACTION),
`mndes_exhibit_packages.user_id`, `mndes_exhibit_items.user_id` (+ `items.package_id →
packages` NO ACTION), `document_registry.user_id` (prod-only table, no ORM model).

**Case/timeline cluster (11):**
`timeline_events.user_id`, `eviction_timeline_events.user_id`, `incidents.user_id`,
`calendar_events.user_id`, `journal_entries.user_id`, `rent_payments.user_id`,
`witness_statements.user_id`, `certified_mail.user_id`, `complaints.user_id`,
`contacts.user_id`, `contact_interactions.user_id` (+ `contact_interactions.contact_id
→ contacts` NO ACTION, shaping delete order).

**Dispute/research cluster (6):**
`dispute_records.user_id`, `comparison_entries.user_id` (+ `comparison_entries.
dispute_record_id → dispute_records` NO ACTION), `fraud_analysis_results.user_id`,
`research_profiles.user_id`, `press_release_records.user_id`, `third_party_contacts.user_id`.

**Identity/governance cluster (6):**
`linked_providers.user_id`, `user_capabilities.user_id`,
`user_relationships.from_user_id` **and** `.to_user_id` (dual FK — cross-user rows),
`invite_codes.created_by`, `admin_audit_logs.admin_user_id`.

(Cluster totals 10 + 11 + 6 + 6 = 33 — the complete set, matching the prod
`string_agg` verification query exactly.)

Non-user FKs that shape deletion ordering (all NO ACTION in prod):
`vault_audit_logs.item_id → vault_items` — **this one forces a decision**: audit rows
reference items being deleted and `item_id` is NOT NULL, so item deletion is blocked
unless audit rows are deleted or re-pointed first.
`vault_items.related_incident_id → incidents` — incidents must outlive items or delete
ordering must handle it (model makes it nullable; alembic originally declared SET NULL
but prod is NO ACTION — verified divergence).

### 2.2 Shadow tables — user-keyed rows with NO foreign key (invisible to any cascade)

These do not block deletion but silently retain exactly the data erasure exists to destroy:

| Table | Key/col | Contents | Severity |
|---|---|---|---|
| `sessions` | `user_id` PK (varchar 256 in prod; model says 100) | **encrypted access + refresh OAuth tokens**, key_version | highest-value secret store (ADR-0010) |
| `storage_configs` | `user_id` PK | **encrypted R2 access/secret keys**, provider config, vault folder path | high |
| `oauth_states` | `existing_uid` nullable | in-flight OAuth link state | low but trivially sweepable |
| `certification_events` | `user_id` varchar 256 NOT NULL | chain-of-custody certification audit. **FK deliberately dropped by migration `20260615_drop_cert_events_user_fk`** — binding precedent: "audit logs must be unconditionally writable… never fail due to missing user" | audit-retention tension |
| `document_access_logs` | `actor_user_id`, `tenant_user_id` varchar 128 | cross-party document access audit (actor may be a *different* user than the tenant) | cross-user audit tension |
| `vault_audit_logs` | `user_id` varchar 256 nullable (+ item_id FK) | per-item operational audit | audit tension |
| `admin_audit_logs` | `target_user` plain varchar 256 (no FK) | admin actions *against* this user | audit tension |
| `external_mappings`, `agency_mappings`, `court_case_mappings`, `property_mappings` | `user_id` no FK | external system ID mappings — complaint numbers, court cases, parcel IDs, portal URLs | high — these re-link the pseudonymous id to real-world cases |
| `pattern_records` | `user_id` no FK | housing-pattern analysis history | medium |
| `info_donation_items` / `info_donation_profiles` | `user_id` no FK (profile is PK) | donation consent state + donated answers | medium |
| `document_pipeline_index` | `user_id` varchar 24 (!) | OCR pipeline metadata cache | low (and already broken for modern 66-char ids) |
| `vault_checks` | `user_id` no FK | vault test-before-active verification attempts | low |
| `call_logs` | `user_id` no FK | call manager outreach history — **table not yet in prod** (no migration; module models not imported at boot) but in metadata and will appear | medium when it lands |
| `tenant_stories` | `submitted_by` plain string | moderated anonymized stories | low — already anonymized by design |

### 2.3 Cross-user entanglements — rows owned by others that reference the deleting user

These are why "delete my rows" cannot be the whole design:

1. **`user_relationships`** — dual FK, NO ACTION both directions. An advocate↔tenant or
   legal↔tenant row created by *another* user still references the deleting user's id and
   **hard-blocks** `DELETE FROM users`. The relationship is meaningless with one end gone:
   verdict delete (both directions), but this deletes rows in another user's graph —
   a privacy-design call (D3).
2. **`document_access_logs`** — an advocate who opened the tenant's document is the
   `actor_user_id`; the tenant is `tenant_user_id`. Deleting these rows destroys the
   *other party's* audit protection (proof they accessed properly). Verdict: anonymize
   the deleting user's id to a fixed tombstone; never delete (D4).
3. **`admin_audit_logs`** — `.admin_user_id` is a NOT NULL FK (NO ACTION): if the deleting
   user ever performed an admin action, those rows block deletion. `.target_user` is a
   plain string naming this user in other admins' rows. Verdict: re-point/anonymize both
   (D5) — precedent `certification_events` says audit must survive user deletion.
4. **`invite_codes.created_by`** — NOT NULL FK, NO ACTION. If the deleting user (advocate/
   legal/admin) created invite codes, those rows block deletion. `used_by` is a JSON array
   that can contain the deleting user's id in *other people's* invite rows. Verdict:
   delete rows they created (an unconsumed invite has no compliance value), scrub their
   id from every `used_by` array (D6).
5. **`document_shares.recipient_identifier`** — may be another Semptify user id or an
   email. Rows are owned by the deleting user (`owner_user_id` FK) and must die with the
   vault rows they reference (vault_id FK NO ACTION). No cross-user retention issue.
6. **FEMS tables** (`fems_*`) — no user columns at all, but their content (landlord phone
   numbers, document chunks) may *derive* from the deleting user's uploaded documents.
   They are cross-tenant pattern data by design and carry no user linkage. Flag for
   awareness only; no action (note in D7).

### 2.4 Width/model drift (matters for implementation, not verdicts)

- `users.id`: prod varchar(256); model `String(128)`.
- `sessions.user_id`: prod varchar(256); model `String(100)`.
- `document_pipeline_index.user_id`: prod varchar(24) — predates the 66-char id format;
  writes already fail or truncate. Not a cascade blocker (no FK) but evidence the table is
  half-legacy.
- Prod-only tables with no ORM model in app imports: `document_registry`,
  `certification_events`, `feature_flags`, `module_overrides`, `playing_with_neon`
  (a Neon tutorial table that should not exist in prod — separate hygiene note).
- Metadata-only, not in prod yet: `call_logs` (see 2.2).

### 2.5 File-backed and in-memory user data outside the DB

Complete-account deletion is incomplete without these:

1. **`data/document_registry/registry.json`** — `DocumentRegistry` service is JSON-file
   backed (despite the prod DB table existing): `_user_index` maps `user_id → document_ids`
   and every `RegisteredDocument` carries `user_id`, custody records with `actor=user_id`.
   Server-side user data violating the SSOT boundary rule, but it exists and must be swept:
   remove the user's document entries + user-index key, rewrite custody actors to tombstone.
2. **`data/vault_index/vault_index.json`** — legacy backup index; entries keyed per-user
   (known footgun: merge-on-save only, never wholesale rewrite — crew memory 2026-12-11).
3. **`exports/data_portability_*.zip`** — GDPR portability exports written server-side by
   `gdpr_compliance`; these are concentrated PII bundles. Sweep any for the user.
4. Guessed directories already in the existing code: `cache/user_{uid}`, `temp/user_{uid}`,
   `uploads/{uid}`, `processing/{uid}`, `backups/{uid}` — keep the sweep but exact-path
   existence checks (current code already does this part acceptably).
5. **`token_manager.tokens[user_id]`** — live tokens in process RAM; must be purged or the
   account retains working storage access until restart. Also
   `invalidate_function_access_tokens(user_id)` (the function-token cache used by storage
   router logout — reuse that exact call).
6. Structured startup/runtime logs may contain the user id prefix. Out of scope for this
   repair (log retention is platform-level), but noted for the privacy review.

---

## 3. The repair — exact cascade specification

### 3.1 Design principles (binding on the implementation)

P1. **Application-ordered deletion, never DB-level cascade.** Do not add `ON DELETE
    CASCADE` and do not rely on ORM `cascade=`. Prod constraints are all NO ACTION, the
    schema is a create_all/alembic hybrid, and SQLite dev databases don't enforce FKs at
    all. An explicit ordered delete list is the only approach that behaves identically in
    SQLite tests, Postgres dev, and Neon prod — and it produces exact per-table counts for
    the erasure report.
P2. **One transaction for all DB work.** Any failure rolls back every row deletion — the
    account is either fully erased or fully intact. Idempotent by construction (every
    statement is `WHERE user_id = :uid`; re-running after a rollback is a no-op).
P3. **Cloud erasure strictly before DB erasure**, because cloud deletion requires the
    access token stored in the rows being deleted. If cloud erasure reports failures,
    the DB cascade must not run (a partially erased account whose tokens are gone can
    never finish the job). Overall request FAILED with the precise per-document failure
    list the a718aa3d repair already produces.
P4. **Tombstone, never null-or-delete, for shared audit surfaces.** Fixed literal
    `__deleted_user__` — not a per-user random token (per-user tokens re-identify).
    Where the referencing column has an FK to `users` (`admin_audit_logs.admin_user_id`),
    insert one permanent sentinel row in `users` with id `__deleted_user__`
    (`primary_provider='none'`, `storage_user_id='deleted'`, `default_role='deleted'`)
    and re-point. The sentinel is not personal data; it exists so audit integrity
    constraints hold. Where the column is a plain string (`target_user`,
    `certification_events.user_id`, `document_access_logs.*`, `vault_audit_logs.user_id`),
    overwrite in place — no schema change needed anywhere.
P5. **Proof-of-erasure record.** Persist exactly one row per completed erasure — new small
    table `deletion_records` (or reuse audit log per Brad's call, D7) containing: request
    id, tombstoned user marker (NOT the original user id — see D7), scope, per-table
    deletion counts, cloud-deletion counts/failures, started/completed timestamps. This is
    the GDPR accountability artifact; it must not itself become a shadow user table.
P6. **Kill the session you are deleting.** Purge `token_manager.tokens`,
    `invalidate_function_access_tokens`, delete the `sessions` row early enough that the
    cascade window is unauthenticated — but inside the same transaction family so a rollback
    restores it. (In-memory caches can't roll back; accept that a rollback after cache purge
    forces re-login — harmless, the user is being deleted anyway. Document it.)

### 3.2 Execution phases, exact order

```
PHASE 0 — preflight (no writes)
  0.1  SELECT user row; 404-equivalent failure if absent.
  0.2  Count rows per cascade table for the erasure report (optional but cheap).
  0.3  Refuse if another COMPLETE_ACCOUNT request for this user is IN_PROGRESS
       (per-process guard; document that multi-instance deployments need a DB lock —
       recommend `SELECT ... FOR UPDATE` on the users row as the cross-process mutex).

PHASE 1 — cloud document erasure (no DB writes)
  1.1  Resolve storage token via ensure_valid_token (a718aa3d pattern).
  1.2  await _delete_all_documents(request) — the REPAIRED version. It already
       handles per-document provider delete confirmation, vault_index/
       vault_user_index/vault_hash_index/document_shares row removal, shared-hash
       repointing, and legacy backup merge-delete.
  1.3  If it returns False or raises: mark request FAILED with its error_message,
       STOP. Nothing server-side has been touched; retry is safe.
       NOTE: because 1.2 removes the vault index rows per document, the DB cascade
       below treats remaining vault rows as residue cleanup (defense in depth),
       not as the primary mechanism.

PHASE 2 — DB cascade, single transaction, exact order
  (order is children-before-parents; within a tier order is irrelevant)

  Tier A — audit surfaces to anonymize BEFORE their parents die:
    A1. vault_audit_logs: DELETE rows whose item_id belongs to this user's vault_items
        (item_id is NOT NULL + NO ACTION — they cannot be anonymized in place without
        a schema change; see D2 for the keep-vs-delete decision; default = delete with
        counts recorded). Separately, overwrite user_id = '__deleted_user__' on any
        rows where this user acted on OTHER users' items.
    A2. document_access_logs: overwrite actor_user_id / tenant_user_id with
        '__deleted_user__' wherever either matches.
    A3. admin_audit_logs: re-point admin_user_id to sentinel where it matches;
        overwrite target_user string where it matches.
    A4. certification_events: overwrite user_id with '__deleted_user__'.

  Tier B — deepest children:
    B1. contact_interactions WHERE user_id = :uid
    B2. comparison_entries WHERE user_id = :uid
    B3. mndes_exhibit_items WHERE user_id = :uid
    B4. document_shares WHERE owner_user_id = :uid  (residue; phase 1 got most)
    B5. document_annotations WHERE user_id = :uid
    B6. vault_audit_logs residue sweep per A1 (already done — assertion only)

  Tier C — vault/incident family:
    C1. vault_items WHERE user_id = :uid          (before incidents: related_incident FK)
    C2. vault_hash_index WHERE user_id = :uid     (residue)
    C3. vault_user_index WHERE user_id = :uid     (residue)
    C4. vault_index WHERE user_id = :uid          (residue)
    C5. incidents WHERE user_id = :uid

  Tier D — case/dispute/record families (flat, user-keyed):
    contacts, dispute_records, timeline_events, eviction_timeline_events,
    calendar_events, journal_entries, rent_payments, witness_statements,
    certified_mail, complaints, fraud_analysis_results, research_profiles,
    press_release_records, third_party_contacts, documents,
    mndes_exhibit_packages
      — all WHERE user_id = :uid

  Tier E — external linkage + shadow tables:
    external_mappings, agency_mappings, court_case_mappings, property_mappings,
    pattern_records, info_donation_items, info_donation_profiles,
    document_pipeline_index, vault_checks, document_registry (raw SQL — no ORM model),
    call_logs (guard with table-exists check until its migration lands)
      — all WHERE user_id = :uid

  Tier F — identity/governance:
    F1. user_capabilities WHERE user_id = :uid
    F2. user_relationships WHERE from_user_id = :uid OR to_user_id = :uid   (D3)
    F3. invite_codes: DELETE WHERE created_by = :uid;
        scrub :uid out of used_by JSON arrays in all remaining rows          (D6)
    F4. linked_providers WHERE user_id = :uid
    F5. oauth_states WHERE existing_uid = :uid
    F6. sessions WHERE user_id = :uid        (token row dies here)
    F7. storage_configs WHERE user_id = :uid (R2 keys die here)
    F8. tenant_stories: overwrite submitted_by='__deleted_user__' where it matches
        (already anonymized content; keep the story, drop the linkage)

  Tier G — the user row:
    G1. INSERT sentinel users row '__deleted_user__' IF NOT EXISTS (D5)
    G2. DELETE FROM users WHERE id = :uid
    G3. INSERT deletion_records proof row (P5)

PHASE 3 — post-commit sweep (outside transaction; failures are warnings, not rollback)
  3.1  token_manager.remove_token(:uid); invalidate_function_access_tokens(:uid)
  3.2  document registry JSON: remove user entries + index key; rewrite custody actors
  3.3  legacy vault_index.json: merge-delete user's entries (never wholesale rewrite)
  3.4  delete exports/data_portability_* for user; the five guessed user directories
  3.5  delete in-memory deletion-request rows for the user EXCEPT the proof record;
       eviction of gdpr in-memory consent/dsr dicts (they hold user_id keys)

PHASE 4 — verification + report
  4.1  Re-count every cascade table for the user id; assert zero except the
       anonymized-tombstone rows (which no longer match the id by construction).
  4.2  Write per-table counts into the deletion_records row / response audit log.
  4.3  Mark request COMPLETED only if every count is zero.
```

### 3.3 Per-table verdict matrix (complete)

`D` = hard delete rows · `A` = anonymize/overwrite to `__deleted_user__` · `K` = keep
untouched (no user linkage) · `—` = no user data

| Table | Verdict | Why |
|---|---|---|
| users | D (+ sentinel G1) | the account itself |
| sessions | D | token store of record (ADR-0010) |
| storage_configs | D | encrypted R2 keys |
| oauth_states | D | in-flight link state |
| linked_providers | D | provider linkage |
| user_capabilities | D | capability grants |
| user_relationships | D both directions | meaningless with one end gone; blocks FK (D3) |
| invite_codes | D created / scrub used_by | unconsumed invites have no compliance value (D6) |
| documents, document_annotations, document_shares | D | user content |
| vault_index, vault_user_index, vault_hash_index, vault_items | D | user content/indexes (phase 1 primary, cascade residue) |
| vault_audit_logs | D own-items rows / A stray actor rows | item_id NOT NULL blocks anonymize-in-place (D2) |
| document_registry | D (+A custody actors in JSON) | chain-of-custody for documents that no longer exist |
| certification_events | A | compliance audit must survive user deletion — binding precedent migration 20260615 (D4) |
| document_access_logs | A | protects the *other* party (D4) |
| admin_audit_logs | A both columns | admin accountability survives (D5) |
| contacts, contact_interactions | D | user-entered PII about third parties — highest PII density in schema |
| timeline_events, eviction_timeline_events, calendar_events, journal_entries, rent_payments, witness_statements, certified_mail, complaints, incidents | D | case narrative |
| dispute_records, comparison_entries, fraud_analysis_results, research_profiles, press_release_records, third_party_contacts | D | case work product |
| mndes_exhibit_packages, mndes_exhibit_items | D | court filing work product (contains case numbers/captions) |
| external_mappings, agency_mappings, court_case_mappings, property_mappings | D | re-linkage keys to real-world systems |
| pattern_records, info_donation_items, info_donation_profiles, document_pipeline_index, vault_checks, call_logs | D | user-keyed shadow rows |
| tenant_stories | A submitted_by | content already anonymized by design |
| fems_*, context_facts, legal_intel_*, accountability_*, political_alignments, settlement_or_case_records, resources, voice_posts, tool_requests, funding_*, exec_*, module_registry, admin_error_queue, feature_flags, playing_with_neon | K | no user linkage (FEMS derivation noted, D7) |

### 3.4 Test fixtures (exact — implementation-ready)

Fixtures must run against SQLite **with foreign keys enforced**, or they prove nothing.
The global harness does not enable the pragma; the deletion test module must do it
itself (same-pattern local override as the existing no-op `setup_test_database`
conftest pattern):

```python
# tests/test_complete_account_deletion.py — fixture sketch (exact table list binding)

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

@pytest.fixture()
async def fk_enforced_db(tmp_path, monkeypatch):
    """SQLite with PRAGMA foreign_keys=ON — without this the cascade tests lie,
    because production Postgres enforces 33 NO ACTION FKs that SQLite ignores
    by default."""
    db_file = tmp_path / "cascade_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")

    @event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        yield s
    await engine.dispose()
```

User-graph fixture — one owner user with at least one row in **every Tier B-F table**,
plus a second "other" user entangled crosswise:

```python
OWNER = "GUowner0000000001"
OTHER = "GUother0000000002"

# minimum entanglement rows the fixture MUST build:
#  - owner: session, storage_config, oauth_state(existing_uid), linked_provider,
#    user_capability, contact + contact_interaction, dispute_record + comparison_entry,
#    incident + vault_item(+vault_audit_log), vault_index+vault_user_index+vault_hash_index,
#    document + document_annotation, document_share(owner), mndes package+item,
#    timeline/eviction/calendar/journal/rent/witness/certified/complaint rows,
#    fraud/research/press/third_party rows,
#    external/agency/court_case/property mapping, pattern_record, info_donation
#    item+profile, document_pipeline_index, vault_check, document_registry row,
#    certification_event, tenant_story(submitted_by)
#  - cross-user: user_relationship(from=OTHER,to=OWNER) AND (from=OWNER,to=OTHER);
#    document_access_log(actor=OTHER, tenant=OWNER) and inverse;
#    admin_audit_log(admin_user_id=OTHER, target_user=OWNER) and one with
#    admin_user_id=OWNER; invite_code(created_by=OWNER) and invite_code(
#    created_by=OTHER, used_by=[OWNER])
```

Assertions (the exact contract):

```python
async def test_complete_account_erases_every_user_row(fk_enforced_db):
    ...  # build fixture, run cascade
    for table, col in CASCADE_DELETE_MAP.items():   # the single source of truth
        rows = await fk_enforced_db.execute(
            select(table).where(col == OWNER))
        assert rows.first() is None, f"{table.__tablename__} still has owner rows"

async def test_other_user_rows_survive_byte_exact(fk_enforced_db):
    ...  # every OTHER-owned row count unchanged; document_access_log rows still
         # exist but with actor/tenant overwritten to '__deleted_user__' where they
         # pointed at OWNER, untouched where they did not

async def test_audit_surfaces_anonymized_not_deleted(fk_enforced_db):
    ...  # certification_events count unchanged, user_id == '__deleted_user__'
         # admin_audit_logs count unchanged, sentinel re-point verified
         # sentinel users row exists exactly once

async def test_cascade_is_atomic_on_injected_failure(fk_enforced_db, monkeypatch):
    ...  # monkeypatch one mid-tier delete to raise; assert EVERY table still has
         # its pre-run row counts including the rows the cloud phase "would" have
         # produced — transaction rollback leaves zero partial state

async def test_cascade_idempotent_rerun(fk_enforced_db):
    ...  # run cascade twice; second run deletes zero rows, reports success-as-noop

async def test_sessions_and_tokens_dead_after_deletion(fk_enforced_db):
    ...  # sessions row gone, storage_configs row gone, token_manager.get_token
         # returns None, function-access token invalidated

async def test_sqlite_fk_enforcement_actually_on(fk_enforced_db):
    ...  # meta-test: inserting a contact with a bogus user_id must raise
         # IntegrityError — if this passes silently the whole suite is vacuous
```

`CASCADE_DELETE_MAP` — the implementation must expose one ordered mapping of
`(table, user_column, verdict)` used by BOTH the cascade and these tests, so the test
cannot drift from the implementation (SSOT, Known Failure #16 pattern).

### 3.5 Rollback and failure risks (must ship in the implementation PR description)

1. **Irreversibility.** There is no rollback of a completed erasure — that is the point.
   The rollback story is *transactional atomicity before commit*, nothing after. If Brad
   wants a grace period (30-day pending window matching `deletion_retention_days`), that
   is decision D1 and changes the design to anonymize-now/delete-later.
2. **SQLite test fidelity.** FK enforcement is off by default; suite must enable it
   (fixture above) and the meta-test must prove it. Otherwise green tests mean nothing
   against prod's 33 NO ACTION constraints.
3. **Hybrid schema drift.** Alembic originally declared `ondelete='CASCADE'` for
   vault/mndes/incident tables but prod has NO ACTION (verified). Any implementation
   assuming migration text will mis-model prod. Future migrations must reconcile this,
   but the cascade does not depend on it.
4. **Prod-only tables.** `document_registry`/`certification_events` have no ORM models in
   the main import tree — cascade must use reflected Core tables or raw SQL for them, or
   the implementation must first add models (a schema-design decision, flag in PR).
5. **In-flight branch collision.** Must implement on top of
   `crew-backend/task-a718aa3d-data-deletion` (`execute_deletion` async) — merging the
   other direction reintroduces sync/async breakage at the `gdpr_compliance` call site.
6. **Token cache can't roll back.** If the DB transaction fails after `token_manager`
   purge, the user must re-login. Accepted and documented (P6); ordering the purge
   post-commit (phase 3) removes even this.
7. **Multi-instance deployments.** In-memory request registry means two instances can run
   the same erasure concurrently. Idempotency makes this safe in practice; the
   users-row `FOR UPDATE` lock makes it clean. Render runs one instance today — noted,
   not blocking.
8. **`document_pipeline_index.user_id` varchar(24)** — writes already broken for modern
   ids; the delete is harmless either way. Do not widen as part of this repair (scope).
9. **Vault-piece key material.** Server-held vault key shares (piece3/sealed-key work in
   flight on sibling branches) are user-key-dependent state: when those branches land, the
   cascade must add their server-side rows/paths to Tier E/F. The invariant: after
   complete-account deletion, no server-side key material for the user may survive.
10. **Cloud content the cascade cannot reach.** Files in the user's own provider storage
    outside the vault index (user manually moved them, or index rows already lost) are
    orphaned-but-inaccessible. Erasure report must say exactly what was deleted from the
    provider and must not claim the provider account itself is empty.

---

## 4. Decisions requiring Brad's privacy sign-off (numbered, with recommendations)

| # | Decision | Recommendation |
|---|---|---|
| D1 | Immediate hard erasure vs 30-day grace window (anonymize now, delete after 30d — matches existing `deletion_retention_days` and gives a regret window) | **Grace window** for tenant-initiated deletion; immediate for admin-processed GDPR demands where the tenant explicitly confirmed. The existing PENDING status already models this. |
| D2 | `vault_audit_logs` rows chained to deleted items: delete with the items vs schema change to nullable item_id + SET NULL | **Delete with items.** These are per-item operational logs; the compliance chain lives in `certification_events`/`document_access_logs` which survive anonymized. Avoids a schema migration in this repair. |
| D3 | Deleting `user_relationships` rows owned by *other* users (advocate loses a row in their graph) | **Delete.** A relationship to a nonexistent user is meaningless and the FK hard-blocks otherwise. Notify-the-advocate UX is out of scope; note in report. |
| D4 | Audit surfaces (`certification_events`, `document_access_logs`): anonymize vs delete | **Anonymize to fixed tombstone.** Binding precedent: migration 20260615 dropped the FK precisely so audit survives user deletion. Fixed tombstone, not per-user token — per-user tokens re-identify. |
| D5 | `admin_audit_logs.admin_user_id` NOT NULL FK: sentinel users row vs column-nullability migration | **Sentinel row** (`__deleted_user__`). Zero schema change, satisfies FK, keeps admin accountability. Alternative (`SET NULL` migration) is acceptable but adds a prod migration to a privacy repair — worse. |
| D6 | Invite codes created by the deleting user | **Delete created rows; scrub user id from all `used_by` JSON.** Consumed invites encode no compliance obligation; active unconsumed ones should die rather than outlive their creator's authority. |
| D7 | Proof-of-erasure record content + the retention-policy conflict (`user_data` 7y vs erasure) and FEMS-derived data stance | **Persist per-table counts + timestamps + tombstone only; never the original user id.** Amend the GDPR retention table to say: retention applies to consent/audit artifacts in anonymized form; erasure requests override object-level retention. FEMS rows carry no user linkage by design — document, no action. |
| D8 | Provider token revocation at Google/Dropbox/Microsoft during erasure (defense in depth beyond deleting our copies) | **Recommended** as a best-effort post-commit step (phase 3.6): revoke the refresh token at the provider so even a leaked copy dies. Failure = warning, not rollback. |

---

## 5. Evidence log (how each fact above was established)

- `app/core/data_deletion.py` read in full at base commit `f9844b48` (worktree byte-identical
  to canonical checkout, verified pre-task).
- Prod schema: read-only `information_schema` queries via Neon MCP, project
  `flat-block-24520481`, 2026-12-12 — alembic_version `20261110_voice_post_flags`; 80 tables;
  33 FK constraints to `users` all `NO ACTION`; no FK at all on sessions/storage_configs/
  oauth_states/certification_events/document_access_logs/vault_audit_logs.user_id; column
  widths as in §2.4. **No user rows were read; no writes of any kind.**
- ORM cascades: `app/models/models.py` L225-229 + L1481-1482 — 7 relationships total
  (documents, timeline_events, rent_payments, journal_entries, linked_providers,
  vault_items, incidents).
- Alembic-vs-prod divergence: migration `20250506` declares CASCADE for vault/mndes tables,
  `a1b2c3d4e5f6` declares CASCADE/SET NULL for incidents/vault_items — prod shows NO ACTION
  for all of them (tables evidently created by `create_all`, not the migrations).
- Audit-preservation precedent: `alembic/versions/20260615_drop_cert_events_user_fk.py`
  docstring quoted in §2.2.
- Token reality: `docs/adr/0010-token-storage-reality.md` (sessions table = current store
  of record), `docs/adr/0011-user-data-oauth-storage-link-layer.md`.
- User id format: `app/core/user_id.py` — random per-account (`GU`+8 chars), so deleting
  the users row genuinely unlinks identity; a fresh OAuth login mints a new random id.
- Entry-point audit: grep across `app/` — sole caller of the deletion helpers is
  `gdpr_compliance._process_deletion_request`; no router includes GDPR endpoints.
- In-flight siblings: branch diffs `5b7e6b52` / `56d42c7f` read via `git show`; both tasks
  resolved but unmerged as of this writing.
- JSON file stores: `app/services/document_registry.py` L614-660 (registry.json),
  `app/services/vault_upload_service.py` L329-342 (vault_index.json).
