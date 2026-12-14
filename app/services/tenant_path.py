"""Tenant home path steps — the marked path, extracted for testability.

Extracted from the nested ``_tenant_path_steps`` in ``app/main.py`` (2026-12-10,
lane-one PR-B) so the projection can be unit-tested without booting the app.
Behavior is unchanged except for the lane-one addition: when the tenant has a
document whose read they have not confirmed yet, a "Check what Semptify read"
step appears right after the document step — chronological order, one action
per D3.
"""

from __future__ import annotations

from urllib.parse import quote

from app.core.navigation import navigation


def _reconnect_href(return_to: str) -> str:
    """Canonical reconnect entry with the current page preserved."""
    return f"{navigation.get_reconnect_flow()}?return_to={quote(return_to, safe='/')}"


def build_tenant_path_steps(
    vault_connected: bool,
    document_count: int,
    journal_count: int,
    next_deadline: dict | None,
    unreviewed_vault_id: str | None = None,
) -> list[dict]:
    """The marked path for the tenant home — deterministic and chronological.

    Every step carries a state: 'done', 'now', or 'later'. Exactly one
    step is 'now' — the first incomplete action — and it carries the
    page's primary call to action. If all concrete steps are done, a
    steady-state 'keep your record current' step becomes 'now' so the
    path never dead-ends. An urgent deadline (<= 7 days) overrides and
    becomes 'now' — Time to Real Help beats routine order.

    ``unreviewed_vault_id`` is the lane-one signal (D3): the newest vault
    document whose read the tenant has not confirmed. When present, the
    read-check step is incomplete and — sitting right after the document
    step in chronological order — naturally becomes the one 'now' action
    unless an urgent deadline overrides it.
    """
    steps = [
        {
            "done": vault_connected,
            "label": "Your storage is connected" if vault_connected else "Connect your storage",
            "detail": (
                "Everything you save stays in your own vault."
                if vault_connected
                else "Link your storage so your documents have a safe home."
            ),
            "href": _reconnect_href(navigation.get_role_home("tenant")),
            "cta": "Connect storage",
        },
        {
            "done": document_count > 0,
            "label": (
                "Your documents are saved"
                if document_count > 0
                else "Save your first document"
            ),
            "detail": (
                f"{document_count} document{'s' if document_count != 1 else ''} in your vault."
                if document_count > 0
                else "Notices, letters, photos — they matter later."
            ),
            "href": "/tenant/capture",
            "cta": "Add a document",
        },
    ]

    # Lane-one read step (D3) — only exists once there is something to read.
    # Done when no document is waiting for its read to be checked.
    if document_count > 0:
        steps.append(
            {
                "done": unreviewed_vault_id is None,
                "label": (
                    "You checked what Semptify read"
                    if unreviewed_vault_id is None
                    else "Check what Semptify read"
                ),
                "detail": (
                    "You reviewed the read of your document."
                    if unreviewed_vault_id is None
                    else "See what was pulled from your document — you decide if it's right."
                ),
                "href": f"/dc/read/{unreviewed_vault_id}" if unreviewed_vault_id else "/dc",
                "cta": "Check the read",
            }
        )

    steps.append(
        {
            "done": journal_count > 0,
            "label": (
                "What happened is on the record"
                if journal_count > 0
                else "Record what happened"
            ),
            "detail": (
                f"{journal_count} journal entr{'ies' if journal_count != 1 else 'y'} — dated, in your own words."
                if journal_count > 0
                else "Write it down while it's fresh — dates and details matter later."
            ),
            "href": "/gui/record/journal/create",
            "cta": "Write in your journal",
        }
    )

    for step in steps:
        step["state"] = "done" if step.pop("done") else "later"

    if all(s["state"] == "done" for s in steps):
        steps.append(
            {
                "state": "later",
                "label": "Keep your record current",
                "detail": "New notice, conversation, or payment — log it as it happens.",
                "href": "/tenant/capture",
                "cta": "Record something",
            }
        )

    # Reference steps — always available, always later in the path.
    steps.extend(
        [
            {
                "state": "later",
                "label": "Know your rights",
                "detail": "Plain-English guides and the actual law.",
                "href": "/law-library",
            },
            {
                "state": "later",
                "label": "Get help when you need it",
                "detail": "Guided help, hotlines, and legal aid near you.",
                "href": "/tenant/get-help",
            },
        ]
    )

    # Exactly one 'now': the first step that isn't done. Deadline wins.
    urgent = (
        next_deadline
        and next_deadline.get("days_remaining") is not None
        and next_deadline["days_remaining"] <= 7
    )
    if urgent:
        days = next_deadline["days_remaining"]
        steps.insert(
            0,
            {
                "state": "now",
                "label": f"A deadline is coming — {next_deadline['title']}",
                "detail": (
                    f"{next_deadline['date']} — {days} day{'s' if days != 1 else ''} away. "
                    "Talk to a person before it passes."
                ),
                "href": "/tenant/get-help",
                "cta": "Get help now",
            },
        )
    else:
        for step in steps:
            if step["state"] != "done":
                step["state"] = "now"
                break
    return steps
