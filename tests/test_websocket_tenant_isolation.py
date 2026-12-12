"""Regression tests for tenant isolation in websocket notifications."""

import asyncio
import json

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.cookie_auth import sign_user_id
from app.core.job_processor import Job, JobProcessor, JobStatus
from app.core.oauth_token_manager import OAuthToken, token_manager
from app.core.utc import utc_now
from app.core.websocket_manager import WebSocketManager
from app.main import app


@pytest.fixture(autouse=True)
async def setup_test_database():
    """These tests use in-memory auth/job state and do not need database DDL."""
    yield


class MockWebSocket:
    def __init__(self, user_id: str):
        self.accepted = False
        self.closed = False
        self.close_code = None
        self.messages_sent = []
        self.messages_to_receive = []
        self.cookies = {"semptify_uid": sign_user_id(user_id)}
        self.receive_index = 0

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=None):
        self.closed = True
        self.close_code = code

    async def send_json(self, data):
        self.messages_sent.append(data)

    async def send_text(self, data):
        try:
            self.messages_sent.append(json.loads(data))
        except (json.JSONDecodeError, TypeError):
            self.messages_sent.append(data)

    async def receive_text(self):
        if self.receive_index >= len(self.messages_to_receive):
            raise WebSocketDisconnect()
        msg = self.messages_to_receive[self.receive_index]
        self.receive_index += 1
        return json.dumps(msg) if isinstance(msg, dict) else msg

    def queue_message(self, message):
        self.messages_to_receive.append(message)


class RecordingWebSocketManager(WebSocketManager):
    def __init__(self):
        super().__init__()
        self.subscribe_calls = []

    async def subscribe(self, connection_id: str, subscription: str):
        self.subscribe_calls.append((connection_id, subscription))
        await super().subscribe(connection_id, subscription)


class FakeBroadcastManager:
    def __init__(self):
        self.messages = []

    async def broadcast_to_all(self, message):
        self.messages.append(message)
        return True


class FakeJobNotificationManager:
    def __init__(self):
        self.owner_notifications = []
        self.subscription_broadcasts = []

    async def send_job_status_update(self, **kwargs):
        self.owner_notifications.append(kwargs)
        return True

    async def broadcast_to_subscription(self, subscription, message):
        self.subscription_broadcasts.append((subscription, message))
        return True


class FakeUserTargetManager:
    def __init__(self):
        self.connection_requests = []
        self.notifications = []

    def get_user_connections(self, user_id: str):
        self.connection_requests.append(user_id)
        return [{"session_id": "sess-test", "subscriptions": [f"user_jobs:{user_id}"]}]

    async def send_to_user(self, user_id: str, message):
        self.notifications.append((user_id, message))
        return True


def _seed_token(user_id: str) -> None:
    token_manager.store_token(
        user_id,
        OAuthToken(
            access_token="mock-token",
            refresh_token="mock-refresh",
            expires_at=None,
            provider="google_drive",
        ),
    )


def _client_for(user_id: str) -> TestClient:
    _seed_token(user_id)
    return TestClient(app, cookies={"semptify_uid": sign_user_id(user_id)})


def _job(owner_id: str, job_id: str = "job_owner_deep_ocr") -> Job:
    return Job(
        id=job_id,
        type="deep_ocr",
        payload={"doc_id": "doc-sensitive", "user_id": owner_id},
        status=JobStatus.COMPLETED,
        user_id=owner_id,
        result={
            "doc_id": "doc-sensitive",
            "status": "complete",
            "pass2_results": [{"raw_text": "RAW-TENANT-OCR-TEXT", "semantic_label": "deadline"}],
        },
        error_message="sensitive-overlay-error",
        completed_at=utc_now(),
    )


@pytest.mark.anyio
async def test_tenant_cannot_subscribe_to_cross_user_job_monitoring(monkeypatch):
    import importlib

    websocket_router = importlib.import_module("app.modules.websocket.router")
    manager = RecordingWebSocketManager()
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: manager)

    ws = MockWebSocket("GUtenant12")
    ws.queue_message({"type": "subscribe", "events": ["job_monitoring"]})

    await websocket_router.websocket_events(ws)
    await manager.shutdown()

    subscribed = [m for m in ws.messages_sent if m.get("type") == "subscribed"]
    assert subscribed
    assert subscribed[-1]["events"] == []
    assert subscribed[-1]["rejected"] == ["job_monitoring"]
    assert "job_monitoring" not in [subscription for _, subscription in manager.subscribe_calls]


