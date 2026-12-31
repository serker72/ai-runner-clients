"""Тесты HTTP-клиента ``ai-runner`` (``httpx.MockTransport``, без сети)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from ai_runner_client.http_client import AiRunnerClient

Handler = Callable[[httpx.Request], httpx.Response]


class DemoConfig(BaseModel):
    welcome: str = "Здравствуйте!"
    timeout: int = 60


@pytest.fixture
def client_factory() -> Callable[..., AiRunnerClient]:
    def factory(handler: Handler, **kwargs: Any) -> AiRunnerClient:
        return AiRunnerClient(
            base_url="http://ai-runner:8000/",
            api_key=SecretStr("secret-api-key"),
            transport=httpx.MockTransport(handler),
            backoff_factor=0.0,
            **kwargs,
        )

    return factory


async def test_register_client_sends_schema_and_defaults(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["method"] = request.method
        captured["api_key"] = request.headers.get("X-API-Key")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "service_code": "demo_service",
                "display_name": "Demo",
                "config": {"welcome": "hi", "timeout": 30},
                "config_version": 3,
                "is_active": True,
            },
        )

    async with client_factory(handler) as client:
        response = await client.register_client("demo_service", "Demo", DemoConfig)

    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/clients/register"
    assert captured["api_key"] == "secret-api-key"
    assert captured["body"]["service_code"] == "demo_service"
    assert captured["body"]["display_name"] == "Demo"
    assert captured["body"]["config_schema"]["properties"]["welcome"]["type"] == "string"
    assert captured["body"]["default_config"] == {"welcome": "Здравствуйте!", "timeout": 60}
    assert response.config_version == 3
    assert response.is_active is True


async def test_run_agent_calls_agent_id_route_without_name_fallback(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["raw_path"] = request.url.raw_path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "agent": "Dental Support",
                "output": "Передаю оператору",
                "session_status": "ESCALATED",
                "escalated": True,
            },
        )

    context = {"channel": "telegram", "service_code": "tg_demo", "user_id": 42}
    async with client_factory(handler) as client:
        response = await client.run_agent(
            17,
            prompt="Нужен человек",
            session_id="tg:tg_demo:42:17",
            client_context=context,
        )

    # Строго по agent_id: имя агента не участвует в маршруте.
    assert captured["path"] == "/api/v1/agents/17/run"
    assert captured["raw_path"] == b"/api/v1/agents/17/run"
    # agent_id больше не передаётся в client_context — он в маршруте.
    assert "agent_id" not in captured["body"]["client_context"]
    assert captured["body"] == {
        "prompt": "Нужен человек",
        "session_id": "tg:tg_demo:42:17",
        "client_context": context,
    }
    assert response.agent == "Dental Support"
    assert response.escalated is True
    assert response.session_status == "ESCALATED"


async def test_release_session(client_factory: Callable[..., AiRunnerClient]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/v1/sessions/tg:tg_demo:42/release"
        return httpx.Response(200, json={"session_id": "tg:tg_demo:42", "status": "ACTIVE"})

    async with client_factory(handler) as client:
        response = await client.release_session("tg:tg_demo:42")

    assert response.status == "ACTIVE"


async def test_escalate_session_created_returns_response(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={
                "escalation_id": 7,
                "session_id": "tg:tg_demo:42:17",
                "agent_id": 17,
                "status": "ESCALATED",
                "reason": "Нужна помощь",
                "urgency": "high",
                "summary": "client_phone: +79991234567",
                "created_at": "2026-01-01T12:00:00Z",
                "already_escalated": False,
            },
        )

    async with client_factory(handler) as client:
        response = await client.escalate_session(
            "tg:tg_demo:42:17",
            agent_id=17,
            reason="Нужна помощь",
            urgency="high",
            summary="client_phone: +79991234567",
        )

    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/sessions/tg:tg_demo:42:17/escalate"
    assert captured["body"] == {
        "agent_id": 17,
        "reason": "Нужна помощь",
        "urgency": "high",
        "summary": "client_phone: +79991234567",
    }
    assert response.escalation_id == 7
    assert response.status == "ESCALATED"
    assert response.already_escalated is False


async def test_escalate_session_ok_returns_already_escalated(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/v1/sessions/s-1/escalate"
        return httpx.Response(
            200,
            json={
                "escalation_id": 9,
                "session_id": "s-1",
                "agent_id": 17,
                "status": "ESCALATED",
                "reason": "Повтор",
                "urgency": "normal",
                "summary": "",
                "created_at": "2026-01-01T12:00:00Z",
                "already_escalated": True,
            },
        )

    async with client_factory(handler) as client:
        response = await client.escalate_session("s-1", agent_id=17, reason="Повтор")

    assert response.escalation_id == 9
    assert response.already_escalated is True


async def test_save_session_message_posts_role_and_content(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={
                "id": 11,
                "session_id": "tg:tg_demo:42",
                "role": "operator",
                "content": "Я на связи",
                "correlation_id": "escalation:7",
                "created_at": "2026-01-01T12:00:00Z",
            },
        )

    async with client_factory(handler) as client:
        saved = await client.save_session_message(
            "tg:tg_demo:42",
            "operator",
            "Я на связи",
            correlation_id="escalation:7",
        )

    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/sessions/tg:tg_demo:42/messages"
    assert captured["body"] == {
        "role": "operator",
        "content": "Я на связи",
        "correlation_id": "escalation:7",
    }
    assert saved.role == "operator"
    assert saved.id == 11


async def test_save_session_message_supports_user_role(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={
                "id": 12,
                "session_id": "tg:tg_demo:42",
                "role": "user",
                "content": "Оператор, вы здесь?",
                "correlation_id": "escalation:7",
                "created_at": "2026-01-01T12:00:00Z",
            },
        )

    async with client_factory(handler) as client:
        saved = await client.save_session_message(
            "tg:tg_demo:42",
            "user",
            "Оператор, вы здесь?",
            correlation_id="escalation:7",
        )

    assert captured["path"] == "/api/v1/sessions/tg:tg_demo:42/messages"
    assert captured["body"] == {
        "role": "user",
        "content": "Оператор, вы здесь?",
        "correlation_id": "escalation:7",
    }
    assert saved.role == "user"


async def test_save_session_message_raises_on_core_error(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "session not found"})

    async with client_factory(handler) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.save_session_message("s-unknown", "system", "Диалог переведён на оператора.")


async def test_retries_on_transient_status(client_factory: Callable[..., AiRunnerClient]) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            return httpx.Response(503, json={"detail": "starting"})
        return httpx.Response(200, json={"session_id": "s-1", "status": "ACTIVE"})

    async with client_factory(handler, max_retries=2) as client:
        response = await client.release_session("s-1")

    assert len(calls) == 2
    assert response.session_id == "s-1"


async def test_retries_on_transport_error(client_factory: Callable[..., AiRunnerClient]) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"session_id": "s-2", "status": "ACTIVE"})

    async with client_factory(handler, max_retries=1) as client:
        response = await client.release_session("s-2")

    assert len(calls) == 2
    assert response.status == "ACTIVE"


async def test_raises_when_retries_exhausted(client_factory: Callable[..., AiRunnerClient]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"detail": "bad gateway"})

    async with client_factory(handler, max_retries=1) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.release_session("s-3")


async def test_non_retryable_status_is_raised_immediately(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(len(calls) + 1)
        return httpx.Response(404, json={"detail": "not found"})

    async with client_factory(handler, max_retries=3) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_client_config("unknown_service")

    assert len(calls) == 1
