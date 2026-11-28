# The OAuth-Storage Identity Model

> **Read this before building, fixing, or questioning anything that touches
> sign-in, storage, identity, modules, plugins, or user data.** This document
> consolidates the architectural truth spread across
> `SECURITY_AND_PRIVACY_ARCHITECTURE.md`, `docs/adr/0001`, `0010`, `0011`,
> `docs/admin/PRIVACY_AND_ACCEPTABLE_USE_SSOT.md`, and `docs/admin/OAUTH_SETUP.md`
> into one explanation of how the system works **and why it works that way**.
> Written 2026-11-24 so future agents and humans do not need the model
> re-explained in chat.

---

## 1. The model in one paragraph

**The user's cloud storage is the account.** Semptify has no registration,
no passwords, no user table with names or emails. A user's identity is
created at the moment they connect their own cloud storage (Google Drive,
Dropbox, or OneDrive) via OAuth — the act of connecting storage IS the
sign-up, and re-connecting IS the sign-in. Everything the user ever
produces or uploads lives only inside that storage, in the `Semptify5.0/`
vault folder (documents) and the hidden `appDataFolder` (module state).
Semptify servers can process data but can never possess it. One OAuth
client/authorization serves the entire ecosystem — flagship and every
standalone module — and the user's own Drive is the linking layer between
tools. No storage connection → no vault → no modules → no app. That is
not a limitation; it is the design.

## 2. Why it works — the reasoning

Brad's framing: *OAuth storage is where things come together. It is the
environment that lets a user run Semptify tools against their private
information in a private setting.* The model is load-bearing in four ways:

1. **Zero possession is the security.** Whatever Semptify does not hold
   cannot be breached, lost, sold, subpoenaed, or leaked. A full server
   compromise yields random IDs and ciphertext tokens — no documents, no
   names, no keys that matter. The most vulnerable users (tenants facing
   eviction) carry the highest-stakes data; the architecture makes our
   infrastructure the least valuable target in the picture.

2. **Identity without a registry.** There is no user database to own,
   secure, or leak. The OAuth handshake itself produces identity: the
   provider confirms "this is a real person who controls this storage,"
   and that is the only proof Semptify ever needs. One less database,
   one less liability, one less thing to get right.

3. **Portability and survivorship.** The user's data outlives us. If
   Semptify disappears tomorrow, every document is still in the user's
   own cloud, organized under a folder they can open with any file
   browser. Nothing is held hostage, nothing needs exporting — "download
   all your data" is already answered.

4. **The user's storage is the link layer.** Because every module shares
   the same OAuth client, modules can read each other's namespaced state
   files directly from the user's Drive — cross-module integration with
   zero backend, zero APIs, zero shared database to breach.

## 3. How sign-in works — mechanically

### The flagship (server-side, authorization-code flow)

```
User clicks "Connect Google Drive"
  → Google login page (never ours)
  → Google redirects to {base_url}/storage/callback/{provider} + code
  → Server trades code for access + refresh tokens
  → Server mints user_id = <provider><role><random>   e.g. GU7x9kM2pQ
       G/D/O = provider · U/M/V/L/J/A = role        (app/core/user_id.py)
  → Server sets HMAC-signed `semptify_uid` cookie
  → Sessions table row: {user_id, provider, AES-256-GCM encrypted tokens}
```

That is the entire account system. Returning users: cookie → session
check → expired tokens trigger **silent reauthorize** (transparent
redirect through Google and back, no form). `app/modules/storage/router.py`.

**Honest token-storage caveat (ADR-0010):** encrypted OAuth tokens
currently persist in the `sessions` DB table — encrypted at rest, but the
key derives from server-held `SECRET_KEY`, so "zero possession" is fully
true for *data* today and becomes fully true for *tokens* when the
planned vault-first migration lands. Say "encrypted at rest," not
"nothing on our servers," when describing tokens until then.

### Browser modules like app-crm (serverless, implicit-token flow)

There is no server to call back to, so there is **no redirect URI and no
callback** — Google Identity Services hands an access token straight to
the page. What a module needs on the shared OAuth client is only its
origin listed under **Authorized JavaScript origins**. Tokens last ~1h
and are silently re-requested (`prompt: ''`, single 401 retry).

**The two flows, one client:** same `client_id`
(`144818423056-…vns.apps.googleusercontent.com`) in both repos — verified
`.env` `GOOGLE_DRIVE_CLIENT_ID` ↔ app-crm `VITE_GOOGLE_CLIENT_ID`.
Server-side flows fill the client's *redirect URI* list; browser flows
fill its *JavaScript origins* list. One Google Cloud project, one consent
screen, forever. Per-scope consent prompts appear once each on first use —
that is normal Google behavior, not a second authorization system.

## 4. The backbone — onboarding gates

`app/modules/onboarding/config.py` defines serial gates enforced by
middleware (`enable_gate_middleware`):

```
storage_connected → vault_initialized → document_uploaded
```