@pytest.mark.anyio
async def test_admin_can_subscribe_to_job_monitoring(monkeypatch):
    import importlib

    websocket_router = importlib.import_module("app.modules.websocket.router")
    manager = RecordingWebSocketManager()
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: manager)

    ws = MockWebSocket("GAadmin123")
    ws.queue_message({"type": "subscribe", "events": ["job_monitoring"]})

    await websocket_router.websocket_events(ws)
    await manager.shutdown()

    subscribed = [m for m in ws.messages_sent if m.get("type") == "subscribed"]
    assert subscribed
    assert subscribed[-1]["events"] == ["job_monitoring"]
    assert "job_monitoring" in [subscription for _, subscription in manager.subscribe_calls]


@pytest.mark.anyio
async def test_tenant_user_job_subscription_must_match_own_user(monkeypatch):
    import importlib

    websocket_router = importlib.import_module("app.modules.websocket.router")
    manager = RecordingWebSocketManager()
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: manager)

    ws = MockWebSocket("GUtenant12")
    ws.queue_message(
        {
            "type": "subscribe",
            "events": ["user_jobs:GUtenant12", "user_jobs:GUother999", "document_uploaded"],
        }
    )

    await websocket_router.websocket_events(ws)
    await manager.shutdown()

    subscribed = [m for m in ws.messages_sent if m.get("type") == "subscribed"]
    assert subscribed
    assert subscribed[-1]["events"] == ["user_jobs:GUtenant12", "document_uploaded"]
    assert subscribed[-1]["rejected"] == ["user_jobs:GUother999"]
    assert "user_jobs:GUother999" not in [subscription for _, subscription in manager.subscribe_calls]


@pytest.mark.anyio
async def test_get_job_status_is_owner_scoped(monkeypatch):
    import importlib

    websocket_router = importlib.import_module("app.modules.websocket.router")
    owner_id = "GUowner999"
    attacker_id = "GUattacker"
    processor = JobProcessor()
    sensitive_job = _job(owner_id)
    processor.completed_jobs[sensitive_job.id] = sensitive_job
    monkeypatch.setattr(websocket_router, "get_job_processor", lambda: processor)
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: WebSocketManager())

    attacker_ws = MockWebSocket(attacker_id)
    attacker_ws.queue_message({"type": "get_job_status", "job_id": sensitive_job.id})
    await websocket_router.websocket_events(attacker_ws)

    attacker_response = [m for m in attacker_ws.messages_sent if m.get("type") == "job_status"][-1]
    assert attacker_response["status"] is None
    assert "RAW-TENANT-OCR-TEXT" not in json.dumps(attacker_response)
    assert "sensitive-overlay-error" not in json.dumps(attacker_response)

    owner_ws = MockWebSocket(owner_id)
    owner_ws.queue_message({"type": "get_job_status", "job_id": sensitive_job.id})
    await websocket_router.websocket_events(owner_ws)

    owner_response = [m for m in owner_ws.messages_sent if m.get("type") == "job_status"][-1]
    assert owner_response["status"]["id"] == sensitive_job.id
    assert owner_response["status"]["result"]["pass2_results"][0]["raw_text"] == "RAW-TENANT-OCR-TEXT"

    admin_ws = MockWebSocket("GAadmin123")
    admin_ws.queue_message({"type": "get_job_status", "job_id": sensitive_job.id})
    await websocket_router.websocket_events(admin_ws)

    admin_response = [m for m in admin_ws.messages_sent if m.get("type") == "job_status"][-1]
    assert admin_response["status"]["id"] == sensitive_job.id
    assert "result" not in admin_response["status"]
    assert "error_message" not in admin_response["status"]
    assert "RAW-TENANT-OCR-TEXT" not in json.dumps(admin_response)
    assert "sensitive-overlay-error" not in json.dumps(admin_response)


