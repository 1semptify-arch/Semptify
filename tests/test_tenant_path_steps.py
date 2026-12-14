"""Lane-one PR-B: tenant home path-step projection tests.

Pure-function tests for build_tenant_path_steps — no app boot required.
Spec requirements (attack-and-plan 2026-12-10):
  - one unreviewed document -> "Check what Semptify read" is "now"
  - an urgent deadline (<= 7 days) still overrides
Plus the regression boundaries: no documents -> no read step at all;
everything reviewed -> read step done and the next incomplete step wins.
"""

from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.services.tenant_path import build_tenant_path_steps


def _steps(**kw):
    defaults = {
        "vault_connected": True,
        "document_count": 0,
        "journal_count": 0,
        "next_deadline": None,
        "unreviewed_vault_id": None,
    }
    defaults.update(kw)
    return build_tenant_path_steps(**defaults)


def _now_step(steps):
    now = [s for s in steps if s["state"] == "now"]
    assert len(now) == 1, f"exactly one 'now' step expected, got {len(now)}"
    return now[0]


class TestReadStep:
    def test_one_unreviewed_document_makes_read_step_now(self):
        steps = _steps(document_count=1, unreviewed_vault_id="doc_abc123")
        now = _now_step(steps)
        assert now["label"] == "Check what Semptify read"
        assert now["href"] == "/dc/read/doc_abc123"
        assert now["cta"] == "Check the read"

    def test_urgent_deadline_still_overrides_read_step(self):
        steps = _steps(
            document_count=1,
            unreviewed_vault_id="doc_abc123",
            next_deadline={"title": "Answer due", "date": "Dec 18", "days_remaining": 3},
        )
        now = _now_step(steps)
        assert "deadline" in now["label"].lower()
        assert now["cta"] == "Get help now"
        # the read step is still in the path, just not 'now'
        read = [s for s in steps if "Semptify read" in s["label"]]
        assert len(read) == 1
        assert read[0]["state"] == "later"

    def test_no_documents_no_read_step(self):
        steps = _steps(document_count=0, unreviewed_vault_id=None)
        assert not any("Semptify read" in s["label"] for s in steps)

    def test_reviewed_documents_read_step_done(self):
        steps = _steps(document_count=2, unreviewed_vault_id=None)
        read = [s for s in steps if "Semptify read" in s["label"]]
        assert len(read) == 1
        assert read[0]["state"] == "done"
        assert read[0]["label"] == "You checked what Semptify read"
        # next incomplete concrete step (journal) becomes 'now'
        now = _now_step(steps)
        assert now["label"] == "Record what happened"

    def test_read_step_sits_after_document_before_journal(self):
        steps = _steps(document_count=1, unreviewed_vault_id="doc_x")
        labels = [s["label"] for s in steps]
        assert labels.index("Your documents are saved") < labels.index("Check what Semptify read")
        assert labels.index("Check what Semptify read") < labels.index("Record what happened")


class TestRegressionBoundaries:
    def test_empty_state_first_step_is_connect_storage(self):
        steps = _steps(vault_connected=False)
        now = _now_step(steps)
        assert now["label"] == "Connect your storage"

    def test_connect_storage_step_uses_canonical_reconnect_with_return_context(self):
        steps = _steps(vault_connected=False)
        now = _now_step(steps)
        parsed = urlparse(now["href"])
        assert parsed.path == "/storage/reconnect"
        assert parse_qs(parsed.query)["return_to"] == ["/tenant/start"]
        assert now["href"] != "/storage/providers"

    def test_tenant_home_direct_connect_link_uses_canonical_reconnect(self):
        template = Path("app/templates/pages/tenant_home_next.html").read_text(encoding="utf-8")
        connect_line = next(line for line in template.splitlines() if "Connect your storage</a>" in line)
        assert 'href="/storage/providers"' not in connect_line
        assert "navigation.get_reconnect_flow()" in connect_line
        assert "return_to=" in connect_line
        assert "navigation.get_role_home('tenant')" in connect_line

    def test_all_done_steady_state_never_dead_ends(self):
        steps = _steps(document_count=1, journal_count=3, unreviewed_vault_id=None)
        now = _now_step(steps)
        # everything concrete done -> a reference/keep-current step carries 'now'
        assert now["state"] == "now"

    def test_deadline_over_7_days_does_not_override(self):
        steps = _steps(
            document_count=1,
            journal_count=1,
            unreviewed_vault_id=None,
            next_deadline={"title": "Far off", "date": "Jan 20", "days_remaining": 30},
        )
        now = _now_step(steps)
        assert "deadline" not in now["label"].lower()

    def test_exactly_one_now_in_all_shapes(self):
        for kwargs in (
            {"vault_connected": False},
            {"document_count": 1, "unreviewed_vault_id": "doc_1"},
            {"document_count": 1, "journal_count": 2, "unreviewed_vault_id": None},
            {
                "document_count": 5,
                "unreviewed_vault_id": "doc_9",
                "next_deadline": {"title": "x", "date": "y", "days_remaining": 0},
            },
        ):
            steps = _steps(**kwargs)
            assert len([s for s in steps if s["state"] == "now"]) == 1
