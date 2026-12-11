"""Regression tests for litigation intelligence's optional asyncpg dependency."""

import builtins
import importlib.util
import sys
from pathlib import Path

import pytest

STORAGE_LAYER_PATH = Path(__file__).parents[1] / "app" / "modules" / "litigation_intelligence" / "storage_layer.py"


def _load_storage_layer_module(monkeypatch):
    spec = importlib.util.spec_from_file_location("litigation_storage_import_probe", STORAGE_LAYER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_storage_layer_module_import_does_not_import_asyncpg(monkeypatch):
    real_import = builtins.__import__

    def probing_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "asyncpg":
            raise AssertionError("asyncpg must not be imported while loading storage_layer")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", probing_import)
    module = _load_storage_layer_module(monkeypatch)

    assert module.POSTGRESQL_AVAILABLE is False


@pytest.mark.parametrize("exception_type", [ImportError, SystemError])
async def test_asyncpg_import_failure_during_initialize_disables_postgresql_storage(monkeypatch, exception_type):
    module = _load_storage_layer_module(monkeypatch)
    real_import = builtins.__import__

    def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "asyncpg":
            raise exception_type("native extension initialization failed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    storage = module.LitigationStorageLayer("postgresql://example.invalid/semptify")
    await storage.initialize()

    assert module.POSTGRESQL_AVAILABLE is False
    assert storage.pool is None
