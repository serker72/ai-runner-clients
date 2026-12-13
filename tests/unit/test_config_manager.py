"""Тесты менеджера динамического конфига (hot-reload через фейковый AMQP)."""

from __future__ import annotations

from collections import deque
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from ai_runner_client.config_manager import DynamicConfigManager
from ai_runner_client.schemas import ClientConfigResponse
from fakes import FakeAmqp, FakeMessage


class DemoConfig(BaseModel):
    welcome: str = "Старт"
    timeout: int = 60
    mode: str = "single"


class FakeAiRunnerClient:
    """Дак-тайповая замена ``AiRunnerClient`` без сети."""

    def __init__(
        self,
        register_results: list[Any],
        config_results: list[Any] | None = None,
    ) -> None:
        self._register_results = deque(register_results)
        self._config_results = deque(config_results or [])
        self.register_calls = 0
        self.get_calls = 0
        self.registered_config_model: type[BaseModel] | None = None

    async def register_client(
        self,
        service_code: str,
        display_name: str,
        config_model: type[BaseModel],
    ) -> ClientConfigResponse:
        self.register_calls += 1
        self.registered_config_model = config_model
        result = self._register_results.popleft()
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, ClientConfigResponse)
        return result

    async def get_client_config(self, service_code: str) -> ClientConfigResponse:
        self.get_calls += 1
        result = self._config_results.popleft()
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, ClientConfigResponse)
        return result


def _response(
    *,
    config: dict[str, Any] | None = None,
    version: int = 1,
    is_active: bool = True,
) -> ClientConfigResponse:
    return ClientConfigResponse(
        service_code="demo",
        display_name="Demo",
        config=config if config is not None else {"welcome": "Привет", "timeout": 30},
        config_version=version,
        is_active=is_active,
    )


def _manager(client: FakeAiRunnerClient, amqp: FakeAmqp, **kwargs: Any) -> DynamicConfigManager[DemoConfig]:
    return DynamicConfigManager(
        client=client,  # type: ignore[arg-type]  # дак-тайповый фейк для unit-теста
        service_code="demo",
        display_name="Demo",
        config_model=DemoConfig,
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        connect=amqp.connect,
        register_backoff_seconds=0.0,
        **kwargs,
    )


async def test_start_registers_client_and_declares_topology() -> None:
    amqp = FakeAmqp()
    client = FakeAiRunnerClient([_response()])
    manager = _manager(client, amqp)

    await manager.start()

    assert client.register_calls == 1
    assert client.registered_config_model is DemoConfig
    assert isinstance(manager.current_config, DemoConfig)
    assert manager.current_config.welcome == "Привет"
    assert manager.config_version == 1
    assert manager.is_active is True

    assert amqp.urls == ["amqp://guest:guest@localhost:5672/"]
    assert amqp.exchange.name == "clients.config_updated"
    assert amqp.exchange.type == "topic"
    assert amqp.exchange.params["durable"] is True
    assert amqp.queue.params["exclusive"] is True
    assert amqp.queue.params["auto_delete"] is True
    assert amqp.queue.bindings == [("clients.config_updated", "demo")]

    await manager.stop()
    assert amqp.connection.closed is True


async def test_hot_reload_applies_newer_config_version() -> None:
    amqp = FakeAmqp()
    client = FakeAiRunnerClient(
        [_response()],
        [_response(config={"welcome": "Обновлено", "timeout": 15}, version=2, is_active=False)],
    )
    manager = _manager(client, amqp)
    await manager.start()

    message = FakeMessage({"service_code": "demo", "config_version": 2, "is_active": False})
    await amqp.consumer(message)

    assert message.acked is True
    assert client.get_calls == 1
    assert manager.config_version == 2
    assert manager.is_active is False
    assert isinstance(manager.current_config, DemoConfig)
    assert manager.current_config.timeout == 15

    await manager.stop()


async def test_stale_config_version_is_ignored() -> None:
    amqp = FakeAmqp()
    client = FakeAiRunnerClient([_response(version=5)])
    manager = _manager(client, amqp)
    await manager.start()

    message = FakeMessage({"config_version": 4, "is_active": True})
    await amqp.consumer(message)

    assert client.get_calls == 0
    assert manager.config_version == 5
    assert message.acked is True

    await manager.stop()


async def test_is_active_change_triggers_reload_even_for_same_version() -> None:
    amqp = FakeAmqp()
    client = FakeAiRunnerClient(
        [_response(version=5)],
        [_response(version=5, is_active=False)],
    )
    manager = _manager(client, amqp)
    await manager.start()

    message = FakeMessage({"config_version": 5, "is_active": False})
    await amqp.consumer(message)

    assert client.get_calls == 1
    assert manager.is_active is False
    assert message.acked is True

    await manager.stop()


async def test_invalid_config_keeps_previous_valid_version() -> None:
    amqp = FakeAmqp()
    client = FakeAiRunnerClient(
        [_response(config={"welcome": "Старый"}, version=1)],
        [_response(config={"timeout": "not-a-number"}, version=2)],
    )
    manager = _manager(client, amqp)
    await manager.start()

    message = FakeMessage({"config_version": 2, "is_active": True})
    await amqp.consumer(message)

    assert message.acked is True
    assert manager.config_version == 1
    assert isinstance(manager.current_config, DemoConfig)
    assert manager.current_config.welcome == "Старый"

    await manager.stop()


async def test_malformed_update_payload_is_dropped() -> None:
    amqp = FakeAmqp()
    client = FakeAiRunnerClient([_response()])
    manager = _manager(client, amqp)
    await manager.start()

    message = FakeMessage(b"{not-a-json")
    await amqp.consumer(message)

    assert message.nacked is True
    assert message.requeue is False
    assert message.acked is False

    await manager.stop()


async def test_registration_retries_with_backoff() -> None:
    amqp = FakeAmqp()
    transport_error = httpx.ConnectError("ai-runner is starting")
    client = FakeAiRunnerClient([transport_error, transport_error, _response()])
    manager = _manager(client, amqp, register_attempts=3)

    await manager.start()

    assert client.register_calls == 3
    assert manager.config_version == 1

    await manager.stop()


async def test_registration_failure_is_fatal() -> None:
    amqp = FakeAmqp()
    client = FakeAiRunnerClient([httpx.ConnectError("down"), httpx.ConnectError("down")])
    manager = _manager(client, amqp, register_attempts=2)

    with pytest.raises(RuntimeError, match="cannot register client"):
        await manager.start()

    assert client.register_calls == 2
    assert amqp.connections == []
