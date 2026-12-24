"""Minimize legacy admin-audit client identifiers.

Revision ID: 20261216_minimize_admin_audit_client_ids
Revises: 20261214_merge_train_and_main_heads
Create Date: 2026-12-16

Retention decision (Brad-approved privacy-minimization lane): the security-
necessary persisted retention window for admin-audit client IP addresses and
user agents is **zero days**. Admin accountability needs actor, role, action,
target, details, and timestamp; it does not need the client's network identity
or browser fingerprint. Client identifiers may exist only transiently in
memory for abuse prevention and must never be persisted in admin-audit rows.

The application already stopped writing the dedicated ``ip_address`` and
``user_agent`` columns. This forward-only data migration minimizes legacy rows
that may still exist in production copies, development databases, exports, or
restored backups:

- dedicated ``ip_address``/``user_agent`` values are set to NULL in every row;
- client-identifier keys embedded in legacy JSON ``details`` are removed; and
- IP literals embedded in surviving detail strings are redacted.

The migration is deliberately inspector-guarded so a fresh chain, a database
missing the legacy columns, or a database without the table can still reach
head. It prints only row counts as operational evidence; it never prints the
identifier values being removed.

Downgrade is a no-op: deleted personal data must not be restorable through
Alembic. Reversibility is by pre-migration backup/snapshot only, as required
by the production migration decision.
"""

import ipaddress
import json
import re
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "20261216_minimize_admin_audit_client_ids"
down_revision: str | Sequence[str] | None = "20261214_merge_train_and_main_heads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "admin_audit_logs"
_IDENTIFIER_COLUMNS = ("ip_address", "user_agent")
_IDENTIFIER_DETAIL_KEYS = frozenset(
    {
        "ip",
        "ipaddress",
        "clientip",
        "clienthost",
        "remoteaddr",
        "remoteaddress",
        "xforwardedfor",
        "forwardedfor",
        "useragent",
        "useragentstring",
        "clientuseragent",
    }
)
_IP_CANDIDATE_RE = re.compile(
    r"(?<![0-9A-Fa-f:.])[0-9A-Fa-f:.]*(?:[.:][0-9A-Fa-f:.]*){2,}(?![0-9A-Fa-f:.])"
)


def _normalized_detail_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _is_identifier_detail_key(key: Any) -> bool:
    return _normalized_detail_key(key) in _IDENTIFIER_DETAIL_KEYS


def _iter_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _iter_strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_strings(child)


