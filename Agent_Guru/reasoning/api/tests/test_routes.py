"""Exercise authentication and request dispatch through the actual ASGI routes."""

import asyncio
from datetime import UTC, datetime
from threading import Event
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from Agent_Guru.reasoning.api import auth
from Agent_Guru.reasoning.api.app import create_app
from Agent_Guru.reasoning.engine import ReasoningResult
from Agent_Guru.reasoning.models.conversation import ConversationState
from Agent_Guru.reasoning.state.conversation_manager import ConversationStateManager


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(auth, "_rate_limiter", auth.RateLimiter())
    monkeypatch.setattr(auth, "_api_key_manager", auth.APIKeyManager())
    engine = AsyncMock()
    engine.process.return_value = ReasoningResult(response="synthetic answer", confidence=0.9)
    manager = ConversationStateManager()
    for user in ("alice", "bob"):
        state = ConversationState(conversation_id=user, user_id=user)
        asyncio.run(manager.set_state(user, state))
    app = create_app(reasoning_engine=engine, conversation_manager=manager)
    now = datetime.now(UTC)
    app.state.async_tasks["job"] = {
        "user_id": "alice",
        "status": "completed",
        "created_at": now,
        "updated_at": now,
        "result": "private result",
    }
    with TestClient(app) as test_client:
        yield test_client


def bearer(user="alice"):
    return {"Authorization": "Bearer " + auth.create_access_token(user)}


@pytest.mark.parametrize("use_key", [False, True])
def test_authenticated_http_routes(client, use_key):
    headers = bearer()
    if use_key:
        key, _ = auth.get_api_key_manager().generate_key("alice", auth.Role.USER, "test")
        headers = {"X-API-Key": key}
    result = client.post("/v1/process", headers=headers, json={"user_id": "alice", "text": "hi"})
    assert result.status_code == 200
    assert result.json()["response"] == "synthetic answer"
    assert client.get("/v1/tasks/job", headers=headers).json()["result"] == "private result"
    assert client.get("/v1/conversations/alice", headers=headers).status_code == 200
    assert [c["user_id"] for c in client.get("/v1/conversations", headers=headers).json()] == [
        "alice",
    ]


def test_http_ownership(client):
    headers = bearer("bob")
    for path in ("/v1/conversations/alice", "/v1/tasks/job"):
        assert client.get(path, headers=headers).status_code == 403
    for body in ({"user_id": "alice"}, {"user_id": "bob", "conversation_id": "alice"}):
        assert (
            client.post("/v1/process", headers=headers, json={**body, "text": "hi"}).status_code
            == 403
        )
    client.app.state.reasoning_engine.process.assert_not_awaited()


@pytest.mark.parametrize(
    ("query", "credential"),
    [
        ("?user_id=alice", "missing"),
        ("?user_id=alice", "invalid"),
        ("?user_id=bob", "valid"),
        ("?user_id=alice&conversation_id=bob", "valid"),
        ("?user_id=alice&conversation_id=unknown", "valid"),
    ],
)
def test_socket_rejects_before_accept(client, query, credential):
    headers = {"missing": {}, "invalid": {"Authorization": "Bearer invalid"}, "valid": bearer()}
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            "/v1/ws" + query,
            headers=headers[credential],
        ),
    ):
        pytest.fail("unauthorized handshake accepted")
    assert client.app.state.connection_manager.get_connection_count() == 0


def test_socket_processes_once_and_correlates(client):
    called = Event()
    process = client.app.state.reasoning_engine.process

    def respond(raw):
        called.set()
        return ReasoningResult(response=raw.content, confidence=0.9)

    process.side_effect = respond
    with client.websocket_connect(
        "/v1/ws?user_id=alice&conversation_id=alice", headers=bearer()
    ) as ws:
        assert ws.receive_json()["data"]["user_id"] == "alice"
        ws.send_json({"type": "request", "data": {"text": "hello"}, "request_id": "r1"})
        assert called.wait(2)
        reply = ws.receive_json()
        assert reply["type"] == "response"
        assert reply["data"]["response"] == "hello"
        assert reply["request_id"] == "r1"
    process.assert_awaited_once()
    assert process.await_args.args[0].user_id == "alice"
    assert client.app.state.connection_manager.get_connection_count() == 0


