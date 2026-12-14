"""Focused regression tests for tools/stub_detector.py."""

import importlib.util
import json
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DETECTOR_PATH = REPO_ROOT / "tools" / "stub_detector.py"

spec = importlib.util.spec_from_file_location("stub_detector_under_test", DETECTOR_PATH)
stub_detector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stub_detector)


def scan_source(tmp_path, source: str, name: str = "sample.py"):
    path = tmp_path / name
    path.write_text(textwrap.dedent(source), encoding="utf-8", newline="\n")
    exemptions = []
    findings, _todos = stub_detector.scan_file(path, tmp_path, exemptions=exemptions)
    return findings, exemptions


def test_reasoned_pragma_suppresses_nested_test_double_and_audits_it(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        def test_endpoint():
            # stub-detector: ignore -- dependency-override double forces missing session
            async def no_session(db, user_id):
                return None
        ''',
    )

    assert findings == []
    assert len(exemptions) == 1
    exemption = exemptions[0]
    assert exemption["function"] == "no_session"
    assert exemption["exemption_reason"] == "dependency-override double forces missing session"
    assert exemption["suppressed_reason"] == stub_detector.STUB_REASONS["empty_return"]


def test_bare_pragma_is_invalid_because_it_has_no_audit_reason(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        # stub-detector: ignore
        async def no_session(db, user_id):
            return None
        ''',
    )

    assert exemptions == []
    assert len(findings) == 1
    assert findings[0]["function"] == "no_session"
    assert "invalid stub-detector exemption" in findings[0]["reason"]
    assert "missing or too-short reason" in findings[0]["reason"]


def test_inline_pragma_is_not_magic_and_the_empty_body_is_still_flagged(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        def no_session():  # stub-detector: ignore -- inline comments do not count
            return None
        ''',
    )

    assert exemptions == []
    assert len(findings) == 1
    assert findings[0]["reason"] == stub_detector.STUB_REASONS["empty_return"]


def test_unmarked_bare_return_is_flagged_like_return_none(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        def release_lock():
            return

        def load_rows():
            return None
        ''',
    )

    assert exemptions == []
    assert [f["function"] for f in findings] == ["release_lock", "load_rows"]
    assert all(f["reason"] == stub_detector.STUB_REASONS["empty_return"] for f in findings)


def test_temporary_empty_collection_alias_cannot_bypass_detection(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        def load_rows():
            rows: list[dict] = []
            return rows
        ''',
    )

    assert exemptions == []
    assert len(findings) == 1
    assert findings[0]["function"] == "load_rows"
    assert findings[0]["reason"] == stub_detector.STUB_REASONS["empty_return"]


def test_reasoned_pragma_covers_bare_return_control_fixture(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        class InsecureControlBackend:
            # stub-detector: ignore -- control backend intentionally omits mutex release
            def release(self, user_id, token):
                return
        ''',
    )

    assert findings == []
    assert len(exemptions) == 1
    assert exemptions[0]["function"] == "release"
    assert exemptions[0]["exemption_reason"] == "control backend intentionally omits mutex release"


def test_pragma_does_not_leak_into_the_next_function(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        # stub-detector: ignore -- test double forces the missing-session branch
        def no_session():
            return None

        def accidental_empty():
            return None
        ''',
    )

    assert len(exemptions) == 1
    assert exemptions[0]["function"] == "no_session"
    assert len(findings) == 1
    assert findings[0]["function"] == "accidental_empty"
    assert findings[0]["reason"] == stub_detector.STUB_REASONS["empty_return"]


def test_reasoned_pragma_on_real_logic_is_rejected_as_stale(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        # stub-detector: ignore -- stale exemption left behind after implementation
        def real_logic():
            return {"ok": True}
        ''',
    )

    assert exemptions == []
    assert len(findings) == 1
    assert "exemption is unused" in findings[0]["reason"]


def test_real_placeholders_are_still_findings(tmp_path):
    findings, exemptions = scan_source(
        tmp_path,
        '''
        def unfinished_pass():
            pass

        def unfinished_ellipsis():
            ...

        def unfinished_raise():
            raise NotImplementedError
        ''',
    )

    assert exemptions == []
    assert [f["function"] for f in findings] == [
        "unfinished_pass",
        "unfinished_ellipsis",
        "unfinished_raise",
    ]
    assert [f["reason"] for f in findings] == [
        stub_detector.STUB_REASONS["pass"],
        stub_detector.STUB_REASONS["ellipsis"],
        stub_detector.STUB_REASONS["not_implemented"],
    ]


def test_main_preserves_task_json_shape_and_prints_exemption_audit(tmp_path, monkeypatch, capsys):
    source_path = tmp_path / "exempted.py"
    source_path.write_text(
        textwrap.dedent(
            '''
            # stub-detector: ignore -- dependency-override double forces missing session
            def no_session():
                return None
            '''
        ),
        encoding="utf-8",
        newline="\n",
    )
    out_path = tmp_path / "stub_tasks.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["stub_detector.py", str(tmp_path), "--out", str(out_path)],
    )

    assert stub_detector.main() == 0

    assert json.loads(out_path.read_text(encoding="utf-8")) == []
    output = capsys.readouterr().out
    assert "Found 0 real stub(s)" in output
    assert "Audited 1 intentional exemption(s)" in output
    assert "dependency-override double forces missing session" in output
    assert stub_detector.STUB_REASONS["empty_return"] in output
