"""Tests for app.core.module_contracts — Function-group contract registry."""

import pytest
from pydantic import ValidationError

from app.core.module_contracts import (
    ContractStage,
    FunctionGroupContract,
    ModuleContractRegistry,
    contract_registry,
    register_function_group,
)


# ---------------------------------------------------------------------------
# FunctionGroupContract dataclass
# ---------------------------------------------------------------------------
class TestFunctionGroupContract:
    def test_creation(self):
        c = FunctionGroupContract(
            module="vault",
            group_name="upload",
            title="Upload",
            description="Handles uploads",
            inputs=("file",),
            outputs=("result",),
            dependencies=(),
        )
        assert c.module == "vault"
        assert c.deterministic is True

    def test_frozen(self):
        c = FunctionGroupContract(
            module="m",
            group_name="g",
            title="T",
            description="D",
            inputs=(),
            outputs=("o",),
            dependencies=(),
        )
        with pytest.raises(AttributeError):
            c.module = "other"

    def test_to_dict(self):
        c = FunctionGroupContract(
            module="vault",
            group_name="upload",
            title="Upload",
            description="Handles uploads",
            inputs=("file", "meta"),
            outputs=("result",),
            dependencies=("storage",),
            deterministic=False,
        )
        d = c.to_dict()
        assert d["module"] == "vault"
        assert d["group_name"] == "upload"
        assert d["inputs"] == ["file", "meta"]
        assert d["outputs"] == ["result"]
        assert d["dependencies"] == ["storage"]
        assert d["deterministic"] is False


# ---------------------------------------------------------------------------
# ModuleContractRegistry
# ---------------------------------------------------------------------------
class TestModuleContractRegistry:
    def _make_contract(self, module="mod", group="grp", outputs=("out",)):
        return FunctionGroupContract(
            module=module,
            group_name=group,
            title="T",
            description="D",
            inputs=("in",),
            outputs=outputs,
            dependencies=(),
        )

    def test_register_and_get(self):
        reg = ModuleContractRegistry()
        c = self._make_contract()
        reg.register(c)
        assert reg.get("mod", "grp") is c

    def test_get_case_insensitive(self):
        reg = ModuleContractRegistry()
        c = self._make_contract(module="Vault", group="Upload")
        reg.register(c)
        assert reg.get("vault", "upload") is c
        assert reg.get("VAULT", "UPLOAD") is c

    def test_get_strips_whitespace(self):
        reg = ModuleContractRegistry()
        c = self._make_contract(module=" mod ", group=" grp ")
        reg.register(c)
        assert reg.get("mod", "grp") is c

    def test_get_returns_none_for_missing(self):
        reg = ModuleContractRegistry()
        assert reg.get("x", "y") is None

    def test_list_contracts(self):
        reg = ModuleContractRegistry()
        c1 = self._make_contract(module="a", group="g1")
        c2 = self._make_contract(module="b", group="g2")
        reg.register(c1)
        reg.register(c2)
        listed = reg.list_contracts()
        assert len(listed) == 2
        assert c1 in listed
        assert c2 in listed

    def test_overwrite_same_key(self):
        reg = ModuleContractRegistry()
        c1 = self._make_contract(module="m", group="g")
        c2 = self._make_contract(module="m", group="g")
        reg.register(c1)
        reg.register(c2)
        assert reg.list_contracts() == [c2]

    def test_validate_pass(self):
        reg = ModuleContractRegistry()
        reg.register(self._make_contract())
        result = reg.validate()
        assert result["status"] == "pass"
        assert result["summary"]["total_contracts"] == 1
        assert result["summary"]["violations"] == 0

    def test_validate_empty_module(self):
        reg = ModuleContractRegistry()
        c = FunctionGroupContract(
            module="  ",
            group_name="g",
            title="T",
            description="D",
            inputs=(),
            outputs=("o",),
            dependencies=(),
        )
        reg.register(c)
        result = reg.validate()
        assert result["status"] == "fail"
        assert any("module must be non-empty" in v["reason"] for v in result["violations"])

    def test_validate_empty_group_name(self):
        reg = ModuleContractRegistry()
        c = FunctionGroupContract(
            module="m",
            group_name="  ",
            title="T",
            description="D",
            inputs=(),
            outputs=("o",),
            dependencies=(),
        )
        reg.register(c)
        result = reg.validate()
        assert result["status"] == "fail"
        assert any("group_name must be non-empty" in v["reason"] for v in result["violations"])

    def test_validate_no_outputs(self):
        reg = ModuleContractRegistry()
        c = FunctionGroupContract(
            module="m",
            group_name="g",
            title="T",
            description="D",
            inputs=(),
            outputs=(),
            dependencies=(),
        )
        reg.register(c)
        result = reg.validate()
        assert result["status"] == "fail"
        assert any("outputs must define at least one key" in v["reason"] for v in result["violations"])


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------
class TestModuleLevelHelpers:
    def test_register_function_group(self):
        c = FunctionGroupContract(
            module="test_helper_mod",
            group_name="test_helper_grp",
            title="T",
            description="D",
            inputs=(),
            outputs=("o",),
            dependencies=(),
        )
        returned = register_function_group(c)
        assert returned is c
        assert contract_registry.get("test_helper_mod", "test_helper_grp") is c


