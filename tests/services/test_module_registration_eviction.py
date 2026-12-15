"""Regression tests for eviction handlers in module registration."""

import gc
import logging
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.event_bus import EventType
from app.core.module_hub import InfoPack, ModuleType, ModuleUpdate, PackType
from app.sdk.navigation.client import get_path
from app.services import module_registration


def _make_eviction_pack() -> InfoPack:
    return InfoPack(
        id="pack_test_eviction",
        pack_type=PackType.EVICTION_CASE,
        user_id="GUtestuser123",
        source_document_id="doc_test_eviction",
        target_module=ModuleType.EVICTION_DEFENSE,
        data={
            "document_type": "eviction_notice",
            "hearing_date": "2026-01-20T09:00:00+00:00",
            "case_number": "27-CV-26-TEST",
        },
    )


@pytest.mark.asyncio
async def test_eviction_pack_handler_awaits_case_builder_initialization(monkeypatch, caplog):
    """The handler must await builder initialization, not legacy case-store methods."""
    caplog.set_level(logging.ERROR, logger="app.services.module_registration")
    builder = SimpleNamespace()
    get_builder = AsyncMock(return_value=builder)
    publish = AsyncMock()

    monkeypatch.setattr("app.services.eviction.case_builder.get_case_builder", get_builder)
    monkeypatch.setattr(module_registration.event_bus, "publish", publish)

    pack = _make_eviction_pack()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        await module_registration.on_eviction_pack_received(pack)
        gc.collect()

    get_builder.assert_awaited_once_with()
    publish.assert_awaited_once()

    event_type, data = publish.await_args.args[:2]
    assert event_type == EventType.NOTIFICATION
    assert data["title"] == "Eviction Document Detected"
    assert data["action"] == {
        "label": "Calculate deadlines",
        "url": get_path("act_eviction_defense_calculate_deadlines"),
    }
    assert publish.await_args.kwargs["source"] == "eviction_defense"
    assert publish.await_args.kwargs["user_id"] == pack.user_id
    assert "Failed to process eviction pack" not in caplog.text
    assert not [warning for warning in caught if "never awaited" in str(warning.message)]


@pytest.mark.asyncio
async def test_eviction_timeline_update_does_not_use_missing_case_store_api(monkeypatch):
    """Timeline updates are already canonical in the timeline store; no legacy case mutation."""
    get_builder = AsyncMock(side_effect=AssertionError("legacy case-store path was used"))
    monkeypatch.setattr("app.services.eviction.case_builder.get_case_builder", get_builder)

    update = ModuleUpdate(
        id="update_test_eviction",
        source_module=ModuleType.TIMELINE,
        user_id="GUtestuser123",
        update_type="timeline_event_added",
        data={"event_type": "eviction_court_hearing", "title": "Hearing scheduled"},
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        await module_registration.on_eviction_update_received(update)
        gc.collect()

    get_builder.assert_not_called()
    assert not [warning for warning in caught if "never awaited" in str(warning.message)]