def test_job_monitoring_broadcast_is_metadata_only(monkeypatch):
    owner_id = "GUowner999"
    processor = JobProcessor()
    sensitive_job = _job(owner_id)
    fake_manager = FakeJobNotificationManager()
    monkeypatch.setattr("app.core.websocket_manager.get_websocket_manager", lambda: fake_manager)

    processor._send_job_notification(sensitive_job, "completed")

    assert fake_manager.owner_notifications
    assert fake_manager.owner_notifications[0]["result"]["pass2_results"][0]["raw_text"] == "RAW-TENANT-OCR-TEXT"

    assert fake_manager.subscription_broadcasts
    subscription, message = fake_manager.subscription_broadcasts[0]
    assert subscription == "job_monitoring"
    payload = message.to_dict()
    payload_json = json.dumps(payload)
    assert payload["data"]["job_id"] == sensitive_job.id
    assert payload["data"]["status"] == "completed"
    assert payload["data"]["has_result"] is True
    assert payload["data"]["has_error"] is True
    assert "result" not in payload["data"]
    assert "error_message" not in payload["data"]
    assert "RAW-TENANT-OCR-TEXT" not in payload_json
    assert "sensitive-overlay-error" not in payload_json


@pytest.mark.anyio
async def test_real_deep_ocr_job_monitoring_frames_exclude_pass2_content_and_error_detail(monkeypatch):
    owner_id = "GUowner999"
    raw_text = "RAW-TENANT-OCR-TEXT-REAL-PATH"
    error_detail = "PASS2-OVERLAY-ERROR-TENANT-SECRET"
    sensitive_result = {
        "doc_id": "doc-sensitive",
        "status": "failed",
        "pass2_results": [{"raw_text": raw_text, "semantic_label": "deadline"}],
        "error": error_detail,
    }
    processor = JobProcessor()
    fake_manager = FakeJobNotificationManager()
    monkeypatch.setattr("app.core.websocket_manager.get_websocket_manager", lambda: fake_manager)

    async def deep_ocr_handler(payload):
        assert payload["doc_id"] == "doc-sensitive"
        assert payload["user_id"] == owner_id
        return sensitive_result

    processor.register_handler("deep_ocr", deep_ocr_handler)
    job = Job(
        id="job_real_deep_ocr",
        type="deep_ocr",
        payload={"doc_id": "doc-sensitive", "user_id": owner_id},
        user_id=owner_id,
    )

    await asyncio.to_thread(processor._process_job, job)

    assert job.status == JobStatus.COMPLETED
    owner_completed = [n for n in fake_manager.owner_notifications if n["status"] == "completed"]
    assert owner_completed
    assert owner_completed[-1]["result"] == sensitive_result
    owner_result_json = json.dumps(owner_completed[-1]["result"])
    assert raw_text in owner_result_json
    assert error_detail in owner_result_json

    completed_broadcasts = []
    for subscription, message in fake_manager.subscription_broadcasts:
        if subscription != "job_monitoring":
            continue
        data = message.to_dict()["data"]
        if data["status"] == "completed":
            completed_broadcasts.append((message, data))

    assert len(completed_broadcasts) == 1
    message, data = completed_broadcasts[0]
    assert set(data) == {
        "job_id",
        "type",
        "status",
        "progress",
        "retry_count",
        "max_retries",
        "created_at",
        "started_at",
        "completed_at",
        "has_result",
        "has_error",
    }
    assert data["job_id"] == job.id
    assert data["has_result"] is True
    monitoring_json = json.dumps(message.to_dict())
    assert raw_text not in monitoring_json
    assert error_detail not in monitoring_json
    assert "pass2_results" not in monitoring_json


def test_broadcast_endpoint_rejects_tenant_and_allows_admin(monkeypatch):
    import importlib

    websocket_router = importlib.import_module("app.modules.websocket.router")
    fake_manager = FakeBroadcastManager()
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: fake_manager)

    tenant_id = "GUtenant12"
    tenant_client = _client_for(tenant_id)
    tenant_response = tenant_client.post("/ws/broadcast", json={"type": "broadcast", "data": {"text": " injected "}})
    assert tenant_response.status_code == 403
    assert not fake_manager.messages
    token_manager.remove_token(tenant_id)

    admin_id = "GAadmin123"
    admin_client = _client_for(admin_id)
    admin_response = admin_client.post("/ws/broadcast", json={"type": "broadcast", "data": {"text": "system notice"}})
    assert admin_response.status_code == 200
    assert admin_response.json()["success"] is True
    assert len(fake_manager.messages) == 1
    token_manager.remove_token(admin_id)


