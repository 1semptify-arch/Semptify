"""Regression checks for the vault router module-header route examples."""

import ast
from pathlib import Path

import pytest

ROUTER_PATH = Path(__file__).resolve().parents[1] / "app" / "modules" / "vault" / "router.py"


@pytest.fixture(autouse=True)
async def setup_test_database():
    """Shadow the canonical database-creating fixture; these are source checks."""
    yield


def _router_tree() -> ast.Module:
    return ast.parse(ROUTER_PATH.read_text(encoding="utf-8"))


def _route_methods(tree: ast.Module) -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            func = decorator.func
            if not (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "router"
            ):
                continue
            if (
                decorator.args
                and isinstance(decorator.args[0], ast.Constant)
                and isinstance(decorator.args[0].value, str)
            ):
                routes.add((func.attr.upper(), decorator.args[0].value))
    return routes


def test_module_header_examples_are_live_routes():
    tree = _router_tree()
    docstring = ast.get_docstring(tree) or ""
    lines = {" ".join(line.split()) for line in docstring.splitlines()}

    assert "Vault reads: GET /api/vault/ (list tenant's stored documents)" in lines
    assert "Vault fetch: GET /api/vault/{document_id}/download (retrieve a specific document)" in lines
    assert "/api/vault/documents" not in docstring
    assert "/api/vault/download/{id}" not in docstring


def test_module_header_example_routes_exist_in_router():
    routes = _route_methods(_router_tree())

    assert ("GET", "/") in routes
    assert ("GET", "/{document_id}/download") in routes
    assert ("GET", "/documents") not in routes
    assert ("GET", "/download/{id}") not in routes
