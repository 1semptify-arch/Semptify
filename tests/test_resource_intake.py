"""Tests for the Resource Intake & Integrity Engine provenance contract."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.modules.resource_intake import (
    AI_ASSISTED_LABEL,
    HUMAN_AUTHORED_LABEL,
    RESOURCE_POOL_SCHEMA_VERSION,
    ResourceCandidate,
    ResourceIntakeEngine,
)


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global app-database fixture; these are pure schema/file tests."""
    yield


REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))


def _candidate_kwargs(**overrides):
    data = {
        "source": "https://example.test/source",
        "source_type": "government_source",
        "fact_check_status": "Verified",
        "fact_check_method": "Human review against the original source",
        "fact_check_date": "2026-12-11",
        "purpose_tag": "strength",
        "ai_assisted": False,
        "approval_status": "Pending",
    }
    data.update(overrides)
    return data


def _pool_item(**overrides):
    item = _candidate_kwargs(
        fact_check_status="Verified",
        approval_status="Approved",
        approved_by="Brad",
        released_at="2026-12-11T00:00:00Z",
    )
    item["provenance_label"] = HUMAN_AUTHORED_LABEL
    item.update(overrides)
    if "ai_assisted" in overrides and "provenance_label" not in overrides:
        item["provenance_label"] = AI_ASSISTED_LABEL if overrides["ai_assisted"] else HUMAN_AUTHORED_LABEL
    return item


