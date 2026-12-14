---
description: Product positioning and GUI pillars for Semptify
---

# Product Positioning

## Mission canon (Brad, 2026-12-10 — binding on every agent, AI, and person working on this)

**Semptify is not a business model.** It is a public-benefit tool — built
for the general public, non-commercial, non-biased, no pressure, no
promotion, no monetization of users. It exists only to give people solid,
basic tools to use. Funding, grants, and donations are about keeping the
lights on — never profit.

**Semptify is not legal advice.** It is an organizational and documentation
tool. The core idea: **let the documents speak for themselves.** A tenant
should never have to re-tell months of chaos over the phone — they organize
their documents, timeline, and evidence once, then hand an attorney, legal
aid, HOME Line, or advocate the organized case and say "look through it —
can you help me?" The product's job is documentation, organization,
timeline, and sharing — communicating what actually happened through the
tenant's own records.

**CARDINAL RULE: no sign-up, no sign-in (Brad, 2026-12-10).** A tenant
never creates a Semptify account — no registration form, no username, no
password, no email capture, no accounts database. The user's own cloud
storage connection IS their identity: connect Google/Dropbox/OneDrive and
they are in. Semptify never holds credentials and never has an accounts
table worth breaching. Never add a signup/login surface for users. (Steward
and admin passcode gates are operator controls, not user accounts — they
are fine; user-facing login is not.)

**CARDINAL RULE: Semptify never encrypts user files (Brad, 2026-12-12).**
Content encryption of user documents is the USER's job, done in their own
storage if they want it — never Semptify's. Any platform-held key material
(server secrets, per-user salts, unwrap/sealing keys, key-escrow or
access-unlock schemes that let the platform into the vault — including
"zero-custody" or split-key designs that still leave the server inside the
deletion chain) makes Semptify another entity besides the user with
control. That goes against SSOT and is not allowed. Never propose, spec,
or build vault/content encryption or key-custody infrastructure unless
Brad explicitly reverses this rule. Transport security (TLS) is plumbing,
not custody, and stays.

**The privacy boundary behind the rule (Brad, 2026-12-10):** we do not WANT
user information — no names, no emails, no contact details, no behavioral
tracking, no records of who anybody is. Identity overhead belongs to the
storage provider: the user's cloud sign-in is the key to their storage, and
their storage is their security. Everything they own lives in THEIR cloud,
not on our servers. The reasons are structural, not just ethical: less
server overhead and congestion, and — critically — no records means nothing
for a curious party to ever find. There is no name to search because the
name was never collected. Implementation precision for agents: the
pseudonymous role-prefixed user id (`GU…`/`DU…`/`OU…`) exists only as a
technical key for gates and vault ownership — it is not an account and must
never be joined to a name, email, or any identifying detail. Operational
telemetry must never carry user content, names, or identifying data; log
paths and non-identifying error detail only.

**The simple path is the product.** Most users want: upload documents →
understand what they have → hand it off to someone who can help. Advanced
tools exist for power users, but they stay behind progressive disclosure —
never in front of a stressed tenant.

## Priorities

1. **User-friendly and simple.** "Quick, Easy, and painless."
   - Semptify is a **DOCUMENT ORGANIZER** for renters/tenants.
   - Core function: document everything between landlord and tenant throughout the tenancy.
   - Keep good records of all interactions.
   - The GUI must be simple enough for a stressed tenant to use immediately.

2. **Give the user "armour" to protect themselves.**
   - Information is straight-up **FACTS**. No opinions.
   - The library/context engine surfaces verified facts only.

## Two GUI pillars

- **RECORD** — Document capture, vault, timeline, journal. Big "Add Record" button everywhere.
- **KNOW** — Library of verified facts, rights guides, context engine. Facts only, no opinions.

Everything else (advocate, manager, admin, legal) is secondary. The tenant GUI should be brutally simple: a timeline of everything that's happened, and a library of facts.

## Cost framing — banned

Do not promote Semptify by reference to cost. No "no cost", "free", "$0",
"no subscription/premium tier" slogans, stats, or selling points on public
surfaces — Semptify is not a business model and is not sold on being free
(Brad, 2026-09-17). Factual FAQ answers and nonprofit funding transparency
(donate page, about-page funding section, ethics refusals such as "no VC
funding / no paywalling") are allowed; promotional cost framing is not.