def test_connections_endpoint_is_owner_scoped(monkeypatch):
    import importlib

    websocket_router = importlib.import_module("app.modules.websocket.router")
    fake_manager = FakeUserTargetManager()
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: fake_manager)

    tenant_id = "GUtenant12"
    victim_id = "GUvictim99"
    tenant_client = _client_for(tenant_id)

    cross_response = tenant_client.get(f"/ws/connections/{victim_id}")
    assert cross_response.status_code == 403
    assert fake_manager.connection_requests == []

    own_response = tenant_client.get(f"/ws/connections/{tenant_id}")
    assert own_response.status_code == 200
    assert own_response.json()["user_id"] == tenant_id
    assert own_response.json()["connection_count"] == 1
    assert fake_manager.connection_requests == [tenant_id]
    token_manager.remove_token(tenant_id)

    admin_id = "GAadmin123"
    admin_client = _client_for(admin_id)
    admin_response = admin_client.get(f"/ws/connections/{victim_id}")
    assert admin_response.status_code == 200
    assert admin_response.json()["user_id"] == victim_id
    assert admin_response.json()["connection_count"] == 1
    assert fake_manager.connection_requests == [tenant_id, victim_id]
    token_manager.remove_token(admin_id)


def test_notify_endpoint_is_owner_scoped(monkeypatch):
    import importlib

    websocket_router = importlib.import_module("app.modules.websocket.router")
    fake_manager = FakeUserTargetManager()
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: fake_manager)

    tenant_id = "GUtenant12"
    victim_id = "GUvictim99"
    payload = {"type": "user_message", "data": {"text": "cross-user injection sentinel"}}
    tenant_client = _client_for(tenant_id)

    cross_response = tenant_client.post(f"/ws/notify/{victim_id}", json=payload)
    assert cross_response.status_code == 403
    assert fake_manager.notifications == []

    own_response = tenant_client.post(f"/ws/notify/{tenant_id}", json=payload)
    assert own_response.status_code == 200
    assert own_response.json()["success"] is True
    assert len(fake_manager.notifications) == 1
    assert fake_manager.notifications[0][0] == tenant_id
    assert fake_manager.notifications[0][1].data == payload["data"]
    token_manager.remove_token(tenant_id)

    admin_id = "GAadmin123"
    admin_client = _client_for(admin_id)
    admin_response = admin_client.post(f"/ws/notify/{victim_id}", json=payload)
    assert admin_response.status_code == 200
    assert admin_response.json()["success"] is True
    assert len(fake_manager.notifications) == 2
    assert fake_manager.notifications[1][0] == victim_id
    assert fake_manager.notifications[1][1].data == payload["data"]
    token_manager.remove_token(admin_id)


def test_user_surface_authorization_ignores_mutable_session_role(monkeypatch):
    import importlib

    from app.core.security import ACTIVE_SESSIONS
    from app.core.user_context import StoredSession

    websocket_router = importlib.import_module("app.modules.websocket.router")
    fake_manager = FakeUserTargetManager()
    monkeypatch.setattr(websocket_router, "get_websocket_manager", lambda: fake_manager)

    tenant_id = "GUtenant12"
    victim_id = "GUvictim99"
    session_id = "sess-mutable-role-test"
    ACTIVE_SESSIONS[session_id] = StoredSession(
        session_id=session_id,
        user_id=tenant_id,
        provider="google_drive",
        storage_user_id=tenant_id,
        access_token="mock-token",
        role="admin",
    )
    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {session_id}"})
        response = client.get(f"/ws/connections/{victim_id}")
        assert response.status_code == 403
        assert fake_manager.connection_requests == []
    finally:
        ACTIVE_SESSIONS.pop(session_id, None)
