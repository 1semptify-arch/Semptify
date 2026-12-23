"""Regression tests for guardrail-engine BUILD_STATE ledger insertion."""

import tools.guardrail_engine as guardrail_engine
from tools.guardrail_engine import CheckResult, EngineReport


def _report(started_at: str, check_name: str = "example_check", summary: str = "passed", passed: bool = True) -> EngineReport:
    return EngineReport(
        results=[CheckResult(name=check_name, passed=passed, summary=summary)],
        started_at=started_at,
        duration_seconds=0.01,
    )


def _append_report(tmp_path, monkeypatch, existing_text: str, report: EngineReport) -> str:
    build_state = tmp_path / "BUILD_STATE.md"
    build_state.write_bytes(existing_text.encode("utf-8"))
    monkeypatch.setattr(guardrail_engine, "BUILD_STATE_PATH", build_state)

    guardrail_engine.append_to_build_state(report)
    return build_state.read_bytes().decode("utf-8")


def test_inserts_before_first_session_when_file_has_no_header(tmp_path, monkeypatch):
    """A prior session heading is ledger content, not a file header to insert under."""
    prior_session = "## Session — 2026-12-12 — Prior work\n\n**Done:** existing session content.\n"

    text = _append_report(
        tmp_path,
        monkeypatch,
        prior_session,
        _report("2026-12-13T12:00:00+00:00"),
    )

    assert text.startswith("### Guardrail Engine Run — 2026-12-13T12:00:00+00:00")
    assert "\r" not in text
    assert text.index("### Guardrail Engine Run —") < text.index("## Session — 2026-12-12 — Prior work")
    assert "\n\n## Session — 2026-12-12 — Prior work" in text
    assert "**Done:** existing session content." in text


def test_preserves_multiline_preamble_before_first_session(tmp_path, monkeypatch):
    existing = (
        "# BUILD_STATE.md — Semptify Live Deployment State\n"
        "\n"
        "# Update this file at the end of every session using /ship\n"
        "\n"
        "## Session — 2026-12-12 — Prior work\n"
        "\n"
        "**Done:** existing session content.\n"
    )

    text = _append_report(
        tmp_path,
        monkeypatch,
        existing,
        _report("2026-12-13T12:00:00+00:00"),
    )

    assert text.startswith("# BUILD_STATE.md — Semptify Live Deployment State")
    assert text.index("# Update this file") < text.index("### Guardrail Engine Run —")
    assert text.index("### Guardrail Engine Run —") < text.index("## Session — 2026-12-12 — Prior work")


def test_repeat_of_same_report_is_idempotent_at_ledger_boundary(tmp_path, monkeypatch):
    report = _report("2026-12-13T12:00:00+00:00")
    existing = "## Session — 2026-12-12 — Prior work\n\n**Done:** existing session content.\n"

    first = _append_report(tmp_path, monkeypatch, existing, report)
    build_state = tmp_path / "BUILD_STATE.md"
    guardrail_engine.append_to_build_state(report)
    second = build_state.read_text(encoding="utf-8")

    assert second == first
    assert second.count("### Guardrail Engine Run —") == 1


def test_failed_report_retry_is_idempotent(tmp_path, monkeypatch):
    report = _report("2026-12-13T12:00:00+00:00", summary="failed", passed=False)
    existing = "## Session — 2026-12-12 — Prior work\n\n**Done:** existing session content.\n"

    first = _append_report(tmp_path, monkeypatch, existing, report)
    guardrail_engine.append_to_build_state(report)
    second = (tmp_path / "BUILD_STATE.md").read_text(encoding="utf-8")

    assert "One or more checks failed — see console output." in first
    assert second == first
    assert second.count("### Guardrail Engine Run —") == 1


def test_idempotency_when_top_run_is_followed_by_separator(tmp_path, monkeypatch):
    report = _report("2026-12-13T12:00:00+00:00")
    existing = (
        guardrail_engine.format_build_state_entry(report).strip("\n")
        + "\n\n---\n\n## Session — 2026-12-12 — Prior work\n\n**Done:** existing session content.\n"
    )

    text = _append_report(tmp_path, monkeypatch, existing, report)

    assert text == existing
    assert text.count("### Guardrail Engine Run —") == 1


def test_idempotency_ignores_legacy_preamble_after_top_run(tmp_path, monkeypatch):
    report = _report("2026-12-13T12:00:00+00:00")
    existing = (
        "# BUILD_STATE.md — Semptify Live Deployment State\n\n"
        + guardrail_engine.format_build_state_entry(report).strip("\n")
        + "\n\n**Legacy notebook line that is not part of the run.**\n"
        + "# Update this file at the end of every session using /ship\n\n"
        + "## Session — 2026-12-12 — Prior work\n\n**Done:** existing session content.\n"
    )

    text = _append_report(tmp_path, monkeypatch, existing, report)

    assert text == existing
    assert text.count("### Guardrail Engine Run —") == 1


def test_newer_report_inserts_before_prior_guardrail_run(tmp_path, monkeypatch):
    existing = "## Session — 2026-12-12 — Prior work\n\n**Done:** existing session content.\n"
    first = _append_report(
        tmp_path,
        monkeypatch,
        existing,
        _report("2026-12-13T12:00:00+00:00", check_name="first_check", summary="first result"),
    )

    guardrail_engine.append_to_build_state(
        _report("2026-12-13T12:05:00+00:00", check_name="second_check", summary="second result")
    )
    second = (tmp_path / "BUILD_STATE.md").read_text(encoding="utf-8")

    assert first.count("### Guardrail Engine Run —") == 1
    assert second.count("### Guardrail Engine Run —") == 2
    assert second.index("2026-12-13T12:05:00+00:00") < second.index("2026-12-13T12:00:00+00:00")
    assert second.index("2026-12-13T12:00:00+00:00") < second.index("## Session — 2026-12-12 — Prior work")


def test_file_without_ledger_entries_is_treated_as_preamble(tmp_path, monkeypatch):
    existing = "# BUILD_STATE.md\n\nNo session entries have been written yet.\n"

    text = _append_report(
        tmp_path,
        monkeypatch,
        existing,
        _report("2026-12-13T12:00:00+00:00"),
    )

    assert text.startswith("# BUILD_STATE.md\n\nNo session entries have been written yet.")
    assert text.index("No session entries have been written yet.") < text.index("### Guardrail Engine Run —")