No storage connection means no vault and no features — inside the
flagship this is mechanical, not aspirational. Onboarding provisions
`Semptify5.0/` (the canonical root — **no leading dot**; `.semptify` is
the hidden config *subfolder*) plus the role's folder tree in the user's
own cloud. Every module in the flagship then rides the one session.

## 5. The two storage surfaces — do not confuse them

| Surface | Scope | Holds | Who writes it |
|---|---|---|---|
| `Semptify5.0/` vault (visible folder) | `drive.file` | User documents, exports, module folders | Flagship + modules under the same client |
| `appDataFolder` (hidden, app-scoped) | `drive.appdata` | Module state: `semptify.<module>.<collection>.json` — one JSON array per file | Each module, its own namespace only |

Rules of the road (ADR-0011):

- Modules **may read** other modules' namespaced files (that is the link
  layer) and **must write only their own** namespace.
- `drive.appdata` only for module state — never a broader Drive scope
  for structured data.
- Whole-array writes, serialized per file; shard by id-prefix if a
  collection outgrows personal scale.
- Reference implementation: `modules/app-crm/src/lib/driveStore.ts`;
  contract: `modules/app-crm/docs/OAUTH-STORAGE.md`.

## 6. What may live where — the four buckets

`app/core/privacy_aup.py` is the machine-enforced SSOT
(`may_store_on_server` fails closed). For a **tenant**:

- `server_allowed`: anonymous user ID, provider name, opaque subject ID,
  gate flags, role, timestamps, encrypted tokens, tenant-created landlord
  contacts.
- `vault_only`: name, email, address, phone, DOB, case details, all
  document content, timeline, journal, evidence, contacts, drafts,
  consent records.
- `vault_forbidden`: other users' data, server secrets/logs, tracking
  artifacts.
- `never_collected`: analytics, click/page tracking, IP logs, device
  fingerprints, behavioral profiles.

Any module needing server-side PII storage must implement the consent
gate first (explain fields, retention, opt-in, skippable, consent record
written to the user's vault). Do not route around this rule with
"metadata" columns — the rule is about the data, not the column name.

## 7. The dev carve-out — god mode is not a bug

`dev-godmode-token` → `LocalDiskProvider`
(`app/services/storage/local_disk.py`) makes every provider call hit
local disk so Brad's dev/case-side environment runs without OAuth. This
is a declared carve-out by design — never "fix" it, never require OAuth
storage for it, and never let its local-disk shortcuts leak into
user-facing flows.

## 8. File map — where the truth lives

| Concern | Canonical source |
|---|---|
| Vault paths (SSOT — all paths come from here) | `app/core/vault_paths.py` |
| User ID format / provider+role codes | `app/core/user_id.py` |
| OAuth connect + callback (flagship) | `app/modules/storage/router.py` (`/storage/callback/{provider}`) |
| Onboarding gates + config | `app/modules/onboarding/` (NO-TOUCH — ask Brad first) |
| Vault folder spec / role folder trees | `app/sdk/vault/folder_spec.py`, `app/modules/onboarding/role_configs/*.json` |
| Token store (current reality + migration plan) | `docs/adr/0010`, `app/core/oauth_token_manager.py` |
| Provider factory + god mode | `app/services/storage/__init__.py`, `local_disk.py` |
| Privacy buckets / enforcement | `app/core/privacy_aup.py`, `docs/admin/PRIVACY_AND_ACCEPTABLE_USE_SSOT.md` |
| Module state contract (browser side) | `modules/app-crm/docs/OAUTH-STORAGE.md`, `src/lib/driveStore.ts` |
| OAuth client / scopes setup | `docs/admin/OAUTH_SETUP.md` |
| Three-layer model + role-scoped policy | `SECURITY_AND_PRIVACY_ARCHITECTURE.md` |

## 9. Open decisions (as of 2026-11-24)

- **Standalone-module vault gate.** app-crm self-provisions
  (`ensureVaultPath()` in `drivePicker.ts`) rather than requiring the
  flagship vault to exist first. Requiring `Semptify5.0/` presence before
  unlock would extend "no vault → no app" to standalone modules; lazy
  provisioning keeps them usable alone. Undecided — Brad's call.
- **F-001 module-declared vault folders** (`SEMPTIFY_FEATURE_NEEDS.md`):
  modules currently can't declare vault folder needs — the registry keys
  by role only. Nested-path support needed in the leaf resolver.
- **Token vault-first migration (ADR-0010 "Migration A"):** gated on
  Brad's OK because it touches NO-TOUCH onboarding.

## 10. Rules for anyone building on this

1. Never add a Semptify-side proxy for user content — user data must not
   transit our infrastructure.
2. Never invent a second OAuth client/project/consent for a Semptify
   module — the one client is the ecosystem keystone.
3. Browser modules get **JS origins**, not callbacks. Only server-side
   flows register redirect URIs.
4. `drive.appdata` for module state; `drive.file` only where vault
   access is genuinely needed; never broader scopes for structured data.
5. Tenant PII → vault or consent gate. Fail closed.
6. New storage providers plug into the existing factory — never a
   parallel one (Known Failure #16).
7. God-mode/local-disk stays a dev carve-out — invisible to real users.
