"""Alembic must resolve to exactly one head.

app/main.py Stage-3 auto-migration runs ``alembic upgrade head`` on Render.
When sibling migration branches land without a merge revision, ``head`` is
ambiguous, the command raises "Multiple head revisions are present", lifespan
startup fails, and uvicorn exits 3 — the deploy fails (dep-dcg5p0utlv9c73cuc7r0,
2026-12-14; earlier exit-3 deploys dep-daju6q0jo6nc73fa859g /
dep-dajucd95efls73acoplg are noted in app/main.py).

Fix when this fails: ``alembic merge heads -m "<why>"`` and commit the new
revision file — do not rewrite the sibling migrations.
"""

from alembic.config import Config
from alembic.script import ScriptDirectory


def test_single_alembic_head() -> None:
    cfg = Config("alembic.ini")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, (
        f"Multiple alembic heads: {sorted(heads)}. "
        "Run `alembic merge heads` and commit the merge revision — "
        "`alembic upgrade head` fails on Render when heads are ambiguous."
    )
