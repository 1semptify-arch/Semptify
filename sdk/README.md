# Semptify Python SDK

A Python client library for the Semptify 5.0 API, shipped inside the Semptify
repository. Provides typed access to Semptify services for tenant rights
protection.

## Installation

There is **no published `semptify-sdk` package** — `pip install semptify-sdk`
does not work. The SDK ships in this repository in two forms:

1. **Modular package** — the `sdk/` directory. Add the repository root to
   `PYTHONPATH` (or copy the `sdk/` package into your project) and
   `from sdk import SemptifyClient`.
2. **Single-file implementation** — `semptify_sdk.py` at the repository root.
   Copy that one file into your project and
   `from semptify_sdk import SemptifyClient`.

Both surfaces expose the same auth, document, and vault contract. The only
runtime dependency is `httpx`.

## Authentication — read this first

Semptify identity is a **server-issued HMAC-signed cookie** named
`semptify_uid` in `<user_id>.<signature>` form. The SDK cannot mint or sign
this cookie — only the server's OAuth callback can. A raw user id is **not**
authentication and the SDK will never send one as the cookie value.

The normal integration flow:

1. Direct the user's browser (or a browser embedded in your app) through
   storage OAuth: `GET /storage/auth/{provider}` on your Semptify instance,
   where `provider` is one of the ids returned by
   `client.auth.get_providers()` — for example `google_drive`, `dropbox`, or
   `onedrive` (not `google`).
2. After the callback completes, read the `semptify_uid` cookie value the
   server set in that browser session.
3. Construct the SDK client with it:

```python
from sdk import SemptifyClient

client = SemptifyClient(
    base_url="http://localhost:8000",
    signed_cookie="<user_id>.<server-issued-signature>",
)
```

Advanced/manual alternative: if your integration owns the callback endpoint
and captures the provider's `code` and `state` query parameters **before any
browser consumes them**, `client.login(provider, code, state)` (or
`client.auth.complete_oauth(...)`) can complete the flow. The callback
response is HTML, not JSON; success is proven by the `Set-Cookie` header the
server issues. A consumed or expired state/code pair cannot be replayed.

## Quick Start

```python
from sdk import SemptifyClient

client = SemptifyClient(
    base_url="http://localhost:8000",
    signed_cookie="<user_id>.<server-issued-signature>",
)

# Upload a document into the tenant-owned vault (store + certify bytes)
doc = client.documents.upload("lease_agreement.pdf")

# Canonical one-step tenant upload+read flow
intake_doc = client.documents.intake_upload("eviction_notice.pdf")

# Process an already-vaulted document through the documents pipeline
result = client.documents.process_vault_document(intake_doc.vault_id)

# Get AI-powered case analysis
analysis = client.copilot.analyze_case()

# Check upcoming deadlines
deadlines = client.timeline.get_deadlines(days_ahead=30)
```

## Features

### Authentication (`client.auth`)

```python
# List enabled storage providers (live JSON endpoint)
providers = client.auth.get_providers()

# Start OAuth — returns the provider authorization URL to open in a browser
url = client.auth.get_auth_url("google_drive")

# Complete OAuth from an unconsumed callback pair (advanced; see above)
user = client.auth.complete_oauth("google_drive", code, state)

# Get the identity described by the current signed cookie (or None)
user = client.auth.get_current_user()

# Validate the current storage token
ok = client.auth.validate_session()

# Logout — clears the server session and the local cookie copy
client.auth.logout()
```

`switch_role` is **not** a supported external operation: roles are
established by server-controlled identity/verification flows. Calling it
raises `UnsupportedOperationError` without any network call.

### Document Management (`client.documents`)

```python
# Store + certify bytes in the vault (no analysis pipeline)
doc = client.documents.upload("path/to/document.pdf", document_type="lease")

# Canonical vault-first intake: upload + immediate read
intake_doc = client.documents.intake_upload("document.pdf")

# Run the full documents pipeline on an already-vaulted document
result = client.documents.process_vault_document(intake_doc.vault_id)

# List vault-backed documents (limit/offset are client-side slices)
docs = client.documents.list_documents()

# Get a process-local pipeline record (ephemeral processing id, NOT a
# durable vault id — pipeline records do not survive a server restart)
doc = client.documents.get_document("process_id")

# Download original bytes for a durable vault document
content = client.documents.download("vault_id", "output.pdf")

# Delete a durable vault document (tenant-owner only, server-enforced)
client.documents.delete_document("vault_id")
```

The legacy process-memory intake helpers `get_intake_status`,
`get_critical_issues`, and `get_upcoming_deadlines` have no vault-first
aggregate equivalent. They now raise `UnsupportedOperationError` immediately
**without a network call** instead of hitting removed routes. Deadline data
lives in the canonical timeline/calendar surfaces (`client.timeline`).

### Timeline & Deadlines (`client.timeline`)

```python
from datetime import date

# Add an event
event = client.timeline.add_event(
    event_type="notice_received",
    title="3-Day Notice Received",
    event_date=date.today(),
    importance="critical",
)

# Get events
events = client.timeline.get_events(
    start_date=date(2024, 1, 1),
    event_type="notice_received",
)

# Get upcoming deadlines
deadlines = client.timeline.get_deadlines(days_ahead=30)

# Calculate statute of limitations
statute = client.timeline.calculate_statute(
    violation_type="habitability",
    jurisdiction="california",
    incident_date=date(2024, 1, 15),
)

# Get timeline summary
summary = client.timeline.get_timeline_summary()
```

### AI Copilot (`client.copilot`)

