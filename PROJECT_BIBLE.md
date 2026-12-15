# Semptify Project Bible

This document is the canonical source-of-truth for the Semptify FastAPI repository.
It defines the authoritative build reference, governance rules, onboarding flow, and the disciplined doc hierarchy that all developers, reviewers, and AI agents must follow.

## Our Identity

### Semptify is a tenant rights advocate organization

### Tenant advocacy, not neutrality

We exist to advance the rights of tenants facing housing insecurity,
documentation challenges, and legal uncertainty. We are on the side
of tenants, always—but only when they exercise their lawful rights.

## Our Ethics

Semptify advocates for tenants' lawful rights under housing law. We do
not endorse, promote, or support illegal, unethical, or unjust behavior
by any party—including tenants who violate leases, damage property, or
refuse legitimate obligations.

We believe empowered tenants who follow their leases remove every
landlord excuse. Rights come with responsibilities.

Our mission is rights protection through lawful documentation and
education, not circumvention of the law.

## 1. Canonical Source-of-Truth Hierarchy

Use the following files as the primary authoritative references.
If any other file conflicts with these, the canonical file wins unless the team explicitly agrees to a new canonical replacement.

1. `PROJECT_BIBLE.md` — Project governance, doc hierarchy, and source-of-truth rules.
2. `README.md` — Canonical developer build, run, and local onboarding instructions.
3. `AGENTS.md` — Canonical AI behavior and product standard guide.
4. `SECURITY_AND_PRIVACY_ARCHITECTURE.md` — Canonical integrity, security, and privacy guide.
5. `DEPLOYMENT_READINESS.md` — Canonical production readiness and deployment verification checklist.
6. `BUILD_GUIDE_SSOT.md` — Canonical build status, testing results, and known issues.
7. `SEMPTIFY_SYSTEM_MANIFEST.md` — Canonical module registry: active modules, disabled modules, tier map, and rules for adding new modules. **Any AI must read this before touching any module or router.**

`REQUIRED_READING.md` is the canonical reading manifest — it defines which of these docs (and which others) every agent or developer must read, in what order, and which are stale. When the required-reading set changes, update that file, not the scattered lists in skills/rules.

## 2. Single Build Reference

All build and startup instructions must be maintained in `README.md`.
This is the authoritative developer build guide.

Use `README.md` for:

- local environment setup
- dependency installation
- running the development server
- supported runtime modes
- basic project structure
- health and API endpoint references

Do not treat `QUICKSTART.md`, `ENTERPRISE_README.md`, or other ad hoc docs as the primary build guide. Those are supplementary and should link back to `README.md`.

## 3. Integrity and Governance Compass

The project must be aligned with these core values:

- protect tenant rights and evidence integrity
- preserve user control and privacy
- avoid ads, manipulation, and hidden data collection
- keep workflows calm, transparent, and stress-safe
- prefer deterministic, auditable behavior over cleverness

For any question about ethics, AI behavior, or product policy, consult `AGENTS.md`.
For any question about security, privacy, or production safety, consult `SECURITY_AND_PRIVACY_ARCHITECTURE.md`.

## 4. Approved Onboarding Flow (Core 5.0)

The canonical first-run onboarding flow, verified against live code
2026-09-15, is:

1. Welcome screen (`static/public/welcome.html`, served at `/`)
2. **`/preamble`** — the only new-vs-returning branch point
   (`app/modules/preamble/router.py`). Earlier versions of this section
   omitted it.
3. **Storage connection (MANDATORY)** (`/onboarding/providers`) → OAuth → callback
4. **Vault setup — three steps, not one:**
   - `/onboarding/vault-setup` → `POST /api/vault/init` (folders only)
   - `/onboarding/vault-setup/security` → `POST /api/vault/security`
     (encrypted token backup, then a live write/read/delete probe on a
     Semptify-owned file under `SYSTEM_FOLDER`; marks `vault_initialized`)
   - `/onboarding/vault-setup/inspect` → `POST /api/vault/verify`
     (write/read-back probe, then the first document through the full
     pipeline; marks `vault_initialized` + `document_uploaded`)
5. `/onboarding/complete` → tenant home via `route_user()`