def _write_pool(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": RESOURCE_POOL_SCHEMA_VERSION,
                "generated_at": "2026-12-11T00:00:00Z",
                "items": items,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _load_resource_intake_check():
    spec = importlib.util.spec_from_file_location(
        "resource_intake_check",
        str(TOOLS_DIR / "checks" / "resource_intake_check.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestResourceIntakeContracts:
    def test_operator_flow_contract_covers_intake_approval_and_release(self):
        import app.modules.resource_intake.register  # noqa: F401 — triggers registration
        import tools.derive_module_contracts as derive_tool
        from app.core.module_contracts import contract_registry

        operator = contract_registry.get("resource_intake", "operator_intake_flow")
        validate = contract_registry.get("resource_intake", "validate_pool")

        assert operator is not None
        assert validate is not None
        assert operator.inputs == ("candidate", "approved_by", "pool_path?")
        assert validate.inputs == ("pool_path?",)
        assert {"approved_resource", "resource_pool", "provenance_label"}.issubset(operator.outputs)
        for method in (
            "ingest",
            "tag",
            "fact_check",
            "route_for_approval",
            "approve",
            "reject",
            "release",
        ):
            assert f"{method}()" in operator.description

        description = derive_tool.derive_process_description([operator, validate])
        assert "operator-facing Part 3 intake flow" in description
        assert "human approval" in description
        assert "compiled Composer pool" in description
        assert "build-time gate" in description
        assert description.index("operator-facing Part 3 intake flow") < description.index("build-time gate")


class TestResourceProvenanceSchema:
    def test_ai_assisted_is_required(self):
        data = _candidate_kwargs()
        del data["ai_assisted"]

        with pytest.raises(ValidationError, match="ai_assisted"):
            ResourceCandidate(**data)

    def test_ai_assisted_must_be_a_real_boolean(self):
        with pytest.raises(ValidationError):
            ResourceCandidate(**_candidate_kwargs(ai_assisted="false"))

    def test_provenance_label_is_derived_from_ai_assisted(self):
        ai_candidate = ResourceCandidate(**_candidate_kwargs(ai_assisted=True))
        human_candidate = ResourceCandidate(**_candidate_kwargs(ai_assisted=False))

        assert ai_candidate.provenance_label == AI_ASSISTED_LABEL
        assert human_candidate.provenance_label == HUMAN_AUTHORED_LABEL

    @pytest.mark.parametrize(
        ("ai_assisted", "wrong_label"),
        [
            (True, HUMAN_AUTHORED_LABEL),
            (False, AI_ASSISTED_LABEL),
        ],
    )
    def test_mismatched_provenance_label_is_rejected(self, ai_assisted, wrong_label):
        with pytest.raises(ValidationError, match="does not match"):
            ResourceCandidate(
                **_candidate_kwargs(
                    ai_assisted=ai_assisted,
                    provenance_label=wrong_label,
                )
            )

    def test_legacy_ai_generated_field_is_rejected(self):
        with pytest.raises(ValidationError):
            ResourceCandidate(**_candidate_kwargs(ai_generated=False))


class TestResourceIntakePipeline:
    def test_ai_assisted_candidate_can_be_human_approved_and_released(self, tmp_path):
        pool_path = tmp_path / "composer_resources.json"
        engine = ResourceIntakeEngine(pool_path=pool_path)
        candidate = ResourceCandidate(
            **_candidate_kwargs(
                source="https://example.test/ai-assisted",
                ai_assisted=True,
            )
        )

        staged = engine.ingest(candidate)
        approved = engine.approve(candidate.source, "Brad")
        pool = engine.release(approved)

        assert staged["ai_assisted"] is True
        assert staged["provenance_label"] == AI_ASSISTED_LABEL
        assert approved.ai_assisted is True
        assert approved.approved_by == "Brad"
        assert pool.items[0].provenance_label == AI_ASSISTED_LABEL

        raw = json.loads(pool_path.read_text(encoding="utf-8"))
        raw_item = raw["items"][0]
        assert raw["version"] == RESOURCE_POOL_SCHEMA_VERSION
        assert raw_item["ai_assisted"] is True
        assert raw_item["provenance_label"] == AI_ASSISTED_LABEL
        assert raw_item["approved_by"] == "Brad"
        assert "ai_generated" not in raw_item


class TestResourcePoolValidation:
    def test_mixed_provenance_pool_passes_with_counts(self, tmp_path):
        pool_path = tmp_path / "composer_resources.json"
        _write_pool(
            pool_path,
            [
                _pool_item(source="https://example.test/human"),
                _pool_item(
                    source="https://example.test/ai",
                    ai_assisted=True,
                ),
            ],
        )

        result = ResourceIntakeEngine(pool_path=pool_path).validate_pool()

        assert result["status"] == "pass"
        assert result["count"] == 2
        assert result["ai_assisted_count"] == 1
        assert result["human_authored_count"] == 1

    def test_missing_ai_assisted_fails_validation(self, tmp_path):
        pool_path = tmp_path / "composer_resources.json"
        item = _pool_item()
        del item["ai_assisted"]
        _write_pool(pool_path, [item])

        result = ResourceIntakeEngine(pool_path=pool_path).validate_pool()

        assert result["status"] == "fail"
        assert any("ai_assisted" in violation and "required" in violation for violation in result["violations"])

    def test_legacy_ai_generated_fails_validation(self, tmp_path):
        pool_path = tmp_path / "composer_resources.json"
        item = _pool_item(ai_generated=False)
        _write_pool(pool_path, [item])

        result = ResourceIntakeEngine(pool_path=pool_path).validate_pool()

        assert result["status"] == "fail"
        assert any("ai_generated" in violation and "not permitted" in violation for violation in result["violations"])

    @pytest.mark.parametrize(
        ("ai_assisted", "wrong_label"),
        [
            (True, HUMAN_AUTHORED_LABEL),
            (False, AI_ASSISTED_LABEL),
        ],
    )
    def test_mismatched_pool_label_fails_in_either_direction(self, tmp_path, ai_assisted, wrong_label):
        pool_path = tmp_path / "composer_resources.json"
        _write_pool(
            pool_path,
            [_pool_item(ai_assisted=ai_assisted, provenance_label=wrong_label)],
        )

        result = ResourceIntakeEngine(pool_path=pool_path).validate_pool()

        assert result["status"] == "fail"
        assert any("does not match ai_assisted" in violation for violation in result["violations"])

    def test_missing_visible_label_fails_validation(self, tmp_path):
        pool_path = tmp_path / "composer_resources.json"
        item = _pool_item()
        del item["provenance_label"]
        _write_pool(pool_path, [item])

        result = ResourceIntakeEngine(pool_path=pool_path).validate_pool()

        assert result["status"] == "fail"
        assert any("provenance_label" in violation and "required" in violation for violation in result["violations"])

    def test_missing_human_approver_fails_validation(self, tmp_path):
        pool_path = tmp_path / "composer_resources.json"
        _write_pool(pool_path, [_pool_item(approved_by=" ")])

        result = ResourceIntakeEngine(pool_path=pool_path).validate_pool()

        assert result["status"] == "fail"
        assert any("approved_by" in violation and "requires a non-empty" in violation for violation in result["violations"])


class TestResourceIntakeGuardrail:
    def test_guardrail_passes_valid_pool_and_reports_provenance(self, tmp_path):
        fake_repo = tmp_path
        pool_path = fake_repo / "app" / "data" / "composer_resources.json"
        _write_pool(pool_path, [_pool_item(ai_assisted=True)])

        result = _load_resource_intake_check().run(fake_repo)

        assert result.passed
        assert "1 AI-assisted" in result.summary
        assert "0 human-authored" in result.summary

    def test_guardrail_fails_missing_or_mismatched_provenance(self, tmp_path):
        fake_repo = tmp_path
        pool_path = fake_repo / "app" / "data" / "composer_resources.json"
        _write_pool(
            pool_path,
            [_pool_item(ai_assisted=True, provenance_label=HUMAN_AUTHORED_LABEL)],
        )

        result = _load_resource_intake_check().run(fake_repo)

        assert not result.passed
        assert "does not match ai_assisted" in result.details
