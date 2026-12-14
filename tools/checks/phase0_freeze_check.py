"""phase0_freeze_check.py — ratchet for the Phase 0 privacy/architecture freeze."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
for path in (str(TOOLS_DIR), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from guardrail_engine import CheckResult  # noqa: E402

_POSITRONIC_MESH_IMPORT_ALLOWLIST = {
    "app/modules/location/service.py",
    "app/modules/module_hub/router.py",
    "app/modules/positronic_mesh/router.py",
    "app/sdk/module_sdk.py",
    "app/services/location_service.py",
    "app/services/module_actions.py",
    "app/services/ui_composer.py",
}

_MESH_NETWORK_IMPORT_ALLOWLIST = {
    "app/modules/mesh_network/router.py",
    "app/services/mesh_handlers.py",
}

_STATIC_DOCUMENT_ADDED_FORBIDDEN_KEYS = {
    "filename",
    "original_filename",
    "storage_path",
    "sha256_hash",
}

_READY_FOR_EVENT_BASELINE = {
    "DOCUMENT_READY_FOR_BRIEFCASE",
    "DOCUMENT_READY_FOR_FORMS",
    "DOCUMENT_READY_FOR_COURT_PACKET",
}

_IMPERATIVE_EVENT_TOKENS = {
    "TRIGGER",
    "START",
    "STOP",
    "RUN",
    "EXECUTE",
    "INVOKE",
    "PROCESS",
    "GENERATE",
    "CREATE",
    "UPDATE",
    "DELETE",
}

_ORM_WRITE_METHODS = {"add", "add_all", "commit", "execute", "flush", "merge", "delete", "rollback"}


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.Module) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def _check_mesh_imports(repo_root: Path) -> list[str]:
    failures: list[str] = []
    for path in (repo_root / "app").rglob("*.py"):
        rel = path.relative_to(repo_root).as_posix()
        if "__pycache__" in rel:
            continue
        try:
            imports = _imported_modules(_parse(path))
        except SyntaxError as exc:
            failures.append(f"{rel}: cannot parse while checking mesh imports: {exc}")
            continue
        if "app.core.positronic_mesh" in imports and rel not in _POSITRONIC_MESH_IMPORT_ALLOWLIST:
            failures.append(f"{rel}: new app.core.positronic_mesh importer is outside the freeze allowlist")
        if "app.core.mesh_network" in imports and rel not in _MESH_NETWORK_IMPORT_ALLOWLIST:
            failures.append(f"{rel}: new app.core.mesh_network importer is outside the freeze allowlist")
    return failures


def _check_telemetry_trigger_removed(repo_root: Path) -> list[str]:
    failures: list[str] = []

    mesh_path = repo_root / "app" / "core" / "positronic_mesh.py"
    mesh_tree = _parse(mesh_path)
    mesh_names = {
        node.name
        for node in ast.walk(mesh_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    mesh_assignments = {
        target.id
        for node in ast.walk(mesh_tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in ([node.target] if isinstance(node, ast.AnnAssign) else node.targets)
        if isinstance(target, ast.Name)
    }
    forbidden_mesh_names = {"mesh_trigger_workflow", "trigger_workflow_from_telemetry"}
    found = (mesh_names | mesh_assignments) & (forbidden_mesh_names | {"TELEMETRY_WORKFLOW_TRIGGERS"})
    if found:
        failures.append(f"app/core/positronic_mesh.py: telemetry trigger symbols remain: {sorted(found)}")

    telemetry_path = repo_root / "app" / "core" / "telemetry_hooks.py"
    telemetry_tree = _parse(telemetry_path)
    telemetry_imports = _imported_modules(telemetry_tree)
    if "app.core.positronic_mesh" in telemetry_imports:
        failures.append("app/core/telemetry_hooks.py: positronic_mesh import remains")
    telemetry_functions = {
        node.name for node in ast.walk(telemetry_tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if "mesh_handler" in telemetry_functions:
        failures.append("app/core/telemetry_hooks.py: mesh_handler remains")

    return failures


def _check_document_added_payloads(repo_root: Path) -> list[str]:
    failures: list[str] = []
    for path in (repo_root / "app").rglob("*.py"):
        rel = path.relative_to(repo_root).as_posix()
        if "__pycache__" in rel:
            continue
        try:
            tree = _parse(path)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or len(node.args) < 2 or not isinstance(node.args[1], ast.Dict):
                continue
            try:
                event_type_text = ast.unparse(node.args[0])
            except Exception:
                continue
            if "DOCUMENT_ADDED" not in event_type_text:
                continue
            keys = {key.value for key in node.args[1].keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
            bad = keys & _STATIC_DOCUMENT_ADDED_FORBIDDEN_KEYS
            if bad:
                failures.append(f"{rel}:{node.lineno}: DOCUMENT_ADDED payload carries forbidden keys {sorted(bad)}")
    return failures


def _check_event_type_ratchet(repo_root: Path) -> list[str]:
    tree = _parse(repo_root / "app" / "core" / "event_bus.py")
    event_type_class = next(
        (node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "EventType"),
        None,
    )
    if event_type_class is None:
        return ["app/core/event_bus.py: EventType class not found"]

    failures: list[str] = []
    for node in event_type_class.body:
        if not isinstance(node, ast.Assign) or not node.targets or not isinstance(node.targets[0], ast.Name):
            continue
        name = node.targets[0].id
        if "READY_FOR" in name and name not in _READY_FOR_EVENT_BASELINE:
            failures.append(f"EventType.{name}: new ready_for imperative event type is frozen")
        tokens = set(name.split("_"))
        imperative = tokens & _IMPERATIVE_EVENT_TOKENS
        if imperative:
            failures.append(f"EventType.{name}: imperative token(s) {sorted(imperative)} are frozen; use factual past-tense receipts")
    return failures


def _check_event_subscribers_orm(repo_root: Path) -> list[str]:
    tree = _parse(repo_root / "app" / "core" / "event_subscribers.py")
    failures: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _ORM_WRITE_METHODS:
            failures.append(f"app/core/event_subscribers.py:{node.lineno}: direct ORM write method .{node.attr}() is frozen")
    return failures


def _check_runtime_profiles() -> list[str]:
    from app.core.runtime_profile import _PROFILES

    failures: list[str] = []
    for name in ("render_mvp", "render_balanced"):
        profile = _PROFILES[name]
        for flag in ("positronic_brain", "mesh_network", "telemetry_hooks"):
            if getattr(profile, flag) is not False:
                failures.append(f"runtime profile {name}: {flag} must be False")
    return failures


def _check_event_bus_behavior() -> list[str]:
    from app.core.event_bus import EventBus, EventType

    bus = object.__new__(EventBus)
    bus._subscribers = {}
    bus._async_subscribers = {}
    bus._websocket_connections = {}
    bus._event_history = []
    bus._max_history = 1000
    bus._background_tasks = set()

    async def probe():
        return await bus.publish(
            EventType.DOCUMENT_ADDED,
            {
                "document_id": "doc_guard",
                "document_type": "lease",
                "status": "classified",
                "filename": "guardrail-secret.pdf",
                "content": "guardrail-secret-content",
                "summary": "guardrail-secret-summary",
            },
            user_id="GUguard000",
        )

    event = asyncio.run(probe())
    serialized_live = json.dumps(event.to_dict(), default=str)
    history = bus.get_history(user_id="GUguard000")

    failures: list[str] = []
    if "guardrail-secret" in serialized_live:
        failures.append("EventBus live payload retained sensitive event data")
    if len(history) != 1:
        failures.append("EventBus did not retain exactly one receipt history row")
    else:
        expected = {"document_id": "doc_guard", "document_type": "lease", "status": "classified"}
        if history[0].data != expected:
            failures.append(f"EventBus history is not ID/type/status receipt-only: {history[0].data!r}")
    return failures


def _check_telemetry_behavior() -> list[str]:
    from app.core.telemetry_hooks import TelemetryEmitter

    with patch.dict(os.environ, {"LOAD_PROFILE": "render_mvp"}):
        emitter = TelemetryEmitter()
        event = emitter.emit("vault_upload_complete", "vault", "GUguard000", {"filename": "guardrail-secret.pdf"})
    if event is not None or emitter.get_buffer_stats()["buffered"] != 0:
        return ["render_mvp telemetry emit() recorded or returned an event"]
    return []


def run(repo_root: Path) -> CheckResult:
    failures: list[str] = []
    failures.extend(_check_mesh_imports(repo_root))
    failures.extend(_check_telemetry_trigger_removed(repo_root))
    failures.extend(_check_document_added_payloads(repo_root))
    failures.extend(_check_event_type_ratchet(repo_root))
    failures.extend(_check_event_subscribers_orm(repo_root))
    failures.extend(_check_runtime_profiles())
    failures.extend(_check_event_bus_behavior())
    failures.extend(_check_telemetry_behavior())

    if failures:
        return CheckResult(
            name="phase0_freeze_check",
            passed=False,
            summary=f"{len(failures)} Phase 0 freeze violation(s).",
            details="\n".join(failures),
        )

    return CheckResult(
        name="phase0_freeze_check",
        passed=True,
        summary="Production control-plane freeze and event receipt hygiene ratchets hold.",
    )
