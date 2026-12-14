# Alembic migration topology and production handling

Date: 2026-12-14
Audience: deployment and database operators
Status: canonical for the migration chain ending at `20261214_merge_train_heads`

This document records the create-or-omit decisions that make a fresh PostgreSQL
database reproducibly reach Alembic head, and the safe production upgrade path.
It is an operations document, not a data-retrieval runbook.

## Binding decisions

1. **`unified_timeline` is intentionally omitted.** It is dead schema. No
   application code queries the SQL view; the timeline API composes its result
   in Python/SQLAlchemy. The view also depends on the legacy `documents` table,
   which the approved zero-possession teardown drops at the current head.
2. **The 2026-04 PostgreSQL full-text-search surface is intentionally omitted.**
   The retro-inserted migration referenced `vault_items` before that table was
   created and `documents.extracted_text`, which never existed in the baseline
   schema. Production does not have either `search_vector` column. If FTS is
   needed later, design it in a new forward migration against the then-current
   schema and privacy boundary.
3. **The pre-Alembic baseline is a frozen snapshot.** Revision `4662caf39763`
   now creates the schema that existed before the first operational revision.
   Do not update that snapshot to match current models. Later migrations carry
   the schema forward.
4. **`vault_items`, `incidents`, and `vault_audit_logs` are created and survive
   at head.** Their fresh-chain definitions use the live column names
   (`item_metadata` and `incident_metadata`) and the final widened
   `VARCHAR(256)` user-id contract.
5. **The server-side document manifest surface is intentionally absent at
   head.** The zero-possession teardown drops `document_shares`,
   `vault_hash_index`, `vault_user_index`, `vault_index`, and `documents`.
   Row data in those tables is not migrated. That deletion is the approved
   privacy design, not an accident to be repaired downstream.

## Why the chain failed before this repair

- `4662caf39763` was originally an empty baseline, so fresh databases had none
  of the tables later revisions altered.
- Alembic's default `alembic_version.version_num` width is `VARCHAR(32)`, but
  shipped revision ids include values longer than 32 characters. The baseline
  now widens that column before long revision ids can be written.
- `20250422_unified_timeline` was inserted into a position where `vault_items`
  did not yet exist, and its view SQL referenced columns that were not present
  at that point.
- `20250424_add_search_indexes` was inserted before `vault_items` existed and
  referenced `documents.extracted_text`, which was never part of the baseline.
- Some later migrations assumed tables normally created by SQLAlchemy
  `create_all` already existed. Alembic runs before `create_all` in deployment,
  so those operations now guard with the inspector and skip objects owned by
  the model-only boundary.

## Measured production state

Read-only production inspection during this repair found:

- `alembic_version` was `20261110_voice_post_flags`; production was not yet at
  head.
- `unified_timeline` did not exist.
- neither `documents.search_vector` nor `vault_items.search_vector` existed.
- the legacy `documents`/vault-index table family still existed and therefore
  still needs the approved zero-possession teardown migration.

That combination is direct evidence that production is downstream of the
historical positions without owning the objects those positions once described.
Do not treat the version stamp alone as proof of object presence.

Follow-up read-only inspection for the user-profile drift found:

- `users.display_name` (`VARCHAR(100)`) and `users.avatar_url` (`VARCHAR(500)`)
  still existed even though the stamp was downstream of the historical drop;
- both columns were `NULL` in all 49 production user rows at inspection time;
- no index, constraint, or view definition referenced either column;
- the `users` table owner was `neondb_owner`.

The caller audit found no live server-side read or write of either column. The
canonical user upsert stores only provider/storage identity; `/api/auth/me`
returns only authentication status, masked user id, provider, and role; the
`User` ORM model does not declare either column. SDK `UserInfo` still carries
legacy optional fields, but the live response model never emits them, so they
are client dead surface rather than a schema dependency. The remaining server-side
`display_name` references are not `users`-column dependencies: onboarding
OAuth may receive a provider display name transiently but uses only the
provider subject for user creation, and legacy `user_service.link_provider`
has no callers while targeting `LinkedProvider` rather than `users` (its
adjacent email/display-name drift is logged separately). Reaching the former
head would not remove the columns because already-passed migrations do not
re-run. Revision `20261213_drop_users_display_avatar_drift` is therefore the
forward-only cleanup path: it drops the columns only when present, no-ops on a
clean fresh chain, and refuses to run if either column contains a non-null
value.

Follow-up inspection for the branch-ordering package width drift found two
different states. Before this correction, a fresh chain created `packages`,
`package_attestations`, `package_attachments`, `mndes_exhibit_packages`, and
`mndes_exhibit_items` with `user_id` at `VARCHAR(24)`: those tables are created
on branches that the fresh topological order can reach after the parallel
widening branch has already run. Production, by contrast, already had the two
MNDES tables at `VARCHAR(256)` and owned by `neondb_owner`, while the older
`packages`/`package_attestations`/`package_attachments` family was absent.
Read-only production inspection did not write or change any database object.

The caller audit found no live server-side writer for the older package table
family and no live writer for `mndes_exhibit_items`. The MNDES service uses
`mndes_exhibit_packages` only as a bounded legacy read/import source into the
owner's vault overlays. Revision `20261213_widen_package_user_ids` is therefore
the forward-only correction: it widens those five `user_id` columns to
`VARCHAR(256)` when the tables exist, leaves fresh-chain creation order
untouched, and no-ops for databases that never owned part of the legacy package
surface. The findings previously logged as `intake-ed600c82` and
`intake-a387dc67` are resolved by that revision.

