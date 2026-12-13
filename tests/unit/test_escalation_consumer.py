"""Тесты консьюмера эскалаций: топология очереди и обработка сообщений."""

from __future__ import annotations

from typing import Any

import pytest
from aio_pika import ExchangeType
from pydantic import SecretStr

from ai_runner_client.escalation_consumer import EscalationConsumer
from ai_runner_client.schemas import EscalationEvent
from fakes import FakeAmqp, FakeConnection, FakeMessage

PAYLOAD: dict[str, Any] = {
    "escalation_id": 42,
    "session_id": "tg:tg_demo:42",
    "service_code": "tg_demo",
    "agent_name": "Dental Support",
    "urgency": "high",
    "reason": "user_request",
    "summary": "Клиент просит человека",
    "client_context": {"channel": "telegram", "user_id": 42},
    "escalated_at": "2026-01-15T10:00:00+00:00",
}


def _consumer(amqp: FakeAmqp, handler: Any, **kwargs: Any) -> EscalationConsumer:
    return EscalationConsumer(
        service_code="tg_demo",
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        on_escalation=handler,
        connect=amqp.connect,
        **kwargs,
    )


async def test_declares_durable_personal_queue() -> None:
    amqp = FakeAmqp()
    handled: list[EscalationEvent] = []

    async def handler(event: EscalationEvent) -> None:
        handled.append(event)

    consumer = _consumer(amqp, handler)
    await consumer.start()

    assert consumer.queue_name == "support.escalation.tg_demo"
    assert amqp.exchange.name == "support.escalations"
    assert amqp.exchange.type == "topic"
    assert amqp.exchange.params["durable"] is True
    assert amqp.queue.name == "support.escalation.tg_demo"
    assert amqp.queue.params["durable"] is True
    assert amqp.queue.params["auto_delete"] is False
    assert amqp.queue.bindings == [("support.escalations", "tg_demo")]
    assert amqp.channel.prefetch_count == 1

    await consumer.stop()
    assert amqp.connection.closed is True


async def test_custom_exchange_name() -> None:
    amqp = FakeAmqp()

    async def handler(event: EscalationEvent) -> None:
        await _noop()

    consumer = _consumer(amqp, handler, exchange_name="custom.escalations")
    await consumer.start()

    assert amqp.exchange.name == "custom.escalations"
    assert amqp.queue.bindings == [("custom.escalations", "tg_demo")]

    await consumer.stop()


async def test_valid_event_is_parsed_and_acked() -> None:
    amqp = FakeAmqp()
    handled: list[EscalationEvent] = []

    async def handler(event: EscalationEvent) -> None:
        handled.append(event)

    consumer = _consumer(amqp, handler)
    await consumer.start()

    message = FakeMessage(PAYLOAD)
    await amqp.consumer(message)

    assert message.acked is True
    assert message.nacked is False
    assert len(handled) == 1
    assert handled[0].escalation_id == 42
    assert handled[0].session_id == "tg:tg_demo:42"
    assert handled[0].urgency == "high"
    assert handled[0].client_context == {"channel": "telegram", "user_id": 42}

    await consumer.stop()


async def test_malformed_payload_is_dropped_without_requeue() -> None:
    amqp = FakeAmqp()
    handled: list[EscalationEvent] = []

    async def handler(event: EscalationEvent) -> None:
        handled.append(event)

    consumer = _consumer(amqp, handler)
    await consumer.start()

    message = FakeMessage(b'{"escalation_id": "not-an-int"')
    await amqp.consumer(message)

    assert message.nacked is True
    assert message.requeue is False
    assert message.acked is False
    assert handled == []

    await consumer.stop()


async def test_handler_failure_requeues_message() -> None:
    amqp = FakeAmqp()

    async def handler(event: EscalationEvent) -> None:
        raise RuntimeError("telegram is unavailable")

    consumer = _consumer(amqp, handler)
    await consumer.start()

    message = FakeMessage(PAYLOAD)
    await amqp.consumer(message)

    assert message.nacked is True
    assert message.requeue is True
    assert message.acked is False

    await consumer.stop()


async def test_prefetch_count_is_configurable() -> None:
    amqp = FakeAmqp()

    async def handler(event: EscalationEvent) -> None:
        await _noop()

    consumer = _consumer(amqp, handler, prefetch_count=5)
    await consumer.start()

    assert amqp.channel.prefetch_count == 5

    await consumer.stop()


async def test_reuses_exchange_declared_by_core() -> None:
    """Топологию ``support.escalations`` объявляет ядро: клиент её не переобъявляет.

    Повторное объявление того же exchange с другими аргументами брокер отклоняет
    (``PRECONDITION_FAILED``), поэтому существующий exchange только проверяется
    passive-запросом.
    """
    amqp = FakeAmqp()
    connection = await amqp.connect("amqp://guest:guest@localhost:5672/")
    core_channel = await connection.channel()
    core_exchange = await core_channel.declare_exchange(
        "support.escalations",
        ExchangeType.TOPIC,
        durable=True,
        arguments={"alternate-exchange": "support.escalations.unrouted"},
    )

    async def handler(event: EscalationEvent) -> None:
        await _noop()

    async def connect(_url: str) -> FakeConnection:
        return connection

    consumer = EscalationConsumer(
        service_code="tg_demo",
        rabbitmq_url=SecretStr("amqp://guest:guest@localhost:5672/"),
        on_escalation=handler,
        connect=connect,
    )
    await consumer.start()

    client_channel = connection.channels[-1]
    assert core_channel.exchanges == [core_exchange]
    # Клиент не объявлял exchange — только забрал существующий и создал свою очередь.
    assert client_channel.exchanges == []
    assert [queue.name for queue in client_channel.queues] == ["support.escalation.tg_demo"]
    assert client_channel.queues[-1].bindings == [("support.escalations", "tg_demo")]

    await consumer.stop()


async def _noop() -> None:
    return None


def test_queue_name_matches_service_code() -> None:
    consumer = EscalationConsumer(
        service_code="web_demo",
        rabbitmq_url="amqp://guest:guest@localhost:5672/",
        on_escalation=_noop,  # type: ignore[arg-type]  # сигнатура не важна для проверки имени
    )
    assert consumer.queue_name == "support.escalation.web_demo"


@pytest.mark.parametrize("service_code", ["tg_dental_bot", "web_dental_widget"])
def test_queue_name_is_scoped_per_service(service_code: str) -> None:
    consumer = EscalationConsumer(
        service_code=service_code,
        rabbitmq_url="amqp://guest:guest@localhost:5672/",
        on_escalation=_noop,  # type: ignore[arg-type]
    )
    assert consumer.queue_name == f"support.escalation.{service_code}"
