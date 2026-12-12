"""Regression tests for cold-boot setup failure data preservation."""

import importlib
import logging
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

main_module = importlib.import_module("app.main")


@pytest.fixture(autouse=True)
def setup_test_database():
    """Override the global DB fixture: these tests never touch a real database."""
    yield


def _seed_runtime_tree(tmp_path):
    sentinels = {
        "logs/semptify.log": b"log evidence must survive\n",
        "uploads/user-upload.bin": b"uploaded evidence must survive\n",
        "data/semptify.db": b"sqlite bytes must survive\n",
    }
    for relative_path, content in sentinels.items():
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return sentinels


def _assert_runtime_tree_intact(tmp_path, sentinels):
    for relative_path, content in sentinels.items():
        path = tmp_path / relative_path
        assert path.exists(), f"{relative_path} was deleted"
        assert path.read_bytes() == content


async def test_slow_init_timeout_preserves_runtime_tree(tmp_path, monkeypatch):
    """A cold-SQLite-speed init that exceeds the budget must not delete runtime data."""
    sentinels = _seed_runtime_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv(main_module.SETUP_TIMEOUT_ENV_VAR, "120")

    class FakeClock:
        def __init__(self):
            self.now = 1_000.0

        def time(self):
            return self.now

        def perf_counter(self):
            return self.now

    clock = FakeClock()
    monkeypatch.setattr(main_module, "time", clock)

    async def slow_init_db():
        clock.now += 200.0

    class FakeDb:
        def __init__(self):
            self.executed = []

        async def execute(self, *args, **_kwargs):
            self.executed.append(args[0] if args else None)
            return True

    async def fake_get_db():
        yield FakeDb()

    monkeypatch.setattr(main_module, "init_db", slow_init_db)
    monkeypatch.setattr("app.core.database.get_db", fake_get_db)
    monkeypatch.setattr("app.core.degraded_mode.probe_database", AsyncMock(return_value=True))

    with pytest.raises(SystemExit, match="timeout exceeded"):
        async with main_module.lifespan(FastAPI()):
            pass

    _assert_runtime_tree_intact(tmp_path, sentinels)


async def test_stage_failure_preserves_runtime_tree(tmp_path, monkeypatch):
    """Non-timeout setup failure must also leave the working tree intact."""
    sentinels = _seed_runtime_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RENDER", raising=False)

    async def failing_init_db():
        raise RuntimeError("simulated cold-boot init failure")

    monkeypatch.setattr(main_module, "init_db", failing_init_db)
    monkeypatch.setattr("app.core.degraded_mode.probe_database", AsyncMock(return_value=True))

    with pytest.raises(SystemExit, match="Setup failed after retries"):
        async with main_module.lifespan(FastAPI()):
            pass

    _assert_runtime_tree_intact(tmp_path, sentinels)


def test_file_logging_creates_missing_parent_directory(tmp_path):
    """Opening logs/semptify.log must not require lifespan to pre-create logs/."""
    from app.core.logging_config import setup_logging

    log_file = tmp_path / "logs" / "semptify.log"
    root_logger = logging.getLogger()
    old_handlers = root_logger.handlers[:]
    old_level = root_logger.level
    try:
        setup_logging(level="INFO", json_format=True, log_file=str(log_file))
        logging.getLogger("tests.cold_boot").info("boot logging smoke")
        for handler in root_logger.handlers:
            handler.flush()
        assert log_file.exists()
        assert "boot logging smoke" in log_file.read_text(encoding="utf-8")
    finally:
        new_handlers = root_logger.handlers[:]
        root_logger.handlers[:] = old_handlers
        root_logger.setLevel(old_level)
        for handler in new_handlers:
            if handler not in old_handlers:
                handler.close()


def test_setup_timeout_env_override(monkeypatch):
    """The startup budget is explicit and operator-configurable."""
    monkeypatch.delenv(main_module.SETUP_TIMEOUT_ENV_VAR, raising=False)
    assert main_module._setup_timeout_seconds() == main_module.DEFAULT_SETUP_TIMEOUT_SECONDS
    monkeypatch.setenv(main_module.SETUP_TIMEOUT_ENV_VAR, "17")
    assert main_module._setup_timeout_seconds() == 17
    monkeypatch.setenv(main_module.SETUP_TIMEOUT_ENV_VAR, "not-a-number")
    assert main_module._setup_timeout_seconds() == main_module.DEFAULT_SETUP_TIMEOUT_SECONDS
