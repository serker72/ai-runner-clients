"""Тесты ``AiRunnerClient.get_agent_scenario`` (``httpx.MockTransport``, без сети)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from ai_runner_client.http_client import AiRunnerClient

Handler = Callable[[httpx.Request], httpx.Response]

SCENARIO_PAYLOAD: dict[str, Any] = {
    "version": 1,
    "entry": "main",
    "nodes": {
        "main": {
            "type": "menu",
            "text": "Выберите действие",
            "buttons": [{"id": "ai", "text": "Чат с ИИ", "action": "start_ai_chat"}],
        },
        "done": {"type": "message", "text": "Готово", "action": "start_ai_chat"},
    },
}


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


async def test_get_agent_scenario_200_sends_if_none_match(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["if_none_match"] = request.headers.get("If-None-Match")
        return httpx.Response(
            200,
            headers={"ETag": '"hash-1"'},
            json={
                "agent_id": 17,
                "schema_version": 1,
                "content_hash": "hash-1",
                "updated_at": "2026-01-01T12:00:00Z",
                "scenario": SCENARIO_PAYLOAD,
            },
        )

    async with client_factory(handler) as client:
        result = await client.get_agent_scenario(17, etag="hash-1")

    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/agents/17/scenario"
    assert captured["if_none_match"] == '"hash-1"'
    assert result.status == "ok"
    assert result.data is not None
    assert result.data.agent_id == 17
    assert result.data.content_hash == "hash-1"
    assert result.data.scenario == SCENARIO_PAYLOAD


async def test_get_agent_scenario_without_etag_omits_header(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["if_none_match"] = request.headers.get("If-None-Match")
        return httpx.Response(
            200,
            json={
                "agent_id": 17,
                "schema_version": 1,
                "content_hash": "hash-1",
                "updated_at": "2026-01-01T12:00:00Z",
                "scenario": SCENARIO_PAYLOAD,
            },
        )

    async with client_factory(handler) as client:
        result = await client.get_agent_scenario(17)

    assert captured["if_none_match"] is None
    assert result.status == "ok"


async def test_get_agent_scenario_304_not_modified_without_retries(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(len(calls) + 1)
        return httpx.Response(304)

    async with client_factory(handler, max_retries=3) as client:
        result = await client.get_agent_scenario(17, etag="hash-1")

    assert result.status == "not_modified"
    assert result.data is None
    assert len(calls) == 1


async def test_get_agent_scenario_404_not_found_without_retries(
    client_factory: Callable[..., AiRunnerClient],
) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(len(calls) + 1)
        return httpx.Response(404, json={"detail": "scenario not found"})

    async with client_factory(handler, max_retries=3) as client:
        result = await client.get_agent_scenario(17)

    assert result.status == "not_found"
    assert result.data is None
    assert len(calls) == 1
