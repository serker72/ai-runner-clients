"""Автовозврат эскалаций по таймауту неактивности (AMQP TTL + DLX).

Таймер реализован стандартными средствами AMQP 0-9-1 без плагина
``rabbitmq_delayed_message_exchange`` и без фоновых ``asyncio.sleep``:

* рабочая очередь ``support.escalation.timeout.<service_code>`` (durable) — на неё
  подписан консьюмер и в неё же брокер перекладывает «созревшие» таймеры через DLX;
* delay-очередь ``support.escalation.delay.<service_code>.<ttl_sec>s`` — без
  консьюмеров, с ``x-message-ttl`` на уровне очереди (исключает Head-of-Line
  blocking при изменении таймаута в SQLAdmin), ``x-dead-letter-exchange=""``,
  ``x-dead-letter-routing-key`` = имя рабочей очереди и ``x-expires`` для
  автоудаления пустой очереди брокером.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from aio_pika import DeliveryMode, Message
from aio_pika.abc import AbstractChannel, AbstractConnection, AbstractIncomingMessage, AbstractQueue
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from ai_runner_client.config_manager import ConnectFactory, default_connect
from ai_runner_client.settings import secret_value

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_WORK_QUEUE_PREFIX = "support.escalation.timeout."
DEFAULT_TIMEOUT_DELAY_QUEUE_PREFIX = "support.escalation.delay."
#: Запас времени жизни пустой delay-очереди сверх её ``x-message-ttl``.
DELAY_QUEUE_EXPIRES_MARGIN_MS = 60_000


def ensure_aware(value: datetime) -> datetime:
    """Приводит ``datetime`` к timezone-aware UTC (naive считаем UTC)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class EscalationTimeoutMessage(BaseModel):
    """Тело отложенного сообщения-таймера в delay-очереди."""

    model_config = ConfigDict(extra="ignore")

    session_id: str
    service_code: str
    escalation_id: int | None = None
    #: Срок, на который таймер был поставлен (для отсева устаревших сообщений).
    expected_expires_at: datetime


class TimeoutSessionState(BaseModel):
    """Минимальный срез сессии, нужный для решения по таймеру."""

    model_config = ConfigDict(extra="ignore")

    is_escalated: bool
    escalation_id: int | None = None
    escalation_expires_at: datetime | None = None


class TimeoutSessionReader(Protocol):
    """Чтение состояния сессии для консьюмера таймаутов."""

    async def get_timeout_state(self, session_id: str) -> TimeoutSessionState | None: ...


TimeoutActionKind = Literal["ignore", "reschedule", "release"]


@dataclass(frozen=True, slots=True)
class TimeoutAction:
    """Решение по созревшему таймеру."""

    kind: TimeoutActionKind
    #: Актуальный срок сессии: для ``reschedule`` — на него ставится новый таймер.
    expires_at: datetime | None = None


def decide_timeout_action(
    *,
    session: TimeoutSessionState | None,
    message: EscalationTimeoutMessage,
    now: datetime,
) -> TimeoutAction:
    """Определяет, что делать с сообщением из рабочей очереди таймаутов."""
    if session is None or not session.is_escalated:
        return TimeoutAction("ignore")
    if session.escalation_expires_at is None:
        # Автовозврат выключен уже после постановки таймера.
        return TimeoutAction("ignore")
    if (
        session.escalation_id is not None
        and message.escalation_id is not None
        and session.escalation_id != message.escalation_id
    ):
        return TimeoutAction("ignore")

    expires_at = ensure_aware(session.escalation_expires_at)
    if expires_at > ensure_aware(now):
        if ensure_aware(message.expected_expires_at) != expires_at:
            # Более свежий таймер уже поставлен (ответ оператора или hot-reload).
            return TimeoutAction("ignore")
        return TimeoutAction("reschedule", expires_at=expires_at)
    return TimeoutAction("release", expires_at=expires_at)


class EscalationTimer(Protocol):
    """Порт планировщика отложенных таймеров (реализация — ``EscalationTimeoutBroker``)."""

    async def schedule(
        self,
        *,
        session_id: str,
        escalation_id: int | None,
        expected_expires_at: datetime,
    ) -> None: ...


TimeoutHandler = Callable[[EscalationTimeoutMessage], Awaitable[None]]


