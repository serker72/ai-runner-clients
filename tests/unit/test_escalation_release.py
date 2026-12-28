"""Unit-тесты SDK: единый сценарий освобождения сессии и таймеры автовозврата."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from ai_runner_client.escalation_release import (
    EscalationReleaseOutcome,
    EscalationReleaseUseCase,
    ReleaseReason,
)
from ai_runner_client.escalation_timeout import (
    DELAY_QUEUE_EXPIRES_MARGIN_MS,
    EscalationTimeoutBroker,
    EscalationTimeoutMessage,
    TimeoutSessionState,
    decide_timeout_action,
)
from ai_runner_client.session_messages import release_event_text
from fakes import FakeAmqp, FakeMessage

SERVICE_CODE = "web_test_widget"
SESSION_ID = "web:web_test_widget:session-1"
THREAD_ID = "901"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


# --- Фейки портов юзкейса ------------------------------------------------


class FakeStore:
    """Атомарный ``release_if_escalated``: второй вызов получает ``None``."""

    def __init__(self, *, escalated: bool = True, thread_id: str | None = THREAD_ID) -> None:
        self.escalated = escalated
        self.thread_id = thread_id
        self.calls: list[str] = []

    async def release_if_escalated(self, session_id: str) -> EscalationReleaseOutcome | None:
        self.calls.append(session_id)
        if not self.escalated:
            return None
        self.escalated = False
        return EscalationReleaseOutcome(
            status="released",
            session_id=session_id,
            external_thread_id=self.thread_id,
            escalation_id=7,
        )


class FakeCore:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.error: httpx.HTTPError | None = None

    async def release_session(self, session_id: str) -> object:
        if self.error is not None:
            raise self.error
        self.calls.append(session_id)
        return object()


class FakeCloser:
    def __init__(self) -> None:
        self.closed: list[tuple[str, str]] = []
        self.error: Exception | None = None

    async def close_ticket_by_system(self, thread_id: str, reason: ReleaseReason) -> None:
        if self.error is not None:
            raise self.error
        self.closed.append((thread_id, reason))


class FakeNotifier:
    def __init__(self) -> None:
        self.notices: list[tuple[str, str]] = []

    async def notify(self, session_id: str, notice: str) -> None:
        self.notices.append((session_id, notice))


class FakeMessages:
    """Фейк рекордера: запоминает system-события, записанные в историю ядра."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.saved: list[tuple[str, str, str | None]] = []
        self.error = error

    async def save_system(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool:
        if self.error is not None:
            raise self.error
        self.saved.append((session_id, content, correlation_id))
        return True


NOTICES: dict[str, str] = {
    "operator": "Оператор завершил диалог",
    "user_cancel": "Вы отменили вызов оператора",
    "timeout": "Оператор не смог подключиться",
}


def make_use_case(
    *,
    store: FakeStore | None = None,
    core: FakeCore | None = None,
    closer: FakeCloser | None = None,
    notifier: FakeNotifier | None = None,
    messages: FakeMessages | None = None,
) -> tuple[EscalationReleaseUseCase, FakeStore, FakeCore, FakeCloser, FakeNotifier]:
    store = store or FakeStore()
    core = core or FakeCore()
    closer = closer or FakeCloser()
    notifier = notifier or FakeNotifier()
    use_case = EscalationReleaseUseCase(
        store=store,
        core=core,
        closer=closer,
        notifier=notifier,
        notice_resolver=lambda reason: NOTICES[reason],
        service_code=SERVICE_CODE,
        messages=messages,
    )
    return use_case, store, core, closer, notifier


# --- Единый сценарий освобождения ----------------------------------------


async def test_release_closes_ticket_and_notifies_user() -> None:
    use_case, _, core, closer, notifier = make_use_case()

    outcome = await use_case.release(SESSION_ID, "user_cancel")

    assert outcome.status == "released"
    assert outcome.released is True
    assert outcome.external_thread_id == THREAD_ID
    assert outcome.escalation_id == 7
    assert core.calls == [SESSION_ID]
    assert closer.closed == [(THREAD_ID, "user_cancel")]
    assert notifier.notices == [(SESSION_ID, NOTICES["user_cancel"])]


async def test_release_records_system_event_with_escalation_correlation() -> None:
    messages = FakeMessages()
    use_case, _, _, _, _ = make_use_case(messages=messages)

    outcome = await use_case.release(SESSION_ID, "timeout")

    assert outcome.released is True
    assert messages.saved == [
        (SESSION_ID, release_event_text("timeout"), "escalation:7"),
    ]


async def test_release_without_messages_port_skips_system_event() -> None:
    use_case, _, _, _, _ = make_use_case()

    outcome = await use_case.release(SESSION_ID, "operator")

    assert outcome.released is True


async def test_duplicate_release_does_not_record_system_event() -> None:
    messages = FakeMessages()
    use_case, _, _, _, _ = make_use_case(messages=messages)

    await use_case.release(SESSION_ID, "user_cancel")
    await use_case.release(SESSION_ID, "timeout")

    assert len(messages.saved) == 1


async def test_core_failure_does_not_record_system_event() -> None:
    messages = FakeMessages()
    core = FakeCore()
    core.error = httpx.ConnectError("connection refused")
    use_case, _, _, _, _ = make_use_case(core=core, messages=messages)

    outcome = await use_case.release(SESSION_ID, "operator")

    assert outcome.status == "core_failed"
    assert messages.saved == []


async def test_second_release_is_idempotent() -> None:
    use_case, store, core, closer, notifier = make_use_case()

    first = await use_case.release(SESSION_ID, "operator")
    second = await use_case.release(SESSION_ID, "timeout")

    assert first.released is True
    assert second.status == "already_released"
    assert second.released is False
    # Побочные эффекты выполнены ровно один раз.
    assert closer.closed == [(THREAD_ID, "operator")]
    assert notifier.notices == [(SESSION_ID, NOTICES["operator"])]
    assert len(store.calls) == 2
    assert core.calls == [SESSION_ID, SESSION_ID]


async def test_core_failure_keeps_escalation_untouched() -> None:
    core = FakeCore()
    core.error = httpx.ConnectError("ai-runner is down")
    use_case, store, _, closer, notifier = make_use_case(core=core)

    outcome = await use_case.release(SESSION_ID, "timeout")

    assert outcome.status == "core_failed"
    assert outcome.released is False
    assert store.calls == []
    assert store.escalated is True
    assert closer.closed == []
    assert notifier.notices == []


async def test_ticket_close_failure_does_not_block_release() -> None:
    closer = FakeCloser()
    closer.error = RuntimeError("telegram is down")
    use_case, _, _, _, notifier = make_use_case(closer=closer)

    outcome = await use_case.release(SESSION_ID, "user_cancel")

    assert outcome.released is True
    assert notifier.notices == [(SESSION_ID, NOTICES["user_cancel"])]


async def test_release_without_thread_skips_ticket_close() -> None:
    use_case, _, _, closer, notifier = make_use_case(store=FakeStore(thread_id=None))

    outcome = await use_case.release(SESSION_ID, "timeout")

    assert outcome.released is True
    assert closer.closed == []
    assert notifier.notices == [(SESSION_ID, NOTICES["timeout"])]


# --- Решение по созревшему таймеру ---------------------------------------


def make_message(
    *,
    escalation_id: int | None = 7,
    expected_expires_at: datetime = NOW,
) -> EscalationTimeoutMessage:
    return EscalationTimeoutMessage(
        session_id=SESSION_ID,
        service_code=SERVICE_CODE,
        escalation_id=escalation_id,
        expected_expires_at=expected_expires_at,
    )


def test_timeout_released_when_deadline_passed() -> None:
    session = TimeoutSessionState(is_escalated=True, escalation_id=7, escalation_expires_at=NOW)

    action = decide_timeout_action(session=session, message=make_message(), now=NOW)

    assert action.kind == "release"


def test_timeout_ignored_for_unknown_or_closed_session() -> None:
    assert decide_timeout_action(session=None, message=make_message(), now=NOW).kind == "ignore"
    closed = TimeoutSessionState(is_escalated=False, escalation_id=7, escalation_expires_at=NOW)
    assert decide_timeout_action(session=closed, message=make_message(), now=NOW).kind == "ignore"


def test_timeout_ignored_when_autoreturn_disabled() -> None:
    session = TimeoutSessionState(is_escalated=True, escalation_id=7, escalation_expires_at=None)

    action = decide_timeout_action(session=session, message=make_message(), now=NOW)

    assert action.kind == "ignore"


def test_timeout_ignored_for_previous_escalation() -> None:
    session = TimeoutSessionState(is_escalated=True, escalation_id=8, escalation_expires_at=NOW)

    action = decide_timeout_action(session=session, message=make_message(escalation_id=7), now=NOW)

    assert action.kind == "ignore"


def test_timeout_reschedules_when_deadline_is_in_future() -> None:
    future = NOW + timedelta(minutes=5)
    session = TimeoutSessionState(is_escalated=True, escalation_id=7, escalation_expires_at=future)

    action = decide_timeout_action(session=session, message=make_message(expected_expires_at=future), now=NOW)

    assert action.kind == "reschedule"
    assert action.expires_at == future


def test_timeout_ignored_when_newer_timer_exists() -> None:
    future = NOW + timedelta(minutes=5)
    session = TimeoutSessionState(is_escalated=True, escalation_id=7, escalation_expires_at=future)

    action = decide_timeout_action(session=session, message=make_message(expected_expires_at=NOW), now=NOW)

    assert action.kind == "ignore"


# --- Брокер delay-очередей -----------------------------------------------


def make_broker(amqp: FakeAmqp, handled: list[EscalationTimeoutMessage]) -> EscalationTimeoutBroker:
    async def on_timeout(message: EscalationTimeoutMessage) -> None:
        handled.append(message)

    return EscalationTimeoutBroker(
        service_code=SERVICE_CODE,
        rabbitmq_url="amqp://user:pass@rabbitmq:5672/",
        on_timeout=on_timeout,
        connect=amqp.connect,
        clock=lambda: NOW,
    )


async def test_broker_declares_work_queue_and_consumes() -> None:
    amqp = FakeAmqp()
    broker = make_broker(amqp, [])

    await broker.start()

    assert amqp.urls == ["amqp://user:pass@rabbitmq:5672/"]
    assert amqp.channel.prefetch_count == 1
    assert amqp.queue.name == f"support.escalation.timeout.{SERVICE_CODE}"
    assert amqp.queue.params["durable"] is True
    assert amqp.queue.params["auto_delete"] is False
    assert amqp.queue.consumer is not None

    await broker.stop()
    assert amqp.connection.closed is True


async def test_broker_publishes_timer_into_delay_queue_with_dlx() -> None:
    amqp = FakeAmqp()
    broker = make_broker(amqp, [])
    await broker.start()
    expires_at = NOW + timedelta(minutes=2, seconds=1)

    await broker.schedule(session_id=SESSION_ID, escalation_id=7, expected_expires_at=expires_at)

    delay_queue = next(queue for queue in amqp.channel.queues if queue.name.startswith("support.escalation.delay."))
    # 121 секунда округляется вверх до 121s.
    assert delay_queue.name == f"support.escalation.delay.{SERVICE_CODE}.121s"
    assert delay_queue.params["arguments"] == {
        "x-message-ttl": 121_000,
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": f"support.escalation.timeout.{SERVICE_CODE}",
        "x-expires": 121_000 + DELAY_QUEUE_EXPIRES_MARGIN_MS,
    }
    assert delay_queue.consumer is None

    message, routing_key = amqp.channel.published[-1]
    assert routing_key == delay_queue.name
    payload = json.loads(message.body)
    assert payload["session_id"] == SESSION_ID
    assert payload["escalation_id"] == 7
    assert payload["service_code"] == SERVICE_CODE
    assert datetime.fromisoformat(payload["expected_expires_at"]) == expires_at


async def test_broker_reuses_delay_queue_for_same_ttl() -> None:
    amqp = FakeAmqp()
    broker = make_broker(amqp, [])
    await broker.start()
    expires_at = NOW + timedelta(minutes=1)

    await broker.schedule(session_id=SESSION_ID, escalation_id=7, expected_expires_at=expires_at)
    await broker.schedule(session_id="web:other", escalation_id=8, expected_expires_at=expires_at)

    delay_queues = [queue for queue in amqp.channel.queues if queue.name.startswith("support.escalation.delay.")]
    assert len(delay_queues) == 1
    assert len(amqp.channel.published) == 2


async def test_broker_acknowledges_handled_timer() -> None:
    amqp = FakeAmqp()
    handled: list[EscalationTimeoutMessage] = []
    broker = make_broker(amqp, handled)
    await broker.start()
    message = FakeMessage(
        {
            "session_id": SESSION_ID,
            "service_code": SERVICE_CODE,
            "escalation_id": 7,
            "expected_expires_at": NOW.isoformat(),
        }
    )

    await amqp.consumer(message)

    assert message.acked is True
    assert [item.session_id for item in handled] == [SESSION_ID]


async def test_broker_drops_malformed_timer() -> None:
    amqp = FakeAmqp()
    handled: list[EscalationTimeoutMessage] = []
    broker = make_broker(amqp, handled)
    await broker.start()
    message = FakeMessage({"session_id": SESSION_ID})

    await amqp.consumer(message)

    assert message.nacked is True
    assert message.requeue is False
    assert handled == []


async def test_broker_requeues_on_handler_error() -> None:
    amqp = FakeAmqp()

    async def failing(message: EscalationTimeoutMessage) -> None:
        raise RuntimeError("database is down")

    broker = EscalationTimeoutBroker(
        service_code=SERVICE_CODE,
        rabbitmq_url="amqp://user:pass@rabbitmq:5672/",
        on_timeout=failing,
        connect=amqp.connect,
        clock=lambda: NOW,
    )
    await broker.start()
    message = FakeMessage(
        {
            "session_id": SESSION_ID,
            "service_code": SERVICE_CODE,
            "escalation_id": 7,
            "expected_expires_at": NOW.isoformat(),
        }
    )

    await amqp.consumer(message)

    assert message.nacked is True
    assert message.requeue is True


async def test_broker_schedule_requires_started_broker() -> None:
    amqp = FakeAmqp()
    broker = make_broker(amqp, [])

    try:
        await broker.schedule(session_id=SESSION_ID, escalation_id=7, expected_expires_at=NOW)
    except RuntimeError as error:
        assert "not started" in str(error)
    else:  # pragma: no cover - защита от регрессии
        raise AssertionError("schedule must fail before start")


def test_timeout_message_ignores_unknown_fields() -> None:
    payload: dict[str, Any] = {
        "session_id": SESSION_ID,
        "service_code": SERVICE_CODE,
        "expected_expires_at": NOW.isoformat(),
        "unexpected": "ignored",
    }

    message = EscalationTimeoutMessage.model_validate(payload)

    assert message.escalation_id is None