```python
# Chat with the copilot
response = client.copilot.chat(
    message="What are my options for responding to this eviction notice?",
    conversation_type="case_strategy",
)

# Get comprehensive case analysis
analysis = client.copilot.analyze_case(
    include_documents=True,
    include_timeline=True,
)

# Analyze a specific document
doc_analysis = client.copilot.analyze_document(
    document_id="doc_123",
    analysis_type="comprehensive",
)

# Draft a letter
letter = client.copilot.draft_letter(
    letter_type="demand",
    recipient="Landlord",
    key_points=["Repair request ignored", "Health hazard"],
    tone="firm",
)

# Get recommendations
recommendations = client.copilot.get_recommendations(urgency="high")
```

### Complaint Management (`client.complaints`)

```python
# Create a complaint
complaint = client.complaints.create(
    complaint_type="habitability",
    title="Mold and Water Damage",
    description="...",
    violations=["failure_to_repair"],
)

# Get complaint
complaint = client.complaints.get_complaint("complaint_id")

# List complaints
complaints = client.complaints.list_complaints(status="submitted")

# Submit to agency
result = client.complaints.submit("complaint_id", agency="hud")

# Add document to complaint
client.complaints.add_document("complaint_id", "doc_id")

# Get available templates
templates = client.complaints.get_templates(agency_type="hud")

# Get regulatory agencies
agencies = client.complaints.get_agencies(jurisdiction="california")

# Generate PDF
pdf_content = client.complaints.generate_pdf("complaint_id")
```

### Briefcase (`client.briefcase`)

```python
# Create a briefcase
briefcase = client.briefcase.create(
    name="Habitability Case",
    case_type="habitability",
)

# Add document
item = client.briefcase.add_document(
    briefcase_id="bc_123",
    document_id="doc_456",
    tags=["evidence"],
)

# Add note
note = client.briefcase.add_note(
    briefcase_id="bc_123",
    title="Inspection Notes",
    content="...",
)

# Get items
items = client.briefcase.get_items("bc_123", item_type="document")

# Export briefcase
export = client.briefcase.export("bc_123", format="pdf")

# Share briefcase
client.briefcase.share("bc_123", email="lawyer@example.com")
```

### Vault Document Storage (`client.vault`)

The vault is the tenant-owned certified document store in the tenant's own
cloud storage. It has **no** item-permission model, no client-side encryption
helpers, no lock/unlock, and no vault-wide audit API — the old
`add_item`/`grant_access`/`get_audit_log`/`get_stats`/`lock`/`unlock` surface
targeted routes that never existed and has been removed.

```python
# Upload + certify a document (store-only; use client.documents for intake)
doc = client.vault.upload(
    "lease.pdf",
    document_type="lease",
    tags=["housing"],
)

# List certified user-visible vault documents
docs = client.vault.list_files(document_type="lease")

# Download original bytes
content = client.vault.download(doc.id, "copy.pdf")

# Delete a vault document (tenant-owner only; deletion is destructive and
# the server requires RED/high-assurance access — certificates are retained
# for the audit trail)
client.vault.delete(doc.id)
```

## Error Handling

```python
from sdk.exceptions import (
    SemptifyError,
    AuthenticationError,
    SemptifyPermissionError,
    NotFoundError,
    ValidationError,
    RateLimitError,
    ServerError,
    StorageRequiredError,
    UnsupportedOperationError,
)

try:
    doc = client.documents.get_document("invalid_id")
except NotFoundError as e:
    print(f"Document not found: {e.message}")
except StorageRequiredError as e:
    print(f"Storage connection required: {e.redirect_url}")
except AuthenticationError as e:
    print(f"Authentication failed: {e.message}")
except SemptifyPermissionError as e:
    print(f"Permission denied: {e.message}")
except ValidationError as e:
    print(f"Validation error: {e.errors}")
except RateLimitError as e:
    print(f"Rate limited, retry after {e.retry_after} seconds")
except ServerError as e:
    print(f"Server error: {e.message}")
except UnsupportedOperationError as e:
    print(f"Operation no longer exists server-side: {e.message}")
except SemptifyError as e:
    print(f"API error: {e.message}")
```

## Async Support

The underlying HTTP transport supports async use through the shared
`async_client`:

```python
import asyncio

async def main():
    async with SemptifyClient(
        "http://localhost:8000",
        signed_cookie="<user_id>.<server-issued-signature>",
    ) as client:
        health = await client.ahealth_check()

asyncio.run(main())
```

## Context Manager

```python
# Sync context manager
with SemptifyClient("http://localhost:8000", signed_cookie=cookie) as client:
    docs = client.documents.list_documents()
```

## Configuration

```python
client = SemptifyClient(
    base_url="http://localhost:8000",       # API base URL
    signed_cookie="<user_id>.<signature>",  # server-issued auth cookie
    timeout=30.0,                           # request timeout in seconds
)
```

`user_id` may also be passed as non-authenticating metadata, but it is never
sent as the `semptify_uid` cookie. `api_key` is a legacy bearer session id,
not a general-purpose API key and not a substitute for storage OAuth.

## Data Classes

The SDK provides typed data classes for API responses:

- `UserInfo` — session identity (email/profile fields are normally `None`;
  Semptify does not store OAuth profile data)
- `Document` — document metadata
- `IntakeDocument` — intake processing results
- `VaultDocument` — certified vault document metadata
- `TimelineEvent` — timeline event
- `Complaint` — complaint details
- `Briefcase` — briefcase details

## Version

SDK version: 5.0.0