## Production upgrade path

Production is already downstream of every edited historical revision.
Therefore the historical repairs do not re-run in production. A normal
deployment should simply run:

```bash
alembic upgrade head
```

From the measured production stamp `20261110_voice_post_flags`, Alembic applies
only the pending forward path:

- `20261211_function_access_tokens` — creates database-backed function access
  tokens.
- `20261212_scrub_deep_ocr_payload` — scrubs tenant-analysis payloads from
  `document_pipeline_index` where present.
- `20261212_drop_vault_manifest` — drops the retired `unified_timeline` view if
  present, then drops the server-side document manifest tables in FK-safe
  order without `CASCADE`.
- `20261212_merge_migration_heads` — merge-only revision joining the December
  branches.
- `20261213_drop_users_display_avatar_drift` — guarded forward-only cleanup
  that drops legacy `users.display_name`/`avatar_url` columns when present and
  no-ops when they are already absent.
- `20261213_widen_package_user_ids` — widens surviving package/MNDES `user_id`
  columns to `VARCHAR(256)` when present. In measured production this makes no
  schema change for the absent older package family or the already-wide MNDES
  tables, but it still must run so the database reaches the canonical head.
Operational rules:

1. **Do not stamp production directly to head.** The pending teardown and scrub
   migrations must execute.
2. **Do not replay the baseline over production.** It is for empty databases.
   Existing unstamped databases require a separate, deliberate stamp decision.
3. **Do not add `CASCADE` to the teardown.** If an unknown dependent object
   blocks a drop, stop and inspect that object. Failure is preferable to
   silently widening the deletion radius.
4. **Check object ownership before deploying.** Known Failure #20 applies:
   Neon Auth/Data API roles can own objects that `neondb_owner` cannot alter.
   The production database is `semptifty_db` (the typo is real), not `neondb`.
5. **Re-check profile-column emptiness immediately before production apply.**
   The drift cleanup is a destructive column drop by design, but the measured
   columns were `NULL` in every row. If `COUNT(display_name)` or
   `COUNT(avatar_url)` on `public.users` is non-zero, stop; the migration will
   fail loudly rather than delete unexpected values. Do not manually clear
   those values without a separate privacy decision.
6. **Expect deletion of the manifest-table contents.** That is the approved
   zero-possession outcome. There is no server-side data migration for those
   rows by design.

## Fresh-database validation

Static topology tests run without a database:

```bash
venv311/Scripts/python.exe -m pytest tests/test_alembic_migration_graph.py -q
```

The live PostgreSQL proof is opt-in so it cannot accidentally run against a
real database. Create an empty throwaway database whose name begins with
`semptify_migration_test_`, then point the test at it:

```powershell
createdb semptify_migration_test_<date-or-random-suffix>
$env:SEMPTIFY_ALEMBIC_TEST_DATABASE_URL = "postgresql+psycopg2://<user>:<password>@<host>:<port>/semptify_migration_test_<date-or-random-suffix>"
venv311\Scripts\python.exe -m pytest tests\test_alembic_migration_graph.py -q
```

The test refuses to run unless the database name has the required prefix and
the public schema starts empty. It runs `alembic upgrade head`, then asserts:

- the database stamp equals Alembic's single head;
- `alembic_version.version_num` is wide enough for shipped revision ids;
- `unified_timeline` does not exist;
- the document-manifest table family does not exist at head;
- `vault_items`, `incidents`, `vault_audit_logs`, and
  `document_pipeline_index` do exist at head;
- vault user-id and metadata column names/widths match the final widened
  database contract; and
- `users.display_name` and `users.avatar_url` are absent at head.
- `mndes_exhibit_packages`, `mndes_exhibit_items`, `packages`,
  `package_attestations`, and `package_attachments` all use
  `user_id VARCHAR(256)` at head.
A second `alembic upgrade head` against the same migrated scratch database
should complete as a no-op. The test then deliberately re-adds the two legacy
profile columns, rewinds only the scratch Alembic stamp to the cleanup
migration's parent, proves the migration refuses to drop a non-empty column,
clears the synthetic probe value, and proves the production-style forward path
drops the drift and returns the scratch database to head. This stamp rewind is
a scratch-database rehearsal technique only; it is forbidden in production.

## Boundary with `create_all`

Alembic head is the canonical boundary for migration-owned schema, but it is
not necessarily the entire ORM schema. A small number of model-only tables
remain `create_all`-owned. Migrations that touch those tables must use
inspector guards because Alembic runs before `create_all` during deployment.
Do not "fix" that by moving objects backwards into the frozen baseline; add a
new forward migration when ownership is meant to change.

`create_all` can only create metadata whose owning module has already been
imported. Module-local models such as `context_explanation_entries` are not
covered merely by importing `app.models.models`; validation of this boundary
must import the owning module explicitly, as the regression test and scratch
probe do.

## Legacy helper behavior

`scripts/apply_timeline_migration.py` is retained only as a fail-safe target
for old runbooks. It intentionally performs no schema or Alembic-version
changes. It must never recreate `unified_timeline` or forge a partial
`alembic_version` stamp.

## Rules for future migrations

- Add new forward migrations; do not retro-insert migrations into positions
  production has already passed.
- If a migration depends on a table, either the migration chain must create
  that table earlier or the operation must be inspector-guarded with the
  ownership boundary documented.
- If a future feature needs timeline aggregation or FTS, build it against the
  post-zero-possession schema rather than reviving the retired objects.
- Downgrades after the zero-possession teardown recreate empty shells only.
  They are not a data recovery mechanism.