class EscalationTimeoutBroker:
    """Держит топологию таймеров сервиса и публикует/принимает отложенные сообщения."""

    def __init__(
        self,
        *,
        service_code: str,
        rabbitmq_url: SecretStr | str,
        on_timeout: TimeoutHandler,
        work_queue_prefix: str = DEFAULT_TIMEOUT_WORK_QUEUE_PREFIX,
        delay_queue_prefix: str = DEFAULT_TIMEOUT_DELAY_QUEUE_PREFIX,
        connect: ConnectFactory | None = None,
        prefetch_count: int = 1,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.service_code = service_code
        self.work_queue_name = f"{work_queue_prefix}{service_code}"
        self._delay_queue_prefix = f"{delay_queue_prefix}{service_code}."

        self._rabbitmq_url = secret_value(rabbitmq_url)
        self._on_timeout = on_timeout
        self._connect = connect or default_connect
        self._prefetch_count = prefetch_count
        self._clock = clock or (lambda: datetime.now(UTC))

        self._connection: AbstractConnection | None = None
        self._channel: AbstractChannel | None = None
        self._delay_queues: dict[int, AbstractQueue] = {}
        self._consumer_tag: str | None = None

    def delay_queue_name(self, ttl_sec: int) -> str:
        """Имя delay-очереди для конкретной длительности таймера."""
        return f"{self._delay_queue_prefix}{ttl_sec}s"

    async def start(self) -> None:
        """Объявляет рабочую очередь таймаутов и подписывает на неё консьюмер."""
        connection = await self._connect(self._rabbitmq_url)
        self._connection = connection
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=self._prefetch_count)
        self._channel = channel
        queue = await channel.declare_queue(self.work_queue_name, durable=True, auto_delete=False)
        self._consumer_tag = await queue.consume(self._on_message)
        logger.info(
            "escalation timeout consumer started",
            extra={"service_code": self.service_code, "queue": self.work_queue_name},
        )

    async def stop(self) -> None:
        """Закрывает соединение; рабочая очередь остаётся в брокере."""
        self._consumer_tag = None
        self._delay_queues.clear()
        self._channel = None
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def schedule(
        self,
        *,
        session_id: str,
        escalation_id: int | None,
        expected_expires_at: datetime,
    ) -> None:
        """Публикует persistent-таймер на остаток времени до ``expected_expires_at``."""
        if self._channel is None:
            raise RuntimeError("escalation timeout broker is not started")
        expires_at = ensure_aware(expected_expires_at)
        ttl_sec = max(1, math.ceil((expires_at - self._clock()).total_seconds()))
        queue = await self._delay_queue(ttl_sec)
        payload = EscalationTimeoutMessage(
            session_id=session_id,
            service_code=self.service_code,
            escalation_id=escalation_id,
            expected_expires_at=expires_at,
        )
        message = Message(
            body=payload.model_dump_json().encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
        )
        await self._channel.default_exchange.publish(message, routing_key=queue.name)
        logger.info(
            "escalation timeout scheduled",
            extra={
                "service_code": self.service_code,
                "session_id": session_id,
                "escalation_id": escalation_id,
                "ttl_sec": ttl_sec,
            },
        )

    async def _delay_queue(self, ttl_sec: int) -> AbstractQueue:
        cached = self._delay_queues.get(ttl_sec)
        if cached is not None:
            return cached
        assert self._channel is not None  # проверено в ``schedule``
        queue = await self._channel.declare_queue(
            self.delay_queue_name(ttl_sec),
            durable=True,
            auto_delete=False,
            arguments={
                "x-message-ttl": ttl_sec * 1000,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": self.work_queue_name,
                "x-expires": ttl_sec * 1000 + DELAY_QUEUE_EXPIRES_MARGIN_MS,
            },
        )
        self._delay_queues[ttl_sec] = queue
        return queue

    async def _on_message(self, message: AbstractIncomingMessage) -> None:
        try:
            payload = EscalationTimeoutMessage.model_validate_json(message.body)
        except ValidationError:
            logger.exception(
                "malformed escalation timeout payload, dropping message",
                extra={"service_code": self.service_code},
            )
            await message.nack(requeue=False)
            return

        try:
            await self._on_timeout(payload)
        except Exception:
            logger.exception(
                "escalation timeout handler failed, requeueing",
                extra={
                    "service_code": self.service_code,
                    "session_id": payload.session_id,
                    "escalation_id": payload.escalation_id,
                },
            )
            await message.nack(requeue=True)
            return

        await message.ack()
        logger.info(
            "escalation timeout handled",
            extra={
                "service_code": self.service_code,
                "session_id": payload.session_id,
                "escalation_id": payload.escalation_id,
            },
        )


__all__ = [
    "DEFAULT_TIMEOUT_DELAY_QUEUE_PREFIX",
    "DEFAULT_TIMEOUT_WORK_QUEUE_PREFIX",
    "DELAY_QUEUE_EXPIRES_MARGIN_MS",
    "EscalationTimeoutBroker",
    "EscalationTimeoutMessage",
    "EscalationTimer",
    "TimeoutAction",
    "TimeoutActionKind",
    "TimeoutSessionReader",
    "TimeoutSessionState",
    "decide_timeout_action",
    "ensure_aware",
]