def test_socket_validation_and_error_recovery(client):
    process = client.app.state.reasoning_engine.process
    process.side_effect = [RuntimeError("private details"), process.return_value]
    with client.websocket_connect("/v1/ws", headers=bearer()) as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_text("not JSON")
        assert ws.receive_json()["type"] == "error"
        for data in (
            {"text": " "},
            {"text": "hi", "user_id": "bob"},
            {"text": "hi", "conversation_id": "bob"},
        ):
            ws.send_json({"type": "request", "data": data, "request_id": "bad"})
            error = ws.receive_json()
            assert error["type"] == "error"
            assert error["request_id"] == "bad"
        process.assert_not_awaited()
        ws.send_json({"type": "pong"})
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        for kind in ("error", "response"):
            ws.send_json({"type": "request", "data": {"text": "hi"}, "request_id": "ok"})
            reply = ws.receive_json()
            assert reply["type"] == kind
            assert reply["request_id"] == "ok"
            assert "private details" not in str(reply)


def test_revoked_key_cannot_dispatch(client):
    keys = auth.get_api_key_manager()
    key, record = keys.generate_key("alice", auth.Role.USER, "test")
    with client.websocket_connect("/v1/ws", headers={"X-API-Key": key}) as ws:
        assert ws.receive_json()["data"]["user_id"] == "alice"
        keys.revoke_key(record.key_id)
        ws.send_json({"type": "request", "data": {"text": "hi"}})
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 1008
    client.app.state.reasoning_engine.process.assert_not_awaited()


def test_socket_request_rate_limit(client, monkeypatch):
    monkeypatch.setattr(auth, "_rate_limiter", auth.RateLimiter(max_requests=2))
    with client.websocket_connect("/v1/ws", headers=bearer()) as ws:
        ws.receive_json()
        for expected in ("response", "error"):
            ws.send_json({"type": "request", "data": {"text": "hi"}, "request_id": "id"})
            assert ws.receive_json()["type"] == expected
    client.app.state.reasoning_engine.process.assert_awaited_once()


def test_socket_rechecks_credential_before_sending_result(client):
    keys = auth.get_api_key_manager()
    key, record = keys.generate_key("alice", auth.Role.USER, "test")

    def revoke(raw):
        keys.revoke_key(record.key_id)
        return ReasoningResult(response="private result", confidence=1.0)

    client.app.state.reasoning_engine.process.side_effect = revoke
    with client.websocket_connect("/v1/ws", headers={"X-API-Key": key}) as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"type": "request", "data": {"text": "hi"}})
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 1008


def test_response_only_reaches_requesting_socket(client):
    with (
        client.websocket_connect("/v1/ws", headers=bearer()) as first,
        client.websocket_connect("/v1/ws", headers=bearer()) as second,
    ):
        assert first.receive_json()["type"] == second.receive_json()["type"] == "connected"
        first.send_json({"type": "request", "data": {"text": "hi"}})
        assert first.receive_json()["type"] == "response"
        second.send_json({"type": "ping"})
        assert second.receive_json()["type"] == "pong"


def test_cached_response_belongs_to_authenticated_user(client):
    from Agent_Guru.reasoning.engine import ReasoningEngine
    from Agent_Guru.reasoning.utils.response_cache import ResponseCache

    engine = ReasoningEngine(llm_reasoning=None)
    engine._response_cache = ResponseCache()

    async def personalized(normalized, intent):
        return ReasoningResult(response=normalized.user_id, confidence=0.95)

    engine._execute_fast_path = AsyncMock(side_effect=personalized)
    client.app.state.reasoning_engine = engine
    for user in ("alice", "bob", "alice"):
        result = client.post(
            "/v1/process",
            headers=bearer(user),
            json={"user_id": user, "text": "play music"},
        )
        assert result.json()["response"] == user
    assert engine._execute_fast_path.await_count == 2