# ---------------------------------------------------------------------------
# ContractStage grammar fields (sentence = step)
# ---------------------------------------------------------------------------
class TestContractStageGrammar:
    def test_grammar_defaults_empty(self):
        s = ContractStage(id="a", label="A", action="Go")
        assert s.subject == ""
        assert s.verb == ""
        assert s.object == ""
        assert s.next_condition == ""
        assert s.ui_component == ""

    def test_grammar_round_trips_to_dict(self):
        c = FunctionGroupContract(
            module="intake",
            group_name="intake_upload_auto",
            title="T",
            description="D",
            inputs=("file",),
            outputs=("doc_id",),
            dependencies=(),
            stages=(
                ContractStage(
                    id="upload_file",
                    label="Choose a document",
                    action="Add document",
                    requires=("file",),
                    subject="user",
                    verb="upload",
                    object="a document",
                    next_condition="file_selected == true",
                    ui_component="pages/intake_upload_guide.html",
                ),
            ),
        )
        stage = c.to_dict()["stages"][0]
        assert stage["subject"] == "user"
        assert stage["verb"] == "upload"
        assert stage["object"] == "a document"
        assert stage["next_condition"] == "file_selected == true"
        assert stage["ui_component"] == "pages/intake_upload_guide.html"


# ---------------------------------------------------------------------------
# ModuleContract flow (module_contract.json schema)
# ---------------------------------------------------------------------------
class TestModuleContractFlow:
    def _base(self):
        return {
            "module_name": "M",
            "layout": "L",
            "output_type": "other",
            "output_how": "h",
            "output_where": "w",
            "output_why": "y",
            "process_description": "p",
            "process_context": "c",
        }

    def test_flow_optional(self):
        from app.core.module_contract import ModuleContract

        c = ModuleContract.model_validate(self._base())
        assert c.flow == []

    def test_flow_steps_validate(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        data["flow"] = [
            {
                "step": 1,
                "id": "upload_file",
                "subject": "user",
                "verb": "upload",
                "object": "a document",
                "ui_component": "pages/intake_upload_guide.html",
                "next_condition": "file_selected == true",
                "group_name": "intake_upload_auto",
            }
        ]
        c = ModuleContract.model_validate(data)
        assert c.flow[0].subject == "user"
        assert c.flow[0].next_condition == "file_selected == true"

    def test_flow_step_requires_full_sentence(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        data["flow"] = [{"step": 1, "id": "x", "subject": "user", "verb": "", "object": "o"}]
        with pytest.raises(
            ValidationError,
            match=r"flow\.0\.verb\s+String should have at least 1 character",
        ):
            ModuleContract.model_validate(data)


# ---------------------------------------------------------------------------
# minimum_surface (Zen structural declaration)
# ---------------------------------------------------------------------------
class TestMinimumSurface:
    def _base(self):
        return {
            "module_name": "M",
            "layout": "L",
            "output_type": "other",
            "output_how": "h",
            "output_where": "w",
            "output_why": "y",
            "process_description": "p",
            "process_context": "c",
        }

    def _surface(self):
        return {
            "goal": "Serve the one thing this module exists for.",
            "pages": ["/m"],
            "endpoints": ["/api/m"],
            "nav": ["Menu item"],
            "extras": [
                {
                    "name": "/api/m/legacy",
                    "kind": "endpoint",
                    "justification": "Existing callers still hit the legacy path.",
                }
            ],
        }

    def test_optional_absent(self):
        from app.core.module_contract import ModuleContract

        c = ModuleContract.model_validate(self._base())
        assert c.minimum_surface is None

    def test_valid_declaration(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        data["minimum_surface"] = self._surface()
        c = ModuleContract.model_validate(data)
        ms = c.minimum_surface
        assert ms is not None
        assert ms.goal.startswith("Serve")
        assert ms.surface_total() == 3
        assert ms.extras[0].kind == "endpoint"

    def test_requires_goal(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        surface = self._surface()
        del surface["goal"]
        data["minimum_surface"] = surface
        with pytest.raises(
            ValidationError,
            match=r"minimum_surface\.goal\s+Field required",
        ):
            ModuleContract.model_validate(data)

    def test_empty_surface_rejected(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        surface = self._surface()
        surface["pages"] = []
        surface["endpoints"] = []
        surface["nav"] = []
        data["minimum_surface"] = surface
        with pytest.raises(Exception, match="shortfall"):
            ModuleContract.model_validate(data)

    def test_extra_requires_justification(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        surface = self._surface()
        del surface["extras"][0]["justification"]
        data["minimum_surface"] = surface
        with pytest.raises(
            ValidationError,
            match=r"minimum_surface\.extras\.0\.justification\s+Field required",
        ):
            ModuleContract.model_validate(data)

    def test_extra_kind_enum(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        surface = self._surface()
        surface["extras"][0]["kind"] = "widget"
        data["minimum_surface"] = surface
        with pytest.raises(Exception, match="approved set"):
            ModuleContract.model_validate(data)

    def test_extra_duplicating_minimum_rejected(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        surface = self._surface()
        surface["extras"][0]["name"] = "/api/m"
        data["minimum_surface"] = surface
        with pytest.raises(Exception, match="duplicate declared minimum"):
            ModuleContract.model_validate(data)


# ---------------------------------------------------------------------------
# derivation_freeze schema (task-25d3a341)
# ---------------------------------------------------------------------------
class TestDerivationFreeze:
    def _base(self):
        return {
            "module_name": "M",
            "layout": "L",
            "output_type": "other",
            "output_how": "h",
            "output_where": "w",
            "output_why": "y",
            "process_description": "p",
            "process_context": "c",
        }

    def test_optional_absent(self):
        from app.core.module_contract import ModuleContract

        c = ModuleContract.model_validate(self._base())
        assert c.derivation_freeze is None

    def test_valid_freeze_accepted(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        data["derivation_freeze"] = {
            "layout": "Hand-authored page documentation; derivation would destroy it.",
            "inputs": "Conceptual module-level inputs documented instead of FGC parameters.",
        }
        c = ModuleContract.model_validate(data)
        assert c.derivation_freeze["layout"].startswith("Hand-authored")

    def test_unknown_field_rejected(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        data["derivation_freeze"] = {"output_why": "not a derivable field"}
        with pytest.raises(Exception, match="derivable fields"):
            ModuleContract.model_validate(data)

    def test_empty_reason_rejected(self):
        from app.core.module_contract import ModuleContract

        data = self._base()
        data["derivation_freeze"] = {"layout": "   "}
        with pytest.raises(Exception, match="non-empty reason"):
            ModuleContract.model_validate(data)


# ---------------------------------------------------------------------------
# Canonical vault-root contract copy
# ---------------------------------------------------------------------------
class TestVaultInitContractDescription:
    def test_vault_init_names_no_leading_dot_root_and_derived_record_matches(self):
        import importlib.util
        import json
        import sys
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[1]
        register_path = repo_root / "app" / "modules" / "vault" / "register.py"
        spec = importlib.util.spec_from_file_location("vault_register_under_test", register_path)
        assert spec is not None and spec.loader is not None
        register_module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = register_module
        spec.loader.exec_module(register_module)

        contract = contract_registry.get("vault", "vault_init")
        assert contract is not None
        assert ".Semptify5.0" not in contract.description
        assert "Semptify5.0/ root" in contract.description

        contract_path = repo_root / "app" / "modules" / "vault" / "module_contract.json"
        data = json.loads(contract_path.read_text(encoding="utf-8"))
        assert contract.description in data["process_description"]
        assert ".Semptify5.0/ root" not in data["process_description"]
