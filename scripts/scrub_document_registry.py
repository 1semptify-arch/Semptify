"""Prepare a privacy-scrubbed copy of a legacy document registry JSON file.

The runtime document registry is memory-only. This script exists only for the
operator-gated cleanup of legacy ``data/registry/registry.json`` files created
before that boundary was enforced.

Default mode is a dry run: it validates the scrub transformation and prints a
summary without writing anything. Use ``--output`` for a scrubbed copy, or
``--in-place --confirm-in-place`` only after explicit operator approval.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRUB_VERSION = 1
REDACTED_USER = "[redacted-user]"
REDACTED_ACTOR = "[redacted-actor]"
REDACTED_ALERT_DESCRIPTION = "Redacted legacy integrity alert"

SAFE_CUSTODY_DETAILS = frozenset(
    {
        "Document registered",
        "Document retrieved via API",
        "Document flagged for review",
        "TAMPER DETECTED: Content hash mismatch",
        "Integrity hash mismatch: Stored combined hash invalid",
        "Integrity verified: All hashes match",
    }
)
SAFE_VERSION_CHANGES = frozenset({"Initial registration"})

DOCUMENT_KEYS = frozenset(
    {
        "document_id",
        "user_id",
        "case_number",
        "original_filename",
        "file_size",
        "mime_type",
        "content_hash",
        "metadata_hash",
        "combined_hash",
        "status",
        "integrity_status",
        "is_duplicate",
        "original_document_id",
        "duplicate_ids",
        "duplicate_count",
        "forgery_alerts",
        "forgery_score",
        "requires_review",
        "registered_at",
        "last_verified_at",
        "last_accessed_at",
        "custody_chain",
        "versions",
        "current_version",
        "storage_path",
        "intake_document_id",
        "privacy_scrubbed",
        "privacy_scrubbed_at",
        "privacy_scrub_version",
    }
)
CUSTODY_KEYS = frozenset({"timestamp", "action", "actor", "details", "ip_address", "device_info", "integrity_hash"})
ALERT_KEYS = frozenset({"indicator", "severity", "description", "affected_area", "evidence", "detected_at"})
VERSION_KEYS = frozenset({"version", "timestamp", "content_hash", "changes", "changed_by"})


def _increment(stats: dict[str, int], key: str, amount: int = 1) -> None:
    stats[key] = stats.get(key, 0) + amount


def _scrub_custody_record(record: dict[str, Any], stats: dict[str, int]) -> dict[str, Any]:
    unknown_keys = set(record) - CUSTODY_KEYS
    if unknown_keys:
        _increment(stats, "custody_unknown_keys_dropped", len(unknown_keys))

    scrubbed = {key: record.get(key) for key in CUSTODY_KEYS if key in record}

    actor = record.get("actor")
    if actor and actor != "system":
        _increment(stats, "custody_actors_redacted")
        scrubbed["actor"] = REDACTED_ACTOR
    elif not actor:
        scrubbed["actor"] = None

    details = record.get("details") or ""
    if details and details not in SAFE_CUSTODY_DETAILS:
        _increment(stats, "custody_details_redacted")
    scrubbed["details"] = details if details in SAFE_CUSTODY_DETAILS else ""

    for key in ("ip_address", "device_info"):
        if record.get(key):
            _increment(stats, f"custody_{key}_redacted")
        scrubbed[key] = None

    return scrubbed


def _scrub_alert(alert: dict[str, Any], stats: dict[str, int]) -> dict[str, Any]:
    unknown_keys = set(alert) - ALERT_KEYS
    if unknown_keys:
        _increment(stats, "alert_unknown_keys_dropped", len(unknown_keys))

    scrubbed = {key: alert.get(key) for key in ALERT_KEYS if key in alert}
    if alert.get("description") != REDACTED_ALERT_DESCRIPTION:
        _increment(stats, "alert_descriptions_redacted")
    scrubbed["description"] = REDACTED_ALERT_DESCRIPTION

    for key in ("affected_area", "evidence"):
        if alert.get(key):
            _increment(stats, f"alert_{key}_redacted")
        scrubbed[key] = None

    return scrubbed


def _scrub_version(version: dict[str, Any], stats: dict[str, int]) -> dict[str, Any]:
    unknown_keys = set(version) - VERSION_KEYS
    if unknown_keys:
        _increment(stats, "version_unknown_keys_dropped", len(unknown_keys))

    scrubbed = {key: version.get(key) for key in VERSION_KEYS if key in version}

    changed_by = version.get("changed_by")
    if changed_by and changed_by != "system":
        _increment(stats, "version_actors_redacted")
        scrubbed["changed_by"] = REDACTED_ACTOR
    elif not changed_by:
        scrubbed["changed_by"] = None

    changes = version.get("changes") or ""
    if changes and changes not in SAFE_VERSION_CHANGES:
        _increment(stats, "version_details_redacted")
    scrubbed["changes"] = changes if changes in SAFE_VERSION_CHANGES else ""

    return scrubbed


def scrub_document(document: dict[str, Any], stats: dict[str, int], scrubbed_at: str) -> dict[str, Any]:
    """Scrub one legacy registry document without exposing any of its values."""
    unknown_keys = set(document) - DOCUMENT_KEYS
    if unknown_keys:
        _increment(stats, "document_unknown_keys_dropped", len(unknown_keys))

    scrubbed = {key: document.get(key) for key in DOCUMENT_KEYS if key in document}

    if document.get("original_filename"):
        _increment(stats, "original_filenames_redacted")
    scrubbed["original_filename"] = ""

    if document.get("case_number"):
        _increment(stats, "case_numbers_redacted")
    scrubbed["case_number"] = None

    if document.get("user_id"):
        _increment(stats, "user_ids_redacted")
    scrubbed["user_id"] = REDACTED_USER if document.get("user_id") else None

    for key in ("storage_path", "intake_document_id"):
        if document.get(key):
            _increment(stats, f"{key}_redacted")
        scrubbed[key] = None

    custody_chain = document.get("custody_chain") or []
    if not isinstance(custody_chain, list):
        raise ValueError("custody_chain must be a list when present")
    scrubbed_custody = []
    for record in custody_chain:
        if not isinstance(record, dict):
            raise ValueError("custody_chain entries must be objects")
        scrubbed_custody.append(_scrub_custody_record(record, stats))
    scrubbed["custody_chain"] = scrubbed_custody

    alerts = document.get("forgery_alerts") or []
    if not isinstance(alerts, list):
        raise ValueError("forgery_alerts must be a list when present")
    scrubbed_alerts = []
    for alert in alerts:
        if not isinstance(alert, dict):
            raise ValueError("forgery_alerts entries must be objects")
        scrubbed_alerts.append(_scrub_alert(alert, stats))
    scrubbed["forgery_alerts"] = scrubbed_alerts

    versions = document.get("versions") or []
    if not isinstance(versions, list):
        raise ValueError("versions must be a list when present")
    scrubbed_versions = []
    for version in versions:
        if not isinstance(version, dict):
            raise ValueError("versions entries must be objects")
        scrubbed_versions.append(_scrub_version(version, stats))
    scrubbed["versions"] = scrubbed_versions

    scrubbed["privacy_scrubbed"] = True
    scrubbed["privacy_scrubbed_at"] = scrubbed_at
    scrubbed["privacy_scrub_version"] = SCRUB_VERSION
    return scrubbed


def scrub_registry(data: dict[str, Any], scrubbed_at: str | None = None) -> tuple[dict[str, Any], dict[str, int]]:
    """Scrub a registry mapping and return ``(scrubbed_data, summary_counts)``."""
    if not isinstance(data, dict):
        raise ValueError("registry JSON must be an object keyed by document id")

    scrubbed_at = scrubbed_at or datetime.now(UTC).isoformat()
    stats: dict[str, int] = {"documents": 0}
    scrubbed: dict[str, Any] = {}

    for document_id, document in data.items():
        if not isinstance(document, dict):
            raise ValueError(f"registry entry {document_id!r} is not an object")
        stats["documents"] += 1
        scrubbed[document_id] = scrub_document(document, stats, scrubbed_at)

    return scrubbed, stats


def validate_scrubbed(data: dict[str, Any]) -> list[str]:
    """Fail closed if any scrub-invariant is violated."""
    errors: list[str] = []
    for document_id, document in data.items():
        if document.get("original_filename"):
            errors.append(f"{document_id}: original_filename retained")
        if document.get("case_number"):
            errors.append(f"{document_id}: case_number retained")
        if document.get("user_id") not in (None, REDACTED_USER):
            errors.append(f"{document_id}: user_id retained")
        if document.get("storage_path"):
            errors.append(f"{document_id}: storage_path retained")
        if document.get("intake_document_id"):
            errors.append(f"{document_id}: intake_document_id retained")

        for index, record in enumerate(document.get("custody_chain") or []):
            prefix = f"{document_id}: custody[{index}]"
            if record.get("ip_address") or record.get("device_info"):
                errors.append(f"{prefix} retained ip/device data")
            if record.get("details") and record.get("details") not in SAFE_CUSTODY_DETAILS:
                errors.append(f"{prefix} retained free-text details")
            if record.get("actor") not in ("system", REDACTED_ACTOR, None):
                errors.append(f"{prefix} retained actor identity")

        for index, alert in enumerate(document.get("forgery_alerts") or []):
            prefix = f"{document_id}: forgery_alerts[{index}]"
            if alert.get("affected_area") or alert.get("evidence"):
                errors.append(f"{prefix} retained evidence")
            if alert.get("description") != REDACTED_ALERT_DESCRIPTION:
                errors.append(f"{prefix} retained description")

        for index, version in enumerate(document.get("versions") or []):
            prefix = f"{document_id}: versions[{index}]"
            if version.get("changes") and version.get("changes") not in SAFE_VERSION_CHANGES:
                errors.append(f"{prefix} retained free-text changes")
            if version.get("changed_by") not in ("system", REDACTED_ACTOR, None):
                errors.append(f"{prefix} retained actor identity")

    return errors


def _write_json_atomically(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".scrub-tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def scrub_file(input_path: Path, output_path: Path | None = None, *, overwrite: bool = False) -> dict[str, int]:
    """Read, scrub, validate, and optionally write a registry JSON file."""
    data = json.loads(input_path.read_text(encoding="utf-8"))
    scrubbed, stats = scrub_registry(data)
    errors = validate_scrubbed(scrubbed)
    if errors:
        raise ValueError("scrub validation failed: " + "; ".join(errors[:10]))

    if output_path is not None:
        if output_path.exists() and not overwrite:
            raise FileExistsError(f"output exists (use --overwrite): {output_path}")
        _write_json_atomically(output_path, scrubbed)

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("registry_json", type=Path, help="legacy registry JSON to inspect/scrub")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--output", type=Path, help="write scrubbed JSON to this separate path")
    mode.add_argument("--in-place", action="store_true", help="atomically replace the input after confirmation")
    parser.add_argument("--overwrite", action="store_true", help="allow --output to replace an existing file")
    parser.add_argument(
        "--confirm-in-place",
        action="store_true",
        help="required with --in-place; confirms operator approval to rewrite the input",
    )
    args = parser.parse_args()

    if args.in_place and not args.confirm_in_place:
        parser.error("--in-place requires --confirm-in-place")
    if args.confirm_in_place and not args.in_place:
        parser.error("--confirm-in-place is only meaningful with --in-place")
    if args.output and args.output.resolve() == args.registry_json.resolve():
        parser.error("--output may not overwrite the input; use --in-place --confirm-in-place instead")

    try:
        output_path = args.registry_json if args.in_place else args.output
        stats = scrub_file(args.registry_json, output_path, overwrite=args.overwrite or args.in_place)
    except (OSError, ValueError, json.JSONDecodeError, FileExistsError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    result = {
        "mode": "in-place" if args.in_place else ("output" if args.output else "dry-run"),
        "input": str(args.registry_json),
        "output": str(output_path) if output_path else None,
        "residual_notice": (
            "Document IDs, timestamps, statuses, and hashes are preserved for structural validation; "
            "the scrubbed file remains a legacy artifact and is never loaded by the runtime registry."
        ),
        "stats": stats,
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
