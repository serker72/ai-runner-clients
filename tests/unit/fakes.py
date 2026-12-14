"""Фейки AMQP-слоя (aio-pika) и сообщений очередей для unit-тестов SDK."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from aio_pika.exceptions import ChannelNotFoundEntity

ConsumerCallback = Callable[[Any], Awaitable[None]]


def _exchange_type_value(exchange_type: Any) -> str:
    return str(getattr(exchange_type, "value", exchange_type))


class FakeMessage:
    """Минимальное входящее сообщение: body, ack, nack."""

    def __init__(self, payload: dict[str, Any] | bytes | str) -> None:
        if isinstance(payload, bytes):
            self.body = payload
        elif isinstance(payload, str):
            self.body = payload.encode("utf-8")
        else:
            self.body = json.dumps(payload).encode("utf-8")
        self.acked: bool = False
        self.nacked: bool = False
        self.requeue: bool | None = None

    async def ack(self) -> None:
        self.acked = True

    async def nack(self, requeue: bool = True) -> None:
        self.nacked = True
        self.requeue = requeue


class FakeExchange:
    def __init__(self, name: str, type_: str, params: dict[str, Any]) -> None:
        self.name = name
        self.type = type_
        self.params = params


class FakeQueue:
    def __init__(self, name: str, params: dict[str, Any]) -> None:
        self.name = name
        self.params = params
        self.bindings: list[tuple[str, str]] = []
        self.consumer: ConsumerCallback | None = None

    async def bind(self, exchange: FakeExchange, routing_key: str = "") -> None:
        self.bindings.append((exchange.name, routing_key))

    async def consume(self, callback: ConsumerCallback, *args: Any, **kwargs: Any) -> str:
        self.consumer = callback
        return "consumer-tag-1"

    async def cancel(self, consumer_tag: str) -> None:
        self.consumer = None


class FakeDefaultExchange:
    """Default exchange: публикация сразу в очередь по ``routing_key``."""

    def __init__(self, channel: FakeChannel) -> None:
        self._channel = channel
        self.name = ""

    async def publish(self, message: Any, routing_key: str = "", **kwargs: Any) -> None:
        self._channel.published.append((message, routing_key))


class FakeChannel:
    def __init__(self, connection: FakeConnection | None = None) -> None:
        self._connection = connection
        # exchange, объявленные именно на этом канале (видимость — как на брокере).
        self.exchanges: list[FakeExchange] = []
        self.queues: list[FakeQueue] = []
        self.published: list[tuple[Any, str]] = []
        self.default_exchange = FakeDefaultExchange(self)
        self.prefetch_count: int | None = None
        self.closed: bool = False

    @property
    def broker_exchanges(self) -> list[FakeExchange]:
        """Exchange видны на всех каналах соединения, как в RabbitMQ."""
        return self._connection.exchanges if self._connection is not None else self.exchanges

    async def set_qos(self, prefetch_count: int = 0, **kwargs: Any) -> None:
        self.prefetch_count = prefetch_count

    async def declare_exchange(
        self,
        name: str,
        type: Any = "direct",
        *,
        durable: bool = False,
        **kwargs: Any,
    ) -> FakeExchange:
        exchange = FakeExchange(name, _exchange_type_value(type), {"durable": durable, **kwargs})
        self.exchanges.append(exchange)
        if self._connection is not None:
            self._connection.exchanges.append(exchange)
        return exchange

    async def get_exchange(self, name: str, *, ensure: bool = True) -> FakeExchange:
        """Пассивная проверка exchange: как и брокер, 404 при отсутствии."""
        for exchange in self.broker_exchanges:
            if exchange.name == name:
                return exchange
        if ensure:
            raise ChannelNotFoundEntity(404, f"NOT_FOUND - no exchange '{name}' in vhost '/'")
        return FakeExchange(name, "topic", {})

    async def declare_queue(
        self,
        name: str,
        *,
        durable: bool = False,
        exclusive: bool = False,
        auto_delete: bool = False,
        **kwargs: Any,
    ) -> FakeQueue:
        queue = FakeQueue(
            name,
            {"durable": durable, "exclusive": exclusive, "auto_delete": auto_delete, **kwargs},
        )
        self.queues.append(queue)
        return queue

    async def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(self) -> None:
        self.channels: list[FakeChannel] = []
        # Exchange живут на уровне брокера: один и тот же объект виден любому каналу.
        self.exchanges: list[FakeExchange] = []
        self.closed: bool = False

    async def channel(self, *args: Any, **kwargs: Any) -> FakeChannel:
        channel = FakeChannel(self)
        self.channels.append(channel)
        return channel

    async def close(self) -> None:
        self.closed = True


class FakeAmqp:
    """Фабрика соединений: ``connect`` подставляется вместо ``aio_pika.connect_robust``."""

    def __init__(self) -> None:
        self.connections: list[FakeConnection] = []
        self.urls: list[str] = []

    async def connect(self, url: str) -> FakeConnection:
        self.urls.append(url)
        connection = FakeConnection()
        self.connections.append(connection)
        return connection

    @property
    def connection(self) -> FakeConnection:
        return self.connections[-1]

    @property
    def channel(self) -> FakeChannel:
        return self.connection.channels[-1]

    @property
    def exchange(self) -> FakeExchange:
        return self.channel.exchanges[-1]

    @property
    def queue(self) -> FakeQueue:
        return self.channel.queues[-1]

    @property
    def consumer(self) -> ConsumerCallback:
        assert self.queue.consumer is not None, "consumer is not registered yet"
        return self.queue.consumer