@pytest.mark.parametrize("origin", ["https://untrusted.invalid", "null", "http://testserver.evil"])
def test_cross_origin_access_is_not_granted(client, origin):
    headers = {"Origin": origin}
    preflight = client.options(
        "/v1/process",
        headers={
            **headers,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type",
        },
    )
    assert preflight.status_code == 405
    for response in (preflight, client.get("/health", headers=headers)):
        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
        "/v1/ws", headers={**headers, **bearer()},
    ):
        pytest.fail("foreign origin accepted")


def test_same_origin_websocket_still_requires_authentication(client):
    headers = {"Origin": "http://testserver"}
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/v1/ws", headers=headers):
        pytest.fail("anonymous connection accepted")
    with client.websocket_connect("/v1/ws", headers={**headers, **bearer()}) as ws:
        assert ws.receive_json()["data"]["user_id"] == "alice"


@pytest.mark.parametrize(
    ("time_question", "date_question"),
    [
        ("what time is it", "what day is it"),
        ("What time is it?", "What day is it?"),
        ("What's the time?", "What is the date today?"),
    ],
)
def test_clock_answers_change_across_midnight_without_tools_or_llm(
    client, monkeypatch, time_question, date_question,
):
    from Agent_Guru.reasoning import engine

    real = engine.ReasoningEngine(llm_reasoning=None)
    real.tool_selector.select_tool = AsyncMock()
    client.app.state.reasoning_engine = real
    for instant, time_text, date_text in (
        (datetime(2026, 12, 31, 23, 59, tzinfo=UTC), "11:59 PM UTC", "Thursday, December 31, 2026"),
        (datetime(2027, 1, 1, tzinfo=UTC), "12:00 AM UTC", "Friday, January 01, 2027"),
    ):
        monkeypatch.setattr(engine, "_local_now", lambda now=instant: now)
        result = client.post(
            "/v1/process", headers=bearer(), json={"user_id": "alice", "text": time_question},
        )
        assert result.status_code == 200
        assert result.json()["success"]
        assert time_text in result.json()["response"]
        with client.websocket_connect("/v1/ws", headers=bearer()) as ws:
            ws.receive_json()
            ws.send_json({"type": "request", "data": {"text": date_question}})
            reply = ws.receive_json()
            assert reply["type"] == "response"
            assert reply["data"]["success"]
            assert date_text in reply["data"]["response"]
    real.tool_selector.select_tool.assert_not_awaited()


def test_ollama_classifier_honors_cold_start_timeout(monkeypatch):
    from Agent_Guru.reasoning.intent.engine import IntentDetectionEngine

    monkeypatch.setenv("AGENT_GURU_INTENT_TIMEOUT_SECONDS", "180")
    config = IntentDetectionEngine._select_llm_provider(None, None, None)
    assert config.timeout_ms == 180000
    monkeypatch.delenv("AGENT_GURU_INTENT_TIMEOUT_SECONDS")
    assert IntentDetectionEngine._select_llm_provider(None, None, None).timeout_ms == 45000


def test_slow_inference_does_not_lose_socket_to_heartbeat(client, monkeypatch):
    manager = client.app.state.connection_manager
    monkeypatch.setattr(manager, "heartbeat_interval", 0.05)

    async def respond(raw):
        await asyncio.sleep(0.2)
        return ReasoningResult(response="ready", confidence=1.0)

    client.app.state.reasoning_engine.process.side_effect = respond
    with client.websocket_connect("/v1/ws", headers=bearer()) as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"type": "request", "data": {"text": "hi"}})
        reply = ws.receive_json()
        while reply["type"] == "ping":
            ws.send_json({"type": "pong"})
            reply = ws.receive_json()
        assert reply["type"] == "response"
        assert reply["data"]["response"] == "ready"
