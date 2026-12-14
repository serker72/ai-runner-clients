"""Unit-тесты обработчиков ``tg_universal_bot`` (без сети, БД и Telegram API)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from ai_runner_client.schemas import EscalationEvent, RunResponse, SessionStatusResponse
from tg_universal_bot.bot_config import AgentOption, TelegramBotConfig
from tg_universal_bot.formatting import escape_html, split_text
from tg_universal_bot.handlers.operator import OperatorHandlers, release_callback_data
from tg_universal_bot.handlers.user import UserContext, UserHandlers, build_session_id
from tg_universal_bot.repository import SessionSnapshot

SERVICE_CODE = "tg_test_bot"
OPERATOR_CHAT_ID = -1001234567890
USER_ID = 42
CHAT_ID = 42
SESSION_ID = build_session_id(SERVICE_CODE, USER_ID, "Dental Support")


# --- Фейки инфраструктуры -------------------------------------------------


class FakeConfigManager:
    """Заменяет ``DynamicConfigManager``: конфиг и флаг активности из теста."""

    def __init__(self, config: TelegramBotConfig, *, is_active: bool = True) -> None:
        self.current_config = config
        self.is_active = is_active


@dataclass
class SentMessage:
    chat_id: int
    text: str
    thread_id: int | None = None


@dataclass
class SentCard:
    chat_id: int
    text: str
    thread_id: int | None
    callback_text: str
    callback_data: str


class FakeGateway:
    """Записывает все вызовы Telegram Bot API вместо реальной сети."""

    def __init__(self) -> None:
        self.messages: list[SentMessage] = []
        self.html_messages: list[SentMessage] = []
        self.typing: list[int] = []
        self.topics: list[tuple[int, str]] = []
        self.cards: list[SentCard] = []
        self.agent_choices: list[tuple[int, list[AgentOption], str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.closed_topics: list[tuple[int, int]] = []
        self.answers: list[tuple[str, str]] = []
        self._next_message_id = 700
        self._next_topic_id = 900

    async def send_text(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        self.messages.append(SentMessage(chat_id=chat_id, text=text, thread_id=thread_id))
        self._next_message_id += 1
        return self._next_message_id

    async def send_html(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        self.html_messages.append(SentMessage(chat_id=chat_id, text=text, thread_id=thread_id))
        self._next_message_id += 1
        return self._next_message_id

    async def send_typing(self, chat_id: int) -> None:
        self.typing.append(chat_id)

    async def send_agent_choice(
        self,
        chat_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        thread_id: int | None = None,
    ) -> int:
        self.agent_choices.append((chat_id, list(agents), text))
        self._next_message_id += 1
        return self._next_message_id

    async def create_topic(self, chat_id: int, name: str) -> int | None:
        self.topics.append((chat_id, name))
        self._next_topic_id += 1
        return self._next_topic_id

    async def send_card(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None,
        callback_text: str,
        callback_data: str,
    ) -> int:
        self.cards.append(
            SentCard(
                chat_id=chat_id,
                text=text,
                thread_id=thread_id,
                callback_text=callback_text,
                callback_data=callback_data,
            )
        )
        self._next_message_id += 1
        return self._next_message_id

    async def edit_card(self, chat_id: int, message_id: int, text: str) -> None:
        self.edited.append((chat_id, message_id, text))

    async def close_topic(self, chat_id: int, thread_id: int) -> None:
        self.closed_topics.append((chat_id, thread_id))

    async def answer_callback(self, callback_query_id: str, text: str) -> None:
        self.answers.append((callback_query_id, text))


class FakeAgentRunner:
    """Фейк ``AiRunnerClient``: пишет вызовы и возвращает заготовленный ответ."""

    def __init__(self, response: RunResponse | None = None) -> None:
        self.response = response or RunResponse(
            agent="Dental Support",
            output="Ответ агента",
            session_status="active",
        )
        self.run_calls: list[dict[str, Any]] = []
        self.release_calls: list[str] = []
        self.raise_on_run: httpx.HTTPError | None = None
        self.raise_on_release: httpx.HTTPError | None = None

    async def run_agent(
        self,
        agent_name: str,
        prompt: str,
        session_id: str,
        client_context: dict[str, Any] | None = None,
    ) -> RunResponse:
        if self.raise_on_run is not None:
            raise self.raise_on_run
        self.run_calls.append(
            {
                "agent_name": agent_name,
                "prompt": prompt,
                "session_id": session_id,
                "client_context": client_context,
            }
        )
        return self.response

    async def release_session(self, session_id: str) -> SessionStatusResponse:
        if self.raise_on_release is not None:
            raise self.raise_on_release
        self.release_calls.append(session_id)
        return SessionStatusResponse(session_id=session_id, status="released")


class FakeSessionRepository:
    """In-memory копия ``tg_bot.user_sessions`` с семантикой ``last_escalation_id``."""

    def __init__(self) -> None:
        self._by_user: dict[int, SessionSnapshot] = {}
        self.mark_calls: list[tuple[str, int | None, int]] = []

    async def get_or_create_session(
        self,
        *,
        user_id: int,
        chat_id: int,
        service_code: str,
        default_agent: str,
        session_id: str,
    ) -> SessionSnapshot:
        existing = self._by_user.get(user_id)
        if existing is not None:
            return existing
        snapshot = SessionSnapshot(
            user_id=user_id,
            chat_id=chat_id,
            service_code=service_code,
            active_agent=default_agent,
            session_id=session_id,
            is_escalated=False,
            topic_id=None,
            last_escalation_id=None,
        )
        self._by_user[user_id] = snapshot
        return snapshot

    async def get_session_by_session_id(self, session_id: str) -> SessionSnapshot | None:
        return next((row for row in self._by_user.values() if row.session_id == session_id), None)

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None:
        return next((row for row in self._by_user.values() if row.topic_id == topic_id), None)

    async def set_active_agent(self, *, user_id: int, agent: str, session_id: str) -> SessionSnapshot:
        row = replace(self._by_user[user_id], active_agent=agent, session_id=session_id)
        self._by_user[user_id] = row
        return row

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None:
        self._update(session_id, is_escalated=is_escalated)

    async def mark_escalated(self, session_id: str, *, topic_id: int | None, escalation_id: int) -> None:
        self.mark_calls.append((session_id, topic_id, escalation_id))
        row = self._find(session_id)
        last = row.last_escalation_id
        self._update(
            session_id,
            is_escalated=True,
            topic_id=topic_id,
            last_escalation_id=escalation_id if last is None or escalation_id >= last else last,
        )

    async def clear_escalation(self, session_id: str) -> None:
        self._update(session_id, is_escalated=False, topic_id=None)

    def _find(self, session_id: str) -> SessionSnapshot:
        row = next((row for row in self._by_user.values() if row.session_id == session_id), None)
        assert row is not None, f"session {session_id!r} is missing"
        return row

    def _update(self, session_id: str, **changes: Any) -> None:
        row = self._find(session_id)
        self._by_user[row.user_id] = replace(row, **changes)


# --- Обвязка тестов -------------------------------------------------------


@dataclass
class BotFixture:
    user_handlers: UserHandlers
    operator_handlers: OperatorHandlers
    repository: FakeSessionRepository
    gateway: FakeGateway
    ai_runner: FakeAgentRunner
    config_manager: FakeConfigManager
    context: UserContext


def make_config(**overrides: Any) -> TelegramBotConfig:
    payload: dict[str, Any] = {
        "mode": "single",
        "default_agent": "Dental Support",
        "operator_chat_id": OPERATOR_CHAT_ID,
    }
    payload.update(overrides)
    return TelegramBotConfig(**payload)


def make_fixture(
    *,
    config: TelegramBotConfig | None = None,
    is_active: bool = True,
    response: RunResponse | None = None,
) -> BotFixture:
    config_manager = FakeConfigManager(config or make_config(), is_active=is_active)
    repository = FakeSessionRepository()
    gateway = FakeGateway()
    ai_runner = FakeAgentRunner(response)
    user_handlers = UserHandlers(
        config_manager=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        gateway=gateway,
        service_code=SERVICE_CODE,
    )
    operator_handlers = OperatorHandlers(
        config_manager=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        gateway=gateway,
        service_code=SERVICE_CODE,
    )
    context = UserContext(
        user_id=USER_ID,
        chat_id=CHAT_ID,
        username="ivan",
        full_name="Иван Петров",
    )
    return BotFixture(
        user_handlers=user_handlers,
        operator_handlers=operator_handlers,
        repository=repository,
        gateway=gateway,
        ai_runner=ai_runner,
        config_manager=config_manager,
        context=context,
    )


async def open_session(fixture: BotFixture) -> SessionSnapshot:
    return await fixture.repository.get_or_create_session(
        user_id=USER_ID,
        chat_id=CHAT_ID,
        service_code=SERVICE_CODE,
        default_agent="Dental Support",
        session_id=SESSION_ID,
    )


def make_event(escalation_id: int = 7) -> EscalationEvent:
    return EscalationEvent(
        escalation_id=escalation_id,
        session_id=SESSION_ID,
        service_code=SERVICE_CODE,
        agent_name="Dental Support",
        urgency="high",
        reason="Нужен живой оператор",
        summary="Пациент хочет изменить запись",
        client_context={"channel": "telegram", "full_name": "Иван Петров", "username": "ivan"},
        escalated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


# --- ACTIVE ---------------------------------------------------------------


async def test_active_message_is_routed_to_ai_runner() -> None:
    fixture = make_fixture()

    await fixture.user_handlers.on_message(fixture.context, "Здравствуйте")

    assert fixture.ai_runner.run_calls == [
        {
            "agent_name": "Dental Support",
            "prompt": "Здравствуйте",
            "session_id": SESSION_ID,
            "client_context": {
                "channel": "telegram",
                "service_code": SERVICE_CODE,
                "chat_id": CHAT_ID,
                "user_id": USER_ID,
                "username": "ivan",
                "full_name": "Иван Петров",
            },
        }
    ]
    assert fixture.gateway.typing == [CHAT_ID]
    assert [message.text for message in fixture.gateway.messages] == ["Ответ агента"]
    assert fixture.gateway.messages[0].thread_id is None


async def test_inactive_config_answers_maintenance_without_ai_call() -> None:
    config = make_config(maintenance_message="Профилактика до 15:00")
    fixture = make_fixture(config=config, is_active=False)

    await fixture.user_handlers.on_message(fixture.context, "Есть кто?")

    assert fixture.ai_runner.run_calls == []
    assert [message.text for message in fixture.gateway.messages] == ["Профилактика до 15:00"]


async def test_escalated_flag_from_ai_runner_marks_session() -> None:
    fixture = make_fixture(
        response=RunResponse(
            agent="Dental Support",
            output="Подключаю оператора",
            session_status="escalated",
            escalated=True,
        )
    )

    await fixture.user_handlers.on_message(fixture.context, "Хочу к человеку")

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is True


async def test_multi_mode_switch_updates_session_id() -> None:
    config = make_config(
        mode="multi",
        available_agents=[
            AgentOption(agent_name="Dental Support", title="Стоматология"),
            AgentOption(agent_name="Sales Bot", title="Продажи"),
        ],
    )
    fixture = make_fixture(config=config)
    await open_session(fixture)

    await fixture.user_handlers.on_start(fixture.context)
    assert fixture.gateway.agent_choices[0][1][1].agent_name == "Sales Bot"

    selected = await fixture.user_handlers.on_agent_selected(fixture.context, "Sales Bot")

    assert selected is True
    session = await fixture.repository.get_session_by_session_id(build_session_id(SERVICE_CODE, USER_ID, "Sales Bot"))
    assert session is not None
    assert session.active_agent == "Sales Bot"


# --- ESCALATED ------------------------------------------------------------


async def test_escalated_message_is_forwarded_to_operator_topic() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.repository.mark_escalated(SESSION_ID, topic_id=555, escalation_id=7)

    await fixture.user_handlers.on_message(fixture.context, "Оператор, вы здесь?")

    assert fixture.ai_runner.run_calls == []
    assert len(fixture.gateway.html_messages) == 1
    forwarded = fixture.gateway.html_messages[0]
    assert forwarded.chat_id == OPERATOR_CHAT_ID
    assert forwarded.thread_id == 555
    assert "Оператор, вы здесь?" in forwarded.text
    assert "Пользователь:" in forwarded.text
    assert "Оператор:</b>" not in forwarded.text


# --- Эскалации из RabbitMQ ------------------------------------------------


async def test_escalation_creates_topic_and_card_with_id() -> None:
    fixture = make_fixture()
    await open_session(fixture)

    await fixture.operator_handlers.handle_escalation(make_event(7))

    assert fixture.gateway.topics == [(OPERATOR_CHAT_ID, "✈️ [TG] 🔴 #7 [high] Иван Петров")]
    assert len(fixture.gateway.cards) == 1
    card = fixture.gateway.cards[0]
    assert card.chat_id == OPERATOR_CHAT_ID
    assert card.thread_id == 901
    assert "#7" in card.text
    assert "Dental Support" in card.text
    assert card.callback_data == release_callback_data(SESSION_ID)
    assert "Вернуть диалог боту" in card.callback_text

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is True
    assert session.topic_id == 901
    assert session.last_escalation_id == 7


async def test_repeated_escalation_event_is_idempotent() -> None:
    fixture = make_fixture()
    await open_session(fixture)

    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.operator_handlers.handle_escalation(make_event(5))

    assert len(fixture.gateway.topics) == 1
    assert len(fixture.gateway.cards) == 1
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.last_escalation_id == 7


async def test_escalation_reuses_open_topic() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.repository.mark_escalated(SESSION_ID, topic_id=555, escalation_id=3)

    await fixture.operator_handlers.handle_escalation(make_event(8))

    assert fixture.gateway.topics == []
    assert fixture.gateway.cards[0].thread_id == 555


# --- Возврат диалога боту -------------------------------------------------


async def test_release_returns_dialog_to_bot_and_keeps_last_escalation_id() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id

    released = await fixture.operator_handlers.on_release(
        SESSION_ID,
        message_id=701,
        callback_query_id="callback-1",
    )

    assert released is True
    assert fixture.ai_runner.release_calls == [SESSION_ID]
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert session.topic_id is None
    # last_escalation_id сохраняется: повторная доставка того же события игнорируется.
    assert session.last_escalation_id == 7

    assert fixture.gateway.closed_topics == [(OPERATOR_CHAT_ID, topic_id)]
    assert fixture.gateway.edited[0][:2] == (OPERATOR_CHAT_ID, 701)
    assert "закрыт" in fixture.gateway.edited[0][2]
    assert fixture.gateway.messages[-1].chat_id == CHAT_ID
    assert fixture.gateway.messages[-1].text == "Оператор завершил диалог. Виртуальный ассистент снова на связи!"
    assert fixture.gateway.answers == [("callback-1", "Диалог возвращён боту")]

    # Повторный EscalationEvent с тем же id после release не создаёт новый топик.
    await fixture.operator_handlers.handle_escalation(make_event(7))
    assert len(fixture.gateway.topics) == 1


async def test_release_failure_keeps_escalation() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    fixture.ai_runner.raise_on_release = httpx.ConnectError("ai-runner is down")

    released = await fixture.operator_handlers.on_release(SESSION_ID, callback_query_id="callback-2")

    assert released is False
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is True
    assert fixture.gateway.answers == [("callback-2", "Не удалось вернуть диалог. Попробуйте ещё раз.")]


# --- Сторона оператора ----------------------------------------------------


async def test_operator_message_is_relayed_only_for_own_topic() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None

    assert await fixture.operator_handlers.on_operator_message(topic_id, "Я на связи") is True
    assert fixture.gateway.html_messages[-1].chat_id == CHAT_ID
    assert "Я на связи" in fixture.gateway.html_messages[-1].text
    assert "<b>Оператор:</b>" in fixture.gateway.html_messages[-1].text

    assert await fixture.operator_handlers.on_operator_message(999_999, "Чужой топик") is False
    assert len(fixture.gateway.html_messages) == 1


async def test_message_to_operator_topic_uses_forum_thread() -> None:
    config = make_config(use_forum_topics=False)
    fixture = make_fixture(config=config)
    await open_session(fixture)

    await fixture.operator_handlers.handle_escalation(make_event(7))

    assert fixture.gateway.topics == []
    assert fixture.gateway.cards[0].thread_id is None


# --- Вспомогательные функции ---------------------------------------------


def test_split_text_respects_limit() -> None:
    parts = split_text("а" * 5000, limit=1000)

    assert len(parts) == 5
    assert all(len(part) <= 1000 for part in parts)


def test_escape_html_neutralizes_markup() -> None:
    assert escape_html("<script>") == "&lt;script&gt;"
