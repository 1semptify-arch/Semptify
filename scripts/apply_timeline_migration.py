"""Retired manual unified_timeline migration helper.

The historical helper manually created a SQLite ``unified_timeline`` view and
then stamped ``alembic_version``. That is no longer safe or meaningful:

- Alembic revision ``20250422_unified_timeline`` is an explicit no-op because
  the SQL view is dead schema;
- no application code queries the database view; and
- the zero-possession teardown drops the legacy ``documents`` table that the
  view depended on.

This script intentionally performs no schema or Alembic-version changes. It
remains as a fail-safe target for old runbooks and catalog entries so they do
not recreate the retired view or forge a partial migration stamp. Use
``alembic upgrade head`` for database migration instead.
"""


def main() -> int:
    print(
        "unified_timeline is retired legacy schema; no action taken. "
        "Run 'alembic upgrade head' for database migration."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