**Correction (2026-09-28):** the role-selection step is gone — onboarding-solo
(PR #317) removed the role picker entirely; every onboarded user is a tenant.
Legacy `/onboarding/role-select` / `/select-role.html` URLs redirect to
providers. `route_user()` no longer fans out by role.

**Note:** Storage connection is mandatory for Core 5.0. There is no "skip" option.
Documents are stored in user's cloud provider (Google Drive, Dropbox, or OneDrive).
The aspirational 9-step Extended journey has been archived to `concepts/EXTENDED_USER_JOURNEY_CONCEPT.md`.

### Gate Chain

Onboarding is gate-driven, not flag-driven. Each gate unlocks the next:

```text
[nothing] → storage_connected → vault_initialized → document_uploaded → [onboarding complete]
```

- `storage_connected` — OAuth completed to the tenant's own cloud provider.
- `vault_initialized` — marked at the end of step 2 after the vault proves itself: folders exist, the encrypted token backup is written and read back, and a live Semptify-owned write/read/delete probe under `SYSTEM_FOLDER` succeeds. Never marked on folder creation alone.
- `document_uploaded` — marked in step 3 once the first real document is deposited into the vault — written to the tenant's own cloud drive, read back, certified, registered, and placed on the timeline. The vault is the document's permanent home; this gate proves the vault can actually receive and hold it.

**Live enforcement — read this before changing any gate logic.**
`app/core/onboarding_state.py` is the live enforcement path, consumed by
`StorageRequirementMiddleware` (`app/main.py`). It reads all three gates.
A user with `storage_connected` and `vault_initialized` but not
`document_uploaded` is routed to `/onboarding/vault-setup/inspect`.

`OnboardingGateMiddleware` (`app/modules/onboarding/middleware.py`) is
**not registered** — `app/main.py` constructs `OnboardingConfig` with
`enable_gate_middleware=False`, so `register_onboarding()` skips
`add_middleware`. Its `gate_routes` dict is dead code in production.
Changing it has no runtime effect; two prior agent sessions lost time
"fixing" it. Any change to gate enforcement belongs in
`app/core/onboarding_state.py`.

**Correction (2026-09-15):** this section previously stated that
`vault_initialized` and `document_uploaded` are "written atomically." That
was **false in code:** `mark_gate()` commits inside itself
(`app/modules/onboarding/gates.py`). The two marks are now at separate
endpoints — `vault_initialized` at the end of `POST /api/vault/security`
and `document_uploaded` at the end of `POST /api/vault/verify` — so a crash
after step 2 leaves `vault_initialized` set and `document_uploaded` unset.
That intermediate state is the intended split: the user is routed to
`/onboarding/vault-setup/inspect` to complete the final document gate.

The 2026-09-12 decision that `document_uploaded` is a passive proof receipt
was **superseded on 2026-09-15**: Brad decided it is an enforced gate that
completes onboarding, alongside splitting vault creation from vault
completion. The canonical onboarding spec is now
`handoffs/onboarding-full-rebuild-spec-2026-09-16.md` (supersedes
`onboarding-rewrite-2026-09-15.md` and removes the upload-first/pending-doc
mechanics). Until that work lands, the live behaviour is as described
above.

The `client_activated` gate was removed on 2026-05-12 — do not reintroduce it. See `.devin/rules/08-onboarding-gates.md`.

### Canonical Onboarding Implementation

**Primary:** `app/modules/onboarding/` — self-contained, config-driven onboarding module.

| File | Responsibility |
| ------ | --------------- |
| `config.py` | Product-specific settings (roles, providers, folders, gates) |
| `gates.py` | Gate check/mark/query — reads `User.completed_groups` |
| `oauth.py` | Token exchange, identity verification, user creation |
| `vault.py` | Vault folder creation and verification |
| `router.py` | All routes (pages, OAuth, vault APIs) |
| `middleware.py` | Gate enforcement for incomplete users |
| `register.py` | Single-call wiring: `register_onboarding(app, config)` |

**Legacy (being replaced):** `app/routers/onboarding.py` + onboarding logic in `app/routers/storage.py`.

### Canonical Onboarding Assets

- `static/onboarding/welcome.html`
- `static/onboarding/index.html`
- `static/onboarding/providers.html`
- `static/onboarding/providers-reconnect.html`

This flow must land the user in an active vault session and the tenant home page, not a dead-end or ambiguous state.

## 5. Doc Rules for Developers and Agents

- When making a code change, update the relevant canonical doc first.
- If a new feature needs documentation, add it to `README.md` and only then add supplementary docs.
- If an AI agent is asked to make a recommendation, it must cite this hierarchy and prefer the canonical files.
- Do not create new top-level files without first checking whether `README.md`, `AGENTS.md`, or `SECURITY_AND_PRIVACY_ARCHITECTURE.md` already cover it.

## 6. Practical Enforcement

- `README.md` is the build bible.
- `PROJECT_BIBLE.md` is the governance bible.
- `AGENTS.md` is the AI and product ethics bible.
- `SECURITY_AND_PRIVACY_ARCHITECTURE.md` is the system integrity bible.
- `DEPLOYMENT_READINESS.md` is the production acceptance bible.
- `SEMPTIFY_SYSTEM_MANIFEST.md` is the module registry bible. **All new modules are registered in `app/core/product_manifest.py` — never directly in `main.py`.**

If there is any ambiguity, update `PROJECT_BIBLE.md` and the referenced canonical doc.

## 7. Recommended Workstream

1. Keep `README.md` updated with the current local build and startup steps.
2. Keep `AGENTS.md` updated when product or AI behavior policies change.
3. Keep `SECURITY_AND_PRIVACY_ARCHITECTURE.md` updated for any security or privacy changes.
4. Keep `DEPLOYMENT_READINESS.md` updated for deployment and release checks.
5. Use this file as the first-level reference before consulting other docs.

## 8. Worked Example — Build Bible "No Band-Aids" in Practice

**Problem:** The landing page rebuild needed a sourced hero fact strip. The immediate ask could have been solved by hardcoding a statistic.

**Root cause:** Semptify had no system to keep any public-facing factual claim current. The `ContextFact` model existed, but the verifier only checked whether a source URL responded to `HEAD`, not whether the claimed figure still appeared in the source. The Calder-Wang/Kim rent-pricing study showed exactly why this matters: the same authors' later version changed the estimated markup from `$25/month` to `$53/month`.

**Fix:** Extend the existing `ContextFact` + `context_engine/verifier.py` + `data_freshness_manager.py` stack rather than build a third system. Added `canonical_value` and `extraction_pattern` to `ContextFact`, rewrote the verifier to fetch source content and compare the extracted figure, promoted `data_freshness` to `ProductTier.CORE`, and wired a Render cron job to re-verify landing claims daily.

**Outcome:** Public-facing numeric claims are now mechanically verified on a schedule. A drift or extraction failure becomes a freshness alert, and the landing page auto-hides the claim until a human confirms it. See `docs/adr/0009-fact-check-freshness-system.md` and `HANDOFF_factcheck_freshness_buildnow.md` for the full design.