def _collect_identifier_strings(value: Any, sensitive_strings: set[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if _is_identifier_detail_key(key):
                sensitive_strings.update(_iter_strings(child))
            else:
                _collect_identifier_strings(child, sensitive_strings)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _collect_identifier_strings(child, sensitive_strings)


def _redact_ip_literals(text: str) -> str:
    def replace_candidate(match: re.Match) -> str:
        original = match.group(0)
        try:
            ipaddress.ip_address(original)
            return "[withheld-ip]"
        except ValueError:
            pass

        candidate = original.rstrip(".")
        trailing = original[len(candidate) :]
        if candidate != original:
            try:
                ipaddress.ip_address(candidate)
                return f"[withheld-ip]{trailing}"
            except ValueError:
                pass

        if candidate.count(":") == 1:
            host, port = candidate.rsplit(":", 1)
            if port.isdigit():
                try:
                    ipaddress.ip_address(host)
                    return f"[withheld-ip]{trailing}"
                except ValueError:
                    pass
        return original

    return _IP_CANDIDATE_RE.sub(replace_candidate, text)


def _scrub_text(text: str, sensitive_strings: set[str]) -> str:
    scrubbed = str(text)
    terms = {
        term
        for term in sensitive_strings
        if isinstance(term, str) and term and term.lower() not in {"unknown", "none", "null"}
    }
    for term in sorted(terms, key=len, reverse=True):
        scrubbed = re.compile(re.escape(term), re.IGNORECASE).sub("[withheld]", scrubbed)
    return _redact_ip_literals(scrubbed)


def _scrub_value(value: Any, sensitive_strings: set[str]) -> Any:
    if isinstance(value, dict):
        scrubbed = {}
        for key, child in value.items():
            if _is_identifier_detail_key(key):
                continue
            scrubbed[key] = _scrub_value(child, sensitive_strings)
        return scrubbed
    if isinstance(value, (list, tuple)):
        return [_scrub_value(child, sensitive_strings) for child in value]
    if isinstance(value, str):
        return _scrub_text(value, sensitive_strings)
    return value


def _parse_details(raw: Any) -> Any:
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw
    return raw


def _scrub_details(raw: Any) -> tuple[Any, bool]:
    parsed = _parse_details(raw)
    sensitive_strings: set[str] = set()
    _collect_identifier_strings(parsed, sensitive_strings)
    scrubbed = _scrub_value(parsed, sensitive_strings)
    return scrubbed, scrubbed != parsed


def _details_table() -> sa.Table:
    return sa.Table(
        _TABLE,
        sa.MetaData(),
        sa.Column("log_id", sa.Integer, primary_key=True),
        sa.Column("details", sa.JSON),
    )


def _column_identifier_count(bind, identifier_columns: list[str]) -> int:
    if not identifier_columns:
        return 0
    predicate = " OR ".join(f"{column} IS NOT NULL" for column in identifier_columns)
    return bind.execute(sa.text(f"SELECT COUNT(*) FROM {_TABLE} WHERE {predicate}")).scalar_one()


def _details_rows_still_scrubbable(bind) -> int:
    rows = bind.execute(sa.text(f"SELECT log_id, details FROM {_TABLE}")).yield_per(500)
    remaining = 0
    for row in rows:
        _scrubbed, changed = _scrub_details(row._mapping["details"])
        if changed:
            remaining += 1
    return remaining


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    if not inspector.has_table(_TABLE):
        print("admin_audit_client_id_minimization: skipped reason=table_absent")
        return

    existing_columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    identifier_columns = [column for column in _IDENTIFIER_COLUMNS if column in existing_columns]
    total_rows = bind.execute(sa.text(f"SELECT COUNT(*) FROM {_TABLE}")).scalar_one()

    before_column_rows = _column_identifier_count(bind, identifier_columns)
    updated_column_rows = 0
    if before_column_rows:
        assignments = ", ".join(f"{column} = NULL" for column in identifier_columns)
        predicate = " OR ".join(f"{column} IS NOT NULL" for column in identifier_columns)
        result = bind.execute(sa.text(f"UPDATE {_TABLE} SET {assignments} WHERE {predicate}"))
        updated_column_rows = (
            result.rowcount if result.rowcount is not None and result.rowcount >= 0 else before_column_rows
        )

    scrubbed_detail_rows = 0
    remaining_detail_rows = 0
    if "details" in existing_columns:
        rows = bind.execute(sa.text(f"SELECT log_id, details FROM {_TABLE}")).yield_per(500)
        updates = []
        for row in rows:
            scrubbed, changed = _scrub_details(row._mapping["details"])
            if changed:
                updates.append({"row_id": row._mapping["log_id"], "details": scrubbed})

        scrubbed_detail_rows = len(updates)
        if updates:
            details_table = _details_table()
            for update in updates:
                bind.execute(
                    details_table.update()
                    .where(details_table.c.log_id == update["row_id"])
                    .values(details=update["details"])
                )
        remaining_detail_rows = _details_rows_still_scrubbable(bind)

    after_column_rows = _column_identifier_count(bind, identifier_columns)
    if after_column_rows or remaining_detail_rows:
        raise RuntimeError(
            "admin-audit client identifier minimization incomplete: "
            f"column_rows_remaining={after_column_rows} detail_rows_remaining={remaining_detail_rows}"
        )

    print(
        "admin_audit_client_id_minimization: "
        f"total_rows={total_rows} "
        f"column_rows_before={before_column_rows} column_rows_updated={updated_column_rows} "
        f"column_rows_after={after_column_rows} detail_rows_scrubbed={scrubbed_detail_rows} "
        f"detail_rows_remaining={remaining_detail_rows}"
    )


def downgrade() -> None:
    """Irreversible privacy cleanup — never restore removed client identifiers."""
    return
