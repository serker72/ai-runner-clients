"""Консьюмер событий ``agent.scenario_updated`` из RabbitMQ."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from aio_pika import ExchangeType
from aio_pika.abc import AbstractConnection, AbstractIncomingMessage
from pydantic import SecretStr, ValidationError

from ai_runner_client.config_manager import DEFAULT_CONFIG_EXCHANGE, ConnectFactory, default_connect
from ai_runner_client.scenarios import AgentScenarioUpdatedEvent
from ai_runner_client.settings import secret_value

logger = logging.getLogger(__name__)

SCENARIO_UPDATED_ROUTING_KEY = "agent.scenario_updated"

ScenarioEventHandler = Callable[[AgentScenarioUpdatedEvent], Awaitable[None]]


class ScenarioEventConsumer:
    """Слушает routing key ``agent.scenario_updated`` в topic-exchange конфигов клиентов.

    Событие публикуется ядром в durable topic-exchange ``clients.config_updated``
    с ``routing_key = "agent.scenario_updated"`` (broadcast всем сервисам).
    """

    def __init__(
        self,
        *,
        service_code: str,
        rabbitmq_url: SecretStr | str,
        on_event: ScenarioEventHandler,
        exchange_name: str = DEFAULT_CONFIG_EXCHANGE,
        routing_key: str = SCENARIO_UPDATED_ROUTING_KEY,
        connect: ConnectFactory | None = None,
    ) -> None:
        self.service_code = service_code
        self._rabbitmq_url = secret_value(rabbitmq_url)
        self._on_event = on_event
        self._exchange_name = exchange_name
        self._routing_key = routing_key
        self._connect = connect or default_connect
        self._connection: AbstractConnection | None = None

    async def start(self) -> None:
        """Подписывается на ``agent.scenario_updated`` эксклюзивной очередью."""
        self._connection = await self._connect(self._rabbitmq_url)
        channel = await self._connection.channel()
        exchange = await channel.declare_exchange(self._exchange_name, ExchangeType.TOPIC, durable=True)
        queue = await channel.declare_queue("", exclusive=True, auto_delete=True)
        await queue.bind(exchange, routing_key=self._routing_key)
        await queue.consume(self._on_message)
        logger.info(
            "scenario event consumer started",
            extra={"service_code": self.service_code, "routing_key": self._routing_key},
        )

    async def stop(self) -> None:
        """Закрывает AMQP-соединение (эксклюзивная очередь удаляется брокером)."""
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def _on_message(self, message: AbstractIncomingMessage) -> None:
        try:
            event = AgentScenarioUpdatedEvent.model_validate_json(message.body)
        except ValidationError:
            logger.warning(
                "malformed scenario update payload, dropping message",
                extra={"service_code": self.service_code},
            )
            await message.ack()
            return
        try:
            await self._on_event(event)
        except Exception:
            logger.exception(
                "scenario update handling failed, requeueing",
                extra={"service_code": self.service_code, "agent_id": event.agent_id},
            )
            await message.nack(requeue=True)
            return
        await message.ack()


__all__ = ["SCENARIO_UPDATED_ROUTING_KEY", "ScenarioEventConsumer"]
