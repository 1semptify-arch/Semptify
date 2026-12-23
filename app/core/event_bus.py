"""
Event Bus - Central Nervous System for Semptify
Enables bi-directional communication between all modules.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Optional

from app.core.utc import utc_now

logger = logging.getLogger(__name__)


class EventType(str, Enum):
    """All event types in the system"""

    # Document events
    DOCUMENT_ADDED = "document_added"
    DOCUMENT_UPDATED = "document_updated"
    DOCUMENT_DELETED = "document_deleted"
    DOCUMENT_PROCESSED = "document_processed"
    DOCUMENT_CLASSIFIED = "document_classified"

    # Document Integration events (unified upload)
    DOCUMENT_REGISTERED = "document_registered"
    DOCUMENT_READY_FOR_BRIEFCASE = "document_ready_for_briefcase"
    DOCUMENT_READY_FOR_FORMS = "document_ready_for_forms"
    DOCUMENT_READY_FOR_COURT_PACKET = "document_ready_for_court_packet"
    DOCUMENT_FULLY_PROCESSED = "document_fully_processed"

    # Data extraction events
    EVENTS_EXTRACTED = "events_extracted"
    DATES_EXTRACTED = "dates_extracted"
    AMOUNTS_EXTRACTED = "amounts_extracted"
    PARTIES_EXTRACTED = "parties_extracted"

    # Form data events
    FORM_DATA_UPDATED = "form_data_updated"
    CASE_INFO_UPDATED = "case_info_updated"
    PROFILE_UPDATED = "profile_updated"

    # Timeline events
    TIMELINE_UPDATED = "timeline_updated"
    TIMELINE_EVENT_ADDED = "timeline_event_added"

    # Calendar events
    DEADLINE_ADDED = "deadline_added"
    DEADLINE_APPROACHING = "deadline_approaching"
    HEARING_SCHEDULED = "hearing_scheduled"

    # Defense events
    VIOLATION_FOUND = "violation_found"
    DEFENSE_GENERATED = "defense_generated"
    STRATEGY_RECOMMENDED = "strategy_recommended"
    FORM_GENERATED = "form_generated"

    # AI events
    AI_ANALYSIS_COMPLETE = "ai_analysis_complete"
    AI_SUGGESTION_READY = "ai_suggestion_ready"

    # System events
    SETUP_COMPLETE = "setup_complete"
    USER_ACTION = "user_action"
    ERROR_OCCURRED = "error_occurred"

    # UI events
    UI_REFRESH_NEEDED = "ui_refresh_needed"
    NOTIFICATION = "notification"

    # Court Form events
    COURT_FORM_GENERATED = "court_form_generated"
    COURT_FORM_DOWNLOADED = "court_form_downloaded"
    COURT_FORM_PREVIEW = "court_form_preview"

    # Zoom Court Prep events
    ZOOM_PREP_STARTED = "zoom_prep_started"
    ZOOM_PREP_TECH_CHECK = "zoom_prep_tech_check"
    ZOOM_PREP_COMPLETED = "zoom_prep_completed"

    # Document Flow events
    DOCUMENT_FLOW_STARTED = "document_flow_started"
    DOCUMENT_FLOW_COMPLETED = "document_flow_completed"
    OCR_COMPLETED = "ocr_completed"
    OCR_FAILED = "ocr_failed"

    # ADR-0008 §2.3 Live Event-Driven Narration events
    # These are intentionally fine-grained so each narration line fires only
    # when its corresponding real backend step runs.
    DOCUMENT_UPLOAD_RECEIVED = "document_upload_received"
    OCR_PASS_STARTED = "ocr_pass_started"
    OVERLAY_BUILD_STARTED = "overlay_build_started"
    OVERLAY_BUILD_COMPLETED = "overlay_build_completed"

    # Tenant-path narration events (contract-declared narrative_events)
    JOURNAL_ENTRY_CREATED = "journal_entry_created"
    STICKY_NOTE_CREATED = "sticky_note_created"
    CONVERSATION_STARTED = "conversation_started"
    MESSAGE_SENT = "message_sent"
    RESOURCE_SEARCHED = "resource_searched"
    DEADLINE_CALCULATED = "deadline_calculated"
    DOCUMENT_TYPE_CONFIRMED = "document_type_confirmed"
    REVIEW_STATE_SAVED = "review_state_saved"
    SHARE_LINK_SENT = "share_link_sent"
    REVIEW_QUESTION_POSTED = "review_question_posted"
    REVIEW_ANSWER_POSTED = "review_answer_posted"

    # Lifecycle events
    ISSUE_RESOLVED = "issue_resolved"


# Narration strings for ADR-0008 §2.3 Live Event-Driven Narration.
# These are injected at the WebSocket boundary only; they do not alter the
# event history or other subscribers. Each line is tied to a specific event
# so it fires only when the corresponding real backend step runs.
NARRATION_MESSAGES: dict[EventType, str] = {
    EventType.DOCUMENT_UPLOAD_RECEIVED: "Got your document — starting the scan now.",
    EventType.OCR_PASS_STARTED: "Reading the text and finding key dates.",
    EventType.OVERLAY_BUILD_STARTED: "Reading your document through your storage connection.",
    EventType.OVERLAY_BUILD_COMPLETED: "Done — what Semptify learned is saved back to your vault.",
}


SENSITIVE_EVENT_DATA_KEYS = frozenset(
    {
        "filename",
        "original_filename",
        "safe_filename",
        "storage_path",
        "file_path",
        "content",
        "document_content",
        "extracted_text",
        "full_text",
        "ocr_text",
        "text",
        "summary",
        "results",
        "events",
    }
)


def scrub_sensitive_event_data(value: Any) -> Any:
    """Recursively remove tenant file metadata and document content from event data."""
    if isinstance(value, dict):
        return {
            key: scrub_sensitive_event_data(item)
            for key, item in value.items()
            if str(key).lower() not in SENSITIVE_EVENT_DATA_KEYS
        }
    if isinstance(value, list):
        return [scrub_sensitive_event_data(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_sensitive_event_data(item) for item in value)
    return value


def _is_receipt_key(key: Any) -> bool:
    """Return True for the ID/type/status keys retained in in-memory history."""
    key_text = str(key).lower()
    return (
        key_text in {"id", "type", "status"}
        or key_text.endswith("_id")
        or key_text.endswith("_type")
        or key_text.endswith("_status")
    )


def receipt_event_data(data: dict[str, Any]) -> dict[str, Any]:
    """Reduce an event payload to the durable receipt metadata history may keep."""
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if _is_receipt_key(key)}


@dataclass
class Event:
    """Event data structure"""

    type: EventType
    data: dict[str, Any]
    timestamp: datetime = field(default_factory=utc_now)
    source: str = "system"
    user_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type.value,
            "data": self.data,
            "timestamp": self.timestamp.isoformat(),
            "source": self.source,
            "user_id": self.user_id,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())


class EventBus:
    """
    Central event bus for Semptify.
    Singleton pattern - one bus for entire application.
    """

    _instance: Optional["EventBus"] = None
    _initialized: bool = False

    def __new__(cls) -> "EventBus":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._subscribers: dict[EventType, list[Callable]] = {}
        self._async_subscribers: dict[EventType, list[Callable]] = {}
        self._websocket_connections: dict[str, list[Any]] = {}  # user_id -> websockets
        self._event_history: list[Event] = []
        self._max_history = 1000
        self._background_tasks: set[asyncio.Task] = set()
        self._initialized = True

        logger.info("○ EventBus initialized")

    def _track_task(self, task: asyncio.Task) -> None:
        """Keep a strong task reference until completion so fire-and-forget work is not collected."""
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def drain_background_tasks(self, timeout: float = 10.0) -> int:
        """Wait for fire-and-forget subscriber tasks to reach quiescence.

        Subscriber tasks can publish follow-on events, so this waits until the
        tracked set is empty rather than awaiting only the first generation.
        Tasks still running when the timeout expires are cancelled so shutdown
        or test-loop teardown cannot strand their async resources. Returns the
        number of tasks that had to be cancelled.
        """
        if timeout < 0:
            raise ValueError("timeout must be non-negative")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        while self._background_tasks:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            tasks = tuple(self._background_tasks)
            _done, pending = await asyncio.wait(tasks, timeout=remaining)
            if pending:
                break

        overdue = tuple(task for task in tuple(self._background_tasks) if not task.done())
        for task in overdue:
            task.cancel()
        if overdue:
            await asyncio.gather(*overdue, return_exceptions=True)
            self._background_tasks.difference_update(overdue)
            logger.warning(
                "Cancelled %d event subscriber task(s) after %.1fs drain timeout",
                len(overdue),
                timeout,
            )
        return len(overdue)

    def _remember_event(self, event: Event) -> None:
        """Store only receipt metadata in global history; never the live payload."""
        receipt = Event(
            type=event.type,
            data=receipt_event_data(event.data),
            timestamp=event.timestamp,
            source=event.source,
            user_id=event.user_id,
        )
        self._event_history.append(receipt)
        if len(self._event_history) > self._max_history:
            self._event_history = self._event_history[-self._max_history :]

    def subscribe(self, event_type: EventType, callback: Callable) -> None:
        """Subscribe a sync callback to an event type"""
        if event_type not in self._subscribers:
            self._subscribers[event_type] = []
        self._subscribers[event_type].append(callback)
        logger.debug(f"Subscribed to {event_type.value}: {callback.__name__}")

    def subscribe_async(self, event_type: EventType, callback: Callable) -> None:
        """Subscribe an async callback to an event type"""
        if event_type not in self._async_subscribers:
            self._async_subscribers[event_type] = []
        self._async_subscribers[event_type].append(callback)
        logger.debug(f"Async subscribed to {event_type.value}: {callback.__name__}")

    def unsubscribe(self, event_type: EventType, callback: Callable) -> None:
        """Unsubscribe a callback from an event type"""
        if event_type in self._subscribers:
            self._subscribers[event_type] = [cb for cb in self._subscribers[event_type] if cb != callback]
        if event_type in self._async_subscribers:
            self._async_subscribers[event_type] = [cb for cb in self._async_subscribers[event_type] if cb != callback]

    async def publish(
        self,
        event_type: EventType,
        data: dict[str, Any],
        source: str = "system",
        user_id: str | None = None,
    ) -> Event:
        """
        Publish an event to all subscribers.
        Returns the created event.
        """
        event = Event(
            type=event_type,
            data=scrub_sensitive_event_data(data),
            source=source,
            user_id=user_id,
        )

        self._remember_event(event)

        logger.info(f"▸ Event: {event_type.value} from {source}")

        # Call sync subscribers
        if event_type in self._subscribers:
            for callback in self._subscribers[event_type]:
                try:
                    callback(event)
                except Exception as e:
                    logger.error(f"Error in sync subscriber {callback.__name__}: {e}")

        # Call async subscribers — fire-and-forget so they never add latency
        # to the request that published the event (Cloudflare 30s gate safety)
        if event_type in self._async_subscribers:
            for callback in self._async_subscribers[event_type]:
                self._track_task(asyncio.create_task(callback(event)))

        # Push to WebSocket connections
        await self._push_to_websockets(event, user_id)

        return event

    def publish_sync(
        self,
        event_type: EventType,
        data: dict[str, Any],
        source: str = "system",
        user_id: str | None = None,
    ) -> Event:
        """Synchronous publish - schedules async work"""
        event = Event(
            type=event_type,
            data=scrub_sensitive_event_data(data),
            source=source,
            user_id=user_id,
        )

        self._remember_event(event)

        # Call sync subscribers only
        if event_type in self._subscribers:
            for callback in self._subscribers[event_type]:
                try:
                    callback(event)
                except Exception as e:
                    logger.error(f"Error in sync subscriber: {e}")

        # Schedule async work
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                self._track_task(asyncio.create_task(self._process_async_subscribers(event, user_id)))
        except RuntimeError:
            pass  # No event loop, skip async

        return event

    async def _process_async_subscribers(self, event: Event, user_id: str | None):
        """Process async subscribers and websockets"""
        if event.type in self._async_subscribers:
            for callback in self._async_subscribers[event.type]:
                try:
                    await callback(event)
                except Exception as e:
                    logger.error(f"Error in async subscriber: {e}")

        await self._push_to_websockets(event, user_id)

    async def _push_to_websockets(self, event: Event, user_id: str | None):
        """Push event to connected WebSocket clients."""
        # Build the WebSocket payload. For ADR-0008 narration events, inject the
        # matching narration line so the client can display it without needing to
        # maintain its own mapping. The underlying Event object is unchanged.
        payload = event.to_dict()
        narration = NARRATION_MESSAGES.get(event.type)
        if not narration:
            # Contract-driven narration (SEMPTIFY_BUILD_CONTRACT Part 2): an
            # event may carry a narrator slot reference in data["narrator"] —
            # {"module": <module_package>, "slot": <index>} — resolved against
            # the module's module_contract.json so the text always comes from
            # the approved contract, not a freeform publish string.
            narrator_ref = event.data.get("narrator") if isinstance(event.data, dict) else None
            if isinstance(narrator_ref, dict):
                from app.core.narrator import resolve_narration

                narration = resolve_narration(narrator_ref.get("module"), narrator_ref.get("slot"))
        if narration:
            payload["narration"] = narration
        message = json.dumps(payload)

        # Push to specific user if user_id provided
        if user_id and user_id in self._websocket_connections:
            for ws in self._websocket_connections[user_id]:
                try:
                    await ws.send_text(message)
                except Exception as e:
                    logger.error(f"WebSocket send error: {e}")

    def register_websocket(self, websocket: Any, user_id: str) -> None:
        """Register a WebSocket connection for one authenticated user."""
        if not user_id or user_id == "broadcast":
            logger.warning("Rejected websocket registration without a scoped user_id")
            return
        if user_id not in self._websocket_connections:
            self._websocket_connections[user_id] = []
        self._websocket_connections[user_id].append(websocket)
        logger.info(f"○ WebSocket registered for {user_id}")

    def unregister_websocket(self, websocket: Any, user_id: str) -> None:
        """Unregister a WebSocket connection"""
        if user_id in self._websocket_connections:
            self._websocket_connections[user_id] = [
                ws for ws in self._websocket_connections[user_id] if ws != websocket
            ]

    def get_history(
        self,
        event_type: EventType | None = None,
        user_id: str | None = None,
        limit: int = 100,
    ) -> list[Event]:
        """Get recent events from history"""
        events = self._event_history

        if event_type:
            events = [e for e in events if e.type == event_type]

        if user_id:
            events = [e for e in events if e.user_id == user_id]

        return events[-limit:]

    def clear_history(self) -> None:
        """Clear event history"""
        self._event_history = []


# Global singleton instance
event_bus = EventBus()


# Convenience functions
async def publish_event(
    event_type: EventType,
    data: dict[str, Any],
    source: str = "system",
    user_id: str | None = None,
) -> Event:
    """Publish an event to the bus"""
    return await event_bus.publish(event_type, data, source, user_id)


def subscribe_to_event(event_type: EventType, callback: Callable) -> None:
    """Subscribe to an event type"""
    event_bus.subscribe(event_type, callback)


def subscribe_async_to_event(event_type: EventType, callback: Callable) -> None:
    """Subscribe async to an event type"""
    event_bus.subscribe_async(event_type, callback)


# Pre-built notification helpers
async def notify_document_added(doc_id: str, user_id: str):
    """Notify that a document was added"""
    await publish_event(
        EventType.DOCUMENT_ADDED,
        {"doc_id": doc_id},
        source="vault",
        user_id=user_id,
    )


async def notify_timeline_updated(events_count: int, user_id: str):
    """Notify that timeline was updated"""
    await publish_event(
        EventType.TIMELINE_UPDATED,
        {"events_count": events_count},
        source="timeline",
        user_id=user_id,
    )


async def notify_deadline_approaching(deadline: str, days_remaining: int, user_id: str):
    """Notify about approaching deadline"""
    await publish_event(
        EventType.DEADLINE_APPROACHING,
        {"deadline": deadline, "days_remaining": days_remaining},
        source="calendar",
        user_id=user_id,
    )


async def notify_violation_found(violation: str, law_ref: str, user_id: str):
    """Notify that a violation was found"""
    await publish_event(
        EventType.VIOLATION_FOUND,
        {"violation": violation, "law_ref": law_ref},
        source="defense",
        user_id=user_id,
    )


async def send_notification(title: str, message: str, level: str = "info", user_id: str | None = None):
    """Send a UI notification"""
    await publish_event(
        EventType.NOTIFICATION,
        {"title": title, "message": message, "level": level},
        source="system",
        user_id=user_id,
    )
