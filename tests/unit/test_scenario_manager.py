"""Тесты ``DynamicScenarioManager``, связки с конфигом и консьюмера ``agent.scenario_updated``."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from ai_runner_client.config_manager import DynamicConfigManager
from ai_runner_client.scenario_consumer import SCENARIO_UPDATED_ROUTING_KEY, ScenarioEventConsumer
from ai_runner_client.scenario_manager import DynamicScenarioManager
from ai_runner_client.scenarios import (
    AgentScenarioResponse,
    AgentScenarioUpdatedEvent,
    CachedAgentScenario,
    ScenarioFetchResult,
)
from ai_runner_client.schemas import ClientConfigResponse
from fakes import FakeAmqp, FakeMessage

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def scenario_dict(*, extra_channel: bool = False) -> dict[str, Any]:
    menu_channels: dict[str, Any] = {
        "telegram": {"layout": "inline", "columns": 2},
        "web": {"layout": "chips"},
    }
    if extra_channel:
        menu_channels["max"] = {"layout": "buttons"}
    return {
        "version": 1,
        "entry": "main",
        "nodes": {
            "main": {
                "type": "menu",
                "text": "Выберите действие",
                "buttons": [{"id": "ai", "text": "Чат с ИИ", "action": "start_ai_chat"}],
                "channels": menu_channels,
            },
            "phone": {
                "type": "input",
                "text": "Ваш телефон",
                "input_type": "phone",
                "save_as": "phone",
                "next": "done",
                "channels": {"telegram": {"offer_contact_button": True}, "web": {"layout": "chips"}},
            },
            "done": {"type": "message", "text": "Готово", "action": "start_ai_chat"},
            "booking": {
                "type": "builtin_flow",
                "flow": "yclients_booking",
                "on_complete": "done",
                "on_cancel": "main",
            },
        },
    }


def ok_result(
    agent_id: int = 1,
    *,
    content_hash: str = "hash-1",
    scenario: dict[str, Any] | None = None,
) -> ScenarioFetchResult:
    return ScenarioFetchResult(
        status="ok",
        data=AgentScenarioResponse(
            agent_id=agent_id,
            schema_version=1,
            content_hash=content_hash,
            updated_at=NOW,
            scenario=scenario if scenario is not None else scenario_dict(),
        ),
    )


class FakeScenarioClient:
    """Дак-тайповая замена ``AiRunnerClient`` для сценариев (без сети)."""

    def __init__(self, results: dict[int, list[Any]] | None = None) -> None:
        self._results = {agent_id: deque(items) for agent_id, items in (results or {}).items()}
        self.calls: list[tuple[int, str | None]] = []

    async def get_agent_scenario(self, agent_id: int, *, etag: str | None = None) -> ScenarioFetchResult:
        self.calls.append((agent_id, etag))
        queue = self._results.get(agent_id)
        if not queue:
            return ScenarioFetchResult(status="not_found")
        result = queue.popleft()
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, ScenarioFetchResult)
        return result


def _manager(client: FakeScenarioClient, **kwargs: Any) -> DynamicScenarioManager:
    return DynamicScenarioManager(client=client, **kwargs)  # type: ignore[arg-type]  # дак-тайповый фейк


async def test_sync_agents_loads_removes_and_isolates_failures() -> None:
    client = FakeScenarioClient(
        {
            1: [ok_result(1), ScenarioFetchResult(status="not_modified")],
            2: [httpx.ConnectError("down")],
            3: [ok_result(3, content_hash="hash-3")],
        }
    )
    manager = _manager(client)

    await manager.sync_agents([1, 2, 3])

    assert manager.get(1) is not None
    assert manager.get(2) is None
    assert manager.get(3) is not None
    assert [call[0] for call in client.calls] == [1, 2, 3]

    await manager.sync_agents([1])

    assert manager.get(3) is None
    assert manager.get(1) is not None


async def test_get_returns_scenario_from_memory_without_io() -> None:
    client = FakeScenarioClient({1: [ok_result(1)]})
    manager = _manager(client)
    await manager.sync_agents([1])
    client.calls.clear()

    cached = manager.get(1)

    assert cached is not None
    assert cached.agent_id == 1
    assert cached.content_hash == "hash-1"
    assert client.calls == []


async def test_not_modified_keeps_cache_and_sends_etag() -> None:
    client = FakeScenarioClient(
        {
            1: [
                ok_result(1),
                ScenarioFetchResult(status="not_modified"),
            ]
        }
    )
    manager = _manager(client)
    await manager.sync_agents([1])
    first = manager.get(1)

    refreshed = await manager.refresh_agent(1)

    assert client.calls[-1] == (1, "hash-1")
    assert refreshed is first
    assert manager.get(1) is first


async def test_not_found_removes_scenario_from_cache() -> None:
    client = FakeScenarioClient(
        {
            1: [
                ok_result(1),
                ScenarioFetchResult(status="not_found"),
            ]
        }
    )
    manager = _manager(client)
    await manager.sync_agents([1])

    result = await manager.refresh_agent(1)

    assert result is None
    assert manager.get(1) is None


async def test_validation_error_keeps_previous_valid_version() -> None:
    client = FakeScenarioClient(
        {
            1: [
                ok_result(1),
                ok_result(1, content_hash="hash-bad", scenario={"version": 1, "entry": "main", "nodes": {}}),
            ]
        }
    )
    manager = _manager(client)
    await manager.sync_agents([1])

    await manager.refresh_agent(1)

    cached = manager.get(1)
    assert cached is not None
    assert cached.content_hash == "hash-1"


async def test_network_error_keeps_previous_valid_version() -> None:
    client = FakeScenarioClient(
        {
            1: [
                ok_result(1),
                httpx.ConnectError("connection refused"),
            ]
        }
    )
    manager = _manager(client)
    await manager.sync_agents([1])

    await manager.refresh_agent(1)

    cached = manager.get(1)
    assert cached is not None
    assert cached.content_hash == "hash-1"


async def test_unknown_channel_in_channels_block_is_ignored() -> None:
    client = FakeScenarioClient({1: [ok_result(1, scenario=scenario_dict(extra_channel=True))]})
    manager = _manager(client)

    await manager.sync_agents([1])

    cached = manager.get(1)
    assert cached is not None
    assert cached.scenario.entry == "main"


async def test_on_updated_callback_is_called_on_reload() -> None:
    updated: list[CachedAgentScenario] = []

    async def on_updated(entry: CachedAgentScenario) -> None:
        updated.append(entry)

    client = FakeScenarioClient({1: [ok_result(1)]})
    manager = _manager(client, on_updated=on_updated)

    await manager.sync_agents([1])

    assert [entry.agent_id for entry in updated] == [1]


async def test_handle_event_ignores_untracked_agent() -> None:
    client = FakeScenarioClient({1: [ok_result(1)]})
    manager = _manager(client)
    await manager.sync_agents([1])
    client.calls.clear()

    await manager.handle_event(
        AgentScenarioUpdatedEvent(
            event="agent.scenario_updated",
            agent_id=2,
            is_active=True,
            content_hash="hash-2",
            updated_at=NOW,
        )
    )

    assert client.calls == []


async def test_handle_event_deactivation_removes_cache_without_http() -> None:
    client = FakeScenarioClient({1: [ok_result(1)]})
    manager = _manager(client)
    await manager.sync_agents([1])
    client.calls.clear()

    await manager.handle_event(
        AgentScenarioUpdatedEvent(
            event="agent.scenario_updated",
            agent_id=1,
            is_active=False,
            content_hash=None,
            updated_at=NOW,
        )
    )

    assert manager.get(1) is None
    assert client.calls == []


async def test_handle_event_same_content_hash_is_skipped() -> None:
    client = FakeScenarioClient({1: [ok_result(1, content_hash="hash-1")]})
    manager = _manager(client)
    await manager.sync_agents([1])
    client.calls.clear()

    await manager.handle_event(
        AgentScenarioUpdatedEvent(
            event="agent.scenario_updated",
            agent_id=1,
            is_active=True,
            content_hash="hash-1",
            updated_at=NOW,
        )
    )

    assert client.calls == []
    assert manager.get(1) is not None


async def test_handle_event_new_content_hash_refreshes_agent() -> None:
    client = FakeScenarioClient(
        {
            1: [
                ok_result(1, content_hash="hash-1"),
                ok_result(1, content_hash="hash-2"),
            ]
        }
    )
    manager = _manager(client)
    await manager.sync_agents([1])
    client.calls.clear()

    await manager.handle_event(
        AgentScenarioUpdatedEvent(
            event="agent.scenario_updated",
            agent_id=1,
            is_active=True,
            content_hash="hash-2",
            updated_at=NOW,
        )
    )

    assert client.calls == [(1, "hash-1")]
    cached = manager.get(1)
    assert cached is not None
    assert cached.content_hash == "hash-2"


class DemoConfig(BaseModel):
    default_agent_id: int | None = None
    available_agents: list[int] = []


class FakeConfigClient:
    def __init__(
        self,
        register_response: ClientConfigResponse,
        config_responses: list[ClientConfigResponse] | None = None,
    ) -> None:
        self._register_response = register_response
        self._config_responses = deque(config_responses or [])

    async def register_client(
        self,
        service_code: str,
        display_name: str,
        config_model: type[BaseModel],
    ) -> ClientConfigResponse:
        return self._register_response

    async def get_client_config(self, service_code: str) -> ClientConfigResponse:
        return self._config_responses.popleft()


def _config_response(config: dict[str, Any], version: int) -> ClientConfigResponse:
    return ClientConfigResponse(
        service_code="demo",
        display_name="Demo",
        config=config,
        config_version=version,
        is_active=True,
    )


async def test_config_reload_hook_syncs_scenario_manager() -> None:
    amqp = FakeAmqp()
    scenario_client = FakeScenarioClient(
        {
            5: [ok_result(5)],
            7: [ok_result(7, content_hash="hash-7")],
            8: [ok_result(8, content_hash="hash-8")],
        }
    )
    scenario_manager = _manager(scenario_client)
    config_client = FakeConfigClient(
        _config_response({"default_agent_id": 5, "available_agents": [7]}, version=1),
        [_config_response({"default_agent_id": 8, "available_agents": []}, version=2)],
    )

    async def on_reloaded(config: DemoConfig) -> None:
        ids = list(config.available_agents)
        if config.default_agent_id is not None:
            ids.append(config.default_agent_id)
        await scenario_manager.sync_agents(ids)

    config_manager = DynamicConfigManager[DemoConfig](
        client=config_client,  # type: ignore[arg-type]  # дак-тайповый фейк
        service_code="demo",
        display_name="Demo",
        config_model=DemoConfig,
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        connect=amqp.connect,
        register_backoff_seconds=0.0,
        on_reloaded=on_reloaded,
    )

    await config_manager.start()

    # Первая загрузка конфига на старте прогревает кэш сценариев.
    assert scenario_manager.get(5) is not None
    assert scenario_manager.get(7) is not None

    message = FakeMessage({"service_code": "demo", "config_version": 2, "is_active": True})
    await amqp.consumer(message)

    assert message.acked is True
    assert scenario_manager.get(5) is None
    assert scenario_manager.get(7) is None
    assert scenario_manager.get(8) is not None

    await config_manager.stop()


async def test_scenario_consumer_declares_topology() -> None:
    amqp = FakeAmqp()

    async def handler(event: AgentScenarioUpdatedEvent) -> None:
        return None

    consumer = ScenarioEventConsumer(
        service_code="demo",
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        on_event=handler,
        connect=amqp.connect,
    )
    await consumer.start()

    assert amqp.exchange.name == "clients.config_updated"
    assert amqp.exchange.type == "topic"
    assert amqp.exchange.params["durable"] is True
    assert amqp.queue.params["exclusive"] is True
    assert amqp.queue.params["auto_delete"] is True
    assert amqp.queue.bindings == [("clients.config_updated", SCENARIO_UPDATED_ROUTING_KEY)]
    assert SCENARIO_UPDATED_ROUTING_KEY == "agent.scenario_updated"

    await consumer.stop()
    assert amqp.connection.closed is True


async def test_scenario_consumer_parses_valid_event_and_acks() -> None:
    amqp = FakeAmqp()
    handled: list[AgentScenarioUpdatedEvent] = []

    async def handler(event: AgentScenarioUpdatedEvent) -> None:
        handled.append(event)

    consumer = ScenarioEventConsumer(
        service_code="demo",
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        on_event=handler,
        connect=amqp.connect,
    )
    await consumer.start()

    message = FakeMessage(
        {
            "event": "agent.scenario_updated",
            "agent_id": 17,
            "is_active": True,
            "content_hash": "hash-17",
            "updated_at": "2026-01-01T12:00:00+00:00",
        }
    )
    await amqp.consumer(message)

    assert message.acked is True
    assert message.nacked is False
    assert len(handled) == 1
    assert handled[0].agent_id == 17
    assert handled[0].content_hash == "hash-17"

    await consumer.stop()


async def test_scenario_consumer_drops_malformed_payload_with_ack(
    caplog: pytest.LogCaptureFixture,
) -> None:
    amqp = FakeAmqp()
    handled: list[AgentScenarioUpdatedEvent] = []

    async def handler(event: AgentScenarioUpdatedEvent) -> None:
        handled.append(event)

    consumer = ScenarioEventConsumer(
        service_code="demo",
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        on_event=handler,
        connect=amqp.connect,
    )
    await consumer.start()

    with caplog.at_level("WARNING"):
        message = FakeMessage(b'{"event": "unknown", "agent_id": "not-an-int"}')
        await amqp.consumer(message)

    assert message.acked is True
    assert message.nacked is False
    assert handled == []
    assert any("malformed scenario update payload" in record.getMessage() for record in caplog.records)

    await consumer.stop()


async def test_scenario_consumer_requeues_on_handler_failure() -> None:
    amqp = FakeAmqp()

    async def handler(event: AgentScenarioUpdatedEvent) -> None:
        raise RuntimeError("boom")

    consumer = ScenarioEventConsumer(
        service_code="demo",
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        on_event=handler,
        connect=amqp.connect,
    )
    await consumer.start()

    message = FakeMessage(
        {
            "event": "agent.scenario_updated",
            "agent_id": 17,
            "is_active": True,
            "content_hash": None,
            "updated_at": "2026-01-01T12:00:00+00:00",
        }
    )
    await amqp.consumer(message)

    assert message.nacked is True
    assert message.requeue is True
    assert message.acked is False

    await consumer.stop()
