---
description: How to use the canonical Vault SDK
---

# Vault SDK

Use `app.sdk.vault` for all vault operations.

```python
from app.sdk.vault import VaultClient, TENANT_VAULT
```

## Design

- Zero dependencies on FastAPI, SQLAlchemy, middleware, or navigation.
- All paths come from `app.core.vault_paths` (SSOT).
- `VaultClient(provider, access_token, user_id, folder_spec)` takes the token directly; no lookup.
- Methods: `create_folders()`, `health_check()`, `repair()`.
- Pre-built specs: `TENANT_VAULT`, `ADVOCATE_VAULT`, `LEGAL_VAULT`, `RESEARCH_VAULT`.
- Gate marking is the caller's responsibility — the SDK never touches gates or the DB.

## vault.db write concurrency

- `mutate_remote()` is optimistic and versioned: each committed write advances `vault_meta.mutation_version` in the same transaction as the caller's work, then verifies the remote file bytes before and after upload.
- A stale or overlapping writer raises `VaultDbConflictError`; it must not silently overwrite a newer remote write. `ensure_remote()` uses the same checks for first-time creation and schema migration uploads. Callers should retry the whole logical operation only when their `work(conn)` is safe to rerun.
- Provider uploads overwrite `vault.db` in place. Do not delete the remote DB before re-uploading — deletion creates a data-loss window without closing the race.
- This is not atomic compare-and-swap. The storage-provider interface exposes no etag or conditional write, so a cross-instance writer that commits only after another writer's post-upload verification can still overwrite it. Closing that remainder requires provider-native conditional-write support; do not add a server-side manifest or tenant metadata copy to work around it.
- The post-upload read is conflict detection, not the commit point. If that read fails after the provider acknowledged the upload, the write is treated as committed and the verification failure is logged. If the upload call raises after the candidate bytes landed, the SDK recognizes those bytes as committed instead of inviting a duplicate retry.
- Each mutation now costs three downloads plus one upload. Batch all writes for one logical operation into a single `mutate_remote()` call.

## Pre-built specs

- `TENANT_VAULT` — base folders (documents, certificates).
- `ADVOCATE_VAULT` — adds client_files, case_notes, legal_filings.
- `LEGAL_VAULT` — adds court_exhibits, case_files, discovery.
- `RESEARCH_VAULT` — adds research, dossiers.

## Storage tiers

- **USER** — Google Drive / Dropbox / OneDrive (user owns).
- **SYSTEM** — Cloudflare R2 (system indexes).
- **LOCAL** — Server memory / token cache (ephemeral).
