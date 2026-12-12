"""Regression checks for the Alembic revision graph.

Deployment runs ``alembic upgrade head`` and verifies the database stamp against
Alembic's single current head. These tests keep parallel migration branches from
silently reintroducing an ambiguous production upgrade path.
"""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

_REQUIRED_ZERO_POSSESSION_LINEAGE = {
    "20261211_function_access_tokens",
    "20261212_drop_vault_manifest",
    "20261212_scrub_deep_ocr_payload",
    "20261212_merge_migration_heads",
}


def _script_directory() -> ScriptDirectory:
    repo_root = Path(__file__).resolve().parents[1]
    config = Config(str(repo_root / "alembic.ini"))
    config.set_main_option("script_location", str(repo_root / "alembic"))
    return ScriptDirectory.from_config(config)


def _lineage(script: ScriptDirectory, head: str) -> set[str]:
    seen: set[str] = set()
    pending = [head]
    while pending:
        revision_id = pending.pop()
        if revision_id in seen:
            continue
        seen.add(revision_id)
        down_revision = script.get_revision(revision_id).down_revision
        if down_revision is None:
            continue
        if isinstance(down_revision, str):
            pending.append(down_revision)
        else:
            pending.extend(down_revision)
    return seen


def test_alembic_has_single_current_head() -> None:
    heads = _script_directory().get_heads()

    assert len(heads) == 1, f"Ambiguous Alembic upgrade path; heads: {sorted(heads)}"


def test_zero_possession_migrations_are_in_production_lineage() -> None:
    script = _script_directory()
    heads = script.get_heads()
    assert len(heads) == 1, f"Ambiguous Alembic upgrade path; heads: {sorted(heads)}"

    lineage = _lineage(script, heads[0])

    assert _REQUIRED_ZERO_POSSESSION_LINEAGE.issubset(lineage)
