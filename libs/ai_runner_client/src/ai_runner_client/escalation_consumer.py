"""Консьюмер эскалаций: персональная durable-очередь на сервис."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from aio_pika import ExchangeType
from aio_pika.abc import (
    AbstractChannel,
    AbstractConnection,
    AbstractExchange,
    AbstractIncomingMessage,
)
from aio_pika.exceptions import ChannelNotFoundEntity
from pydantic import SecretStr, ValidationError

from ai_runner_client.config_manager import ConnectFactory, default_connect
from ai_runner_client.schemas import EscalationEvent
from ai_runner_client.settings import secret_value

logger = logging.getLogger(__name__)

DEFAULT_ESCALATION_EXCHANGE = "support.escalations"

EscalationHandler = Callable[[EscalationEvent], Awaitable[None]]


class EscalationConsumer:
    """Слушает ``support.escalations`` и вызывает ``on_escalation`` для своего ``service_code``.

    Гарантии:
      * очередь ``support.escalation.{service_code}`` durable и не удаляется при остановке —
        тикеты не теряются при перезапуске контейнера клиента;
      * битый JSON — ``nack(requeue=False)``, ошибка обработчика — ``nack(requeue=True)``;
      * повторные доставки (*at-least-once*) дедуплицируются на стороне сервиса
        по ``last_escalation_id``.
    """

    def __init__(
        self,
        *,
        service_code: str,
        rabbitmq_url: SecretStr | str,
        on_escalation: EscalationHandler,
        exchange_name: str = DEFAULT_ESCALATION_EXCHANGE,
        connect: ConnectFactory | None = None,
        prefetch_count: int = 1,
    ) -> None:
        self.service_code = service_code
        self.exchange_name = exchange_name
        self.queue_name = f"support.escalation.{service_code}"

        self._rabbitmq_url = secret_value(rabbitmq_url)
        self._on_escalation = on_escalation
        self._connect = connect or default_connect
        self._prefetch_count = prefetch_count
        self._connection: AbstractConnection | None = None
        self._consumer_tag: str | None = None

    async def start(self) -> None:
        """Подключается, получает exchange эскалаций и подписывается на свою очередь."""
        connection = await self._connect(self._rabbitmq_url)
        self._connection = connection
        channel, exchange = await self._open_exchange(connection)
        queue = await channel.declare_queue(self.queue_name, durable=True, auto_delete=False)
        await queue.bind(exchange, routing_key=self.service_code)
        self._consumer_tag = await queue.consume(self._on_message)
        logger.info(
            "escalation consumer started",
            extra={"service_code": self.service_code, "queue": self.queue_name},
        )

    async def _open_exchange(
        self,
        connection: AbstractConnection,
    ) -> tuple[AbstractChannel, AbstractExchange]:
        """Возвращает topic-exchange эскалаций, не переопределяя топологию ядра.

        ``support.escalations`` объявляет ядро ``ai-runner`` — с аргументом
        ``alternate-exchange``. Повторное объявление того же exchange без этого
        аргумента брокер отклоняет (``PRECONDITION_FAILED``), поэтому существующий
        exchange только проверяется passive-запросом, а объявляется лишь тогда,
        когда его нет (чистый брокер, ядро ещё не поднималось).
        """
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=self._prefetch_count)
        try:
            return channel, await channel.get_exchange(self.exchange_name)
        except ChannelNotFoundEntity:
            # Пассивная проверка закрыла канал (404) — объявляем на новом.
            channel = await connection.channel()
            await channel.set_qos(prefetch_count=self._prefetch_count)
            exchange = await channel.declare_exchange(self.exchange_name, ExchangeType.TOPIC, durable=True)
            logger.info(
                "escalation exchange declared",
                extra={"service_code": self.service_code, "exchange": self.exchange_name},
            )
            return channel, exchange

    async def stop(self) -> None:
        """Закрывает соединение; очередь остаётся в брокере до следующего старта."""
        self._consumer_tag = None
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def _on_message(self, message: AbstractIncomingMessage) -> None:
        try:
            event = EscalationEvent.model_validate_json(message.body)
        except ValidationError:
            # model_validate_json бросает ValidationError и на невалидный JSON.
            logger.exception(
                "malformed escalation payload, dropping message",
                extra={"service_code": self.service_code},
            )
            await message.nack(requeue=False)
            return

        try:
            await self._on_escalation(event)
        except Exception:
            logger.exception(
                "escalation handler failed, requeueing",
                extra={
                    "service_code": self.service_code,
                    "session_id": event.session_id,
                    "escalation_id": event.escalation_id,
                },
            )
            await message.nack(requeue=True)
            return

        await message.ack()
        logger.info(
            "escalation handled",
            extra={
                "service_code": self.service_code,
                "session_id": event.session_id,
                "escalation_id": event.escalation_id,
            },
        )
