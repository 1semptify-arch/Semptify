---
description: Onboarding gate system and module status
---

# Onboarding Gates

## HOW THIS IS BUILT — NON-NEGOTIABLE FACTS (Brad, 2026-12-10)

Read this before touching anything here. These are not design preferences.
They are what the system IS. They do not change, for anyone, ever. If you
don't like it, sorry — this is not your project to redesign.

1. **There is no sign-up and no sign-in. There never will be.** No
   registration, no login page, no password, no email verification, no
   account recovery, no accounts table. Do not add one. Do not "fix" the
   absence of one. The absence is the product.
2. **The user's cloud storage connection IS the account.** Connecting
   Google/Dropbox/OneDrive is the entire identity system. That one act is
   their key, their security, and their proof of ownership. It is not a
   step before the account — it IS the account.
3. **We do not want user information. Any of it.** No names, no emails,
   no contacts, no tracking, no records of who anybody is. You cannot
   search for what was never collected — that is intentional, permanent,
   and the entire point.
4. **Everything the user owns lives in the user's own cloud.** Not on our
   servers. We are not the custodian of their data and never will be.
5. **This is not a business model.** No capture, no retention mechanics,
   no monetization of users, no growth hacking. Nothing that exists to
   benefit the operator at the user's expense may be built here.
6. **It is not legal advice and never becomes legal advice.** It is a
   documentation and organization tool. The documents speak for themselves.
7. **The gates are readiness proofs, not account steps.** They exist so a
   tenant never depends on a broken vault — nothing more. They are not a
   funnel, not a signup flow, not engagement machinery.

If any of this looks "wrong" to you, you are carrying assumptions from
products built to exploit their users. Those assumptions are wrong here.
The design is deliberate, it was chosen for reasons that are documented in
`.devin/rules/01-product-positioning.md`, and it is final. Work within it
or do not work on this module.


Canonical implementation lives in `app/modules/onboarding/`.

## ONBOARDING SOLO (Brad, 2026-09-23)

This module is **tenant-only**. The role-selection page and its template
were deleted outright (`/choose-role` 404s; legacy `/select-role.html` /
`/role-select` redirect to `/onboarding/providers`). No UI or URL parameter
may reference a role — every account created through onboarding is a tenant
(`oauth.py ALLOWED_ROLES = {"tenant","user"}`; `storage/router.py
MINTABLE_ROLES` gates every new-account minting point, and a `role` param
that did not come from a verified identity demotes to tenant). Professional
roles (advocate, legal, manager, admin) are onboarded through a **separate
add-on in another repo**, networked later — do not re-add a role picker or
role copy here. There is **no in-repo elevation path**: the
`/api/storage/role` switch endpoint was deleted entirely — no invite code,
PIN, or parameter opens another role in this repo.

## Gates (three — declared in `app/modules/onboarding/config.py`)

1. `storage_connected` — OAuth completed to the user's cloud drive.
2. `vault_initialized` — vault fully proven: folders, files, token backup, and a live write/read probe all pass. Marked only at the end of vault setup — never on folder creation alone.
3. `document_uploaded` — marked once the first real document is deposited into the vault (written to the tenant's own cloud drive, read back, certified, registered, timeline entry, event emitted). The vault is the document's permanent home — this gate proves it can receive and hold one.

`client_activated` was removed on 2026-05-12. Do not reintroduce it.

## Where enforcement actually lives

`app/core/onboarding_state.py` is the live enforcement path (consumed by `StorageRequirementMiddleware`). It reads all three gates. A user with `storage_connected` and `vault_initialized` but not `document_uploaded` is routed to `/onboarding/vault-setup/inspect`.

`OnboardingGateMiddleware` in `app/modules/onboarding/middleware.py` is **not registered** — `app/main.py` passes `enable_gate_middleware=False`, so `register_onboarding()` skips `add_middleware`. Its `gate_routes` dict is dead code in production and editing it changes nothing at runtime. Two prior agent sessions lost time there. Gate-enforcement changes go in `app/core/onboarding_state.py`.

## Corrections (2026-09-15)

- This file previously said the `vault_initialized` and `document_uploaded` marks are "written atomically." **False in code:** `mark_gate()` commits inside itself (`gates.py`), so the two calls at the end of `POST /api/vault/verify` are two sequential commits. A crash between them leaves vault-marked/document-unmarked. The consequence is bounded — `/onboarding/complete` and the `/onboarding/status` page both route such a user to `/onboarding/vault-setup/inspect` — but do not rely on the atomicity claim.
- The 2026-09-12 decision that `document_uploaded` is a passive proof receipt was **superseded 2026-09-15**: Brad decided it is an enforced gate that completes onboarding, and that vault creation gets split from vault completion so the vault no longer waits on a user document. See `handoffs/onboarding-full-rebuild-spec-2026-09-16.md` — the canonical onboarding spec (supersedes `onboarding-rewrite-2026-09-15.md`, including removal of the upload-first/pending-doc mechanics). Until that lands, live behaviour is as described above.

## Activation requirements

- Add `register_onboarding(app, config)` to `main.py`.
- Disable the old `onboarding_router` in `main.py`.
- Remove the onboarding OAuth callback from `storage.py`.
- Test on Render.

## Design notes

- Onboarding is gate-driven, not flag-driven. Route based on the first incomplete gate in `storage_connected` → `vault_initialized` → `document_uploaded`.
- Own OAuth callback at `/onboarding/callback/{provider}` (separate from storage reconnect).
- Config defaults vault folders from `app/core/vault_paths.py`.
- Token cached immediately via `token_manager.store_token()`.
- All redirects must be SSOT-compliant.
