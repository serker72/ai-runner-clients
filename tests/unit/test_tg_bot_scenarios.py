"""Unit-тесты интеграции YAML-сценариев в ``tg_universal_bot`` (без сети и БД)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from ai_runner_client.scenario_engine import EscalateAction, ScenarioState
from ai_runner_client.scenarios import AgentScenarioDefinition, CachedAgentScenario
from ai_runner_client.schemas import EscalateSessionResponse, RunResponse, SessionStatusResponse
from ai_runner_client.session_messages import SessionMessageRecorder
from tg_universal_bot.bot_config import AgentOption, TelegramBotConfig
from tg_universal_bot.handlers.user import UserContext, UserHandlers
from tg_universal_bot.ports import InlineButtonSpec, ReplyButtonSpec
from tg_universal_bot.repository import SessionSnapshot, build_session_id
from tg_universal_bot.scenario_renderer import parse_scenario_callback, scenario_button_callback_data

SERVICE_CODE = "tg_test_bot"
USER_ID = 42
CHAT_ID = 42
AGENT_ID = 303
SESSION_ID = build_session_id(SERVICE_CODE, USER_ID, "Dental Support", AGENT_ID)
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_cached(definition: dict[str, Any], *, agent_id: int = AGENT_ID) -> CachedAgentScenario:
    return CachedAgentScenario(
        agent_id=agent_id,
        schema_version=1,
        content_hash="hash-1",
        updated_at=NOW,
        scenario=AgentScenarioDefinition.model_validate(definition),
    )


def menu_scenario() -> dict[str, Any]:
    return {
        "version": 1,
        "entry": "root",
        "nodes": {
            "root": {
                "type": "menu",
                "text": "Главное меню",
                "buttons": [
                    {"id": "book", "text": "Записаться", "next": "ask_phone"},
                    {"id": "ask", "text": "Задать вопрос", "action": "start_ai_chat"},
                    {"id": "site", "text": "Сайт", "action": "open_url", "url": "https://example.com"},
                ],
            },
            "ask_phone": {
                "type": "input",
                "text": "Введите телефон",
                "input_type": "phone",
                "save_as": "client_phone",
                "next": "confirm",
                "cancel_next": "root",
                "channels": {
                    "telegram": {
                        "offer_contact_button": True,
                        "contact_button_text": "Отправить телефон",
                    }
                },
            },
            "confirm": {
                "type": "message",
                "text": "Спасибо, {client_phone}!",
                "action": "start_ai_chat",
            },
        },
    }


class FakeConfigManager:
    def __init__(self, config: TelegramBotConfig, *, is_active: bool = True) -> None:
        self.current_config = config
        self.is_active = is_active


class FakeScenarioProvider:
    def __init__(self, scenarios: dict[int, CachedAgentScenario] | None = None) -> None:
        self._scenarios = scenarios or {}

    def get(self, agent_id: int) -> CachedAgentScenario | None:
        return self._scenarios.get(agent_id)


@dataclass
class KeyboardCall:
    chat_id: int
    text: str
    inline_rows: list[list[InlineButtonSpec]] | None
    reply_rows: list[list[ReplyButtonSpec]] | None
    remove_reply_keyboard: bool


class FakeGateway:
    def __init__(self) -> None:
        self.texts: list[tuple[int, str]] = []
        self.htmls: list[tuple[int, str]] = []
        self.keyboards: list[KeyboardCall] = []
        self.answers: list[tuple[str, str | None]] = []
        self.typing: list[int] = []
        self.cancel_choices: list[tuple[int, str, str]] = []
        self.topics: list[tuple[int, str]] = []
        self.cards: list[dict[str, Any]] = []
        self._next_id = 100

    async def send_text(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        self.texts.append((chat_id, text))
        self._next_id += 1
        return self._next_id

    async def send_html(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        self.htmls.append((chat_id, text))
        self._next_id += 1
        return self._next_id

    async def send_html_with_keyboard(
        self,
        chat_id: int,
        text: str,
        *,
        inline_rows: Sequence[Sequence[InlineButtonSpec]] | None = None,
        reply_rows: Sequence[Sequence[ReplyButtonSpec]] | None = None,
        remove_reply_keyboard: bool = False,
        thread_id: int | None = None,
    ) -> int:
        self.keyboards.append(
            KeyboardCall(
                chat_id=chat_id,
                text=text,
                inline_rows=[list(row) for row in inline_rows] if inline_rows is not None else None,
                reply_rows=[list(row) for row in reply_rows] if reply_rows is not None else None,
                remove_reply_keyboard=remove_reply_keyboard,
            )
        )
        self._next_id += 1
        return self._next_id

    async def send_typing(self, chat_id: int) -> None:
        self.typing.append(chat_id)

    async def send_agent_choice(
        self,
        chat_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        thread_id: int | None = None,
        active_agent: str | None = None,
    ) -> int:
        self._next_id += 1
        return self._next_id

    async def edit_agent_choice(
        self,
        chat_id: int,
        message_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        active_agent: str | None = None,
    ) -> None:
        return None

    async def send_cancel_choice(self, chat_id: int, text: str, *, callback_data: str) -> int:
        self.cancel_choices.append((chat_id, text, callback_data))
        self._next_id += 1
        return self._next_id

    async def clear_keyboard(self, chat_id: int, message_id: int) -> None:
        return None

    async def create_topic(self, chat_id: int, name: str) -> int | None:
        self.topics.append((chat_id, name))
        return 1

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
            {
                "chat_id": chat_id,
                "text": text,
                "thread_id": thread_id,
                "callback_text": callback_text,
                "callback_data": callback_data,
            }
        )
        self._next_id += 1
        return self._next_id

    async def edit_card(self, chat_id: int, message_id: int, text: str) -> None:
        return None

    async def close_card(self, chat_id: int, message_id: int, text: str) -> None:
        return None

    async def close_topic(self, chat_id: int, thread_id: int) -> None:
        return None

    async def answer_callback(self, callback_query_id: str, text: str | None = None) -> None:
        self.answers.append((callback_query_id, text))


class FakeAgentRunner:
    def __init__(self, *, escalated: bool = False) -> None:
        self.run_calls: list[dict[str, Any]] = []
        self.release_calls: list[str] = []
        self.escalate_calls: list[dict[str, Any]] = []
        self.raise_on_escalate: httpx.HTTPError | None = None
        self.escalate_response: EscalateSessionResponse | None = None
        self.escalated = escalated

    async def run_agent(
        self,
        agent_id: int,
        prompt: str,
        session_id: str,
        client_context: dict[str, Any] | None = None,
    ) -> RunResponse:
        self.run_calls.append(
            {
                "agent_id": agent_id,
                "prompt": prompt,
                "session_id": session_id,
                "client_context": client_context,
            }
        )
        return RunResponse(
            agent="Dental Support",
            output="Ответ агента",
            session_status="active",
            escalated=self.escalated,
        )

    async def release_session(self, session_id: str) -> SessionStatusResponse:
        self.release_calls.append(session_id)
        return SessionStatusResponse(session_id=session_id, status="released")

    async def escalate_session(
        self,
        session_id: str,
        *,
        agent_id: int,
        reason: str,
        urgency: str = "normal",
        summary: str = "",
    ) -> EscalateSessionResponse:
        if self.raise_on_escalate is not None:
            raise self.raise_on_escalate
        self.escalate_calls.append(
            {
                "session_id": session_id,
                "agent_id": agent_id,
                "reason": reason,
                "urgency": urgency,
                "summary": summary,
            }
        )
        if self.escalate_response is not None:
            return self.escalate_response
        return EscalateSessionResponse(
            escalation_id=77,
            session_id=session_id,
            agent_id=agent_id,
            status="ESCALATED",
            reason=reason,
            urgency=urgency,
            summary=summary,
            created_at=NOW,
        )


class FakeSessionRepository:
    """In-memory реализация ``SessionRepository`` для сценарных тестов."""

    def __init__(self) -> None:
        self.sessions: dict[str, SessionSnapshot] = {}
        self._user_active: dict[int, str] = {}
        self.scenario_calls: list[tuple[str, ScenarioState | None]] = []
        self.escalated_calls: list[tuple[str, bool]] = []
        self.mark_calls: list[tuple[str, int | None, int]] = []

    def seed(self, snapshot: SessionSnapshot) -> None:
        self.sessions[snapshot.session_id] = snapshot
        self._user_active[snapshot.user_id] = snapshot.session_id

    def _new_snapshot(
        self,
        *,
        user_id: int,
        chat_id: int,
        service_code: str,
        active_agent: str,
        session_id: str,
        agent_id: int | None,
    ) -> SessionSnapshot:
        return SessionSnapshot(
            user_id=user_id,
            chat_id=chat_id,
            service_code=service_code,
            active_agent=active_agent,
            session_id=session_id,
            is_escalated=False,
            topic_id=None,
            last_escalation_id=None,
            agent_id=agent_id,
            active_agent_id=agent_id,
        )

    async def get_or_create_session(
        self,
        *,
        user_id: int,
        chat_id: int,
        service_code: str,
        default_agent: str,
        session_id: str,
        default_agent_id: int | None = None,
    ) -> SessionSnapshot:
        active_id = self._user_active.get(user_id)
        if active_id is not None and active_id in self.sessions:
            return self.sessions[active_id]
        snapshot = self._new_snapshot(
            user_id=user_id,
            chat_id=chat_id,
            service_code=service_code,
            active_agent=default_agent,
            session_id=session_id,
            agent_id=default_agent_id,
        )
        self.seed(snapshot)
        return snapshot

    async def get_session_by_session_id(self, session_id: str) -> SessionSnapshot | None:
        return self.sessions.get(session_id)

    async def get_session_by_user_id(self, user_id: int) -> SessionSnapshot | None:
        active_id = self._user_active.get(user_id)
        return self.sessions.get(active_id) if active_id else None

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None:
        return next((row for row in self.sessions.values() if row.topic_id == topic_id), None)

    async def get_escalated_session_by_escalation_id(self, escalation_id: int) -> SessionSnapshot | None:
        return next(
            (row for row in self.sessions.values() if row.is_escalated and row.last_escalation_id == escalation_id),
            None,
        )

    async def set_active_agent(
        self,
        *,
        user_id: int,
        agent: str,
        session_id: str,
        agent_id: int | None = None,
    ) -> SessionSnapshot:
        existing = self.sessions.get(session_id)
        if existing is None:
            existing = self._new_snapshot(
                user_id=user_id,
                chat_id=CHAT_ID,
                service_code=SERVICE_CODE,
                active_agent=agent,
                session_id=session_id,
                agent_id=agent_id,
            )
            self.sessions[session_id] = existing
        self._user_active[user_id] = session_id
        return existing

    async def ensure_agent_id(
        self,
        *,
        session_id: str,
        agent_id: int,
        agent_name: str | None = None,
    ) -> SessionSnapshot | None:
        return self.sessions.get(session_id)

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None:
        self.escalated_calls.append((session_id, is_escalated))
        row = self.sessions[session_id]
        self.sessions[session_id] = replace(row, is_escalated=is_escalated)

    async def set_scenario_state(self, session_id: str, state: ScenarioState | None) -> None:
        self.scenario_calls.append((session_id, state))
        row = self.sessions.get(session_id)
        if row is not None:
            self.sessions[session_id] = replace(row, scenario_state=state)

    async def set_cancel_message_id(self, session_id: str, message_id: int | None) -> None:
        return None

    async def touch_activity(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        return None

    async def touch_escalation(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        return None

    async def mark_escalated(
        self,
        session_id: str,
        *,
        topic_id: int | None,
        escalation_id: int,
        timeout_minutes: int | None = None,
    ) -> datetime | None:
        self.mark_calls.append((session_id, topic_id, escalation_id))
        row = self.sessions[session_id]
        self.sessions[session_id] = replace(
            row,
            is_escalated=True,
            topic_id=topic_id,
            last_escalation_id=escalation_id,
        )
        return None

    async def clear_escalation(self, session_id: str) -> None:
        return None

    async def set_escalation_expires_at(self, session_id: str, expires_at: datetime | None) -> None:
        return None

    async def get_timeout_state(self, session_id: str) -> Any:
        return None

    async def get_escalated_sessions(self, *, service_code: str | None = None) -> list[SessionSnapshot]:
        return []

    async def release_if_escalated(self, session_id: str) -> Any:
        return None


class FakeMessageCore:
    """Фейк ``AiRunnerClient.save_session_message`` под реальным рекордером SDK."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str | None]] = []

    async def save_session_message(
        self,
        session_id: str,
        role: str,
        content: str,
        correlation_id: str | None = None,
    ) -> object:
        self.calls.append((session_id, role, content, correlation_id))
        return object()


def build_handlers(
    *,
    scenario: dict[str, Any] | None = None,
    config: TelegramBotConfig | None = None,
    runner: FakeAgentRunner | None = None,
    messages: SessionMessageRecorder | None = None,
) -> tuple[UserHandlers, FakeGateway, FakeSessionRepository, FakeAgentRunner, FakeScenarioProvider]:
    config = config or TelegramBotConfig(
        default_agent="Dental Support",
        default_agent_id=AGENT_ID,
        operator_chat_id=-1001234567890,
    )
    gateway = FakeGateway()
    repository = FakeSessionRepository()
    runner = runner or FakeAgentRunner()
    scenarios = FakeScenarioProvider({AGENT_ID: make_cached(scenario)} if scenario is not None else None)
    handlers = UserHandlers(
        config_manager=FakeConfigManager(config),
        repository=repository,
        ai_runner=runner,
        gateway=gateway,
        service_code=SERVICE_CODE,
        scenario_provider=scenarios,
        messages=messages,
    )
    return handlers, gateway, repository, runner, scenarios


CTX = UserContext(user_id=USER_ID, chat_id=CHAT_ID, full_name="Иван")


class TestEntryPoints:
    async def test_start_without_scenario_keeps_welcome(self) -> None:
        handlers, gateway, _, _, _ = build_handlers()
        await handlers.on_start(CTX)
        assert gateway.texts == [(CHAT_ID, "Здравствуйте! Чем я могу помочь?")]
        assert gateway.keyboards == []

    async def test_start_with_scenario_starts_menu(self) -> None:
        handlers, gateway, repository, _, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        assert gateway.texts == []
        assert len(gateway.keyboards) == 1
        call = gateway.keyboards[0]
        assert call.inline_rows is not None
        assert [spec.text for row in call.inline_rows for spec in row] == ["Записаться", "Задать вопрос", "Сайт"]
        assert repository.sessions[SESSION_ID].scenario_state is not None
        assert repository.sessions[SESSION_ID].scenario_state.current_node_id == "root"

    async def test_menu_without_scenario_reports_absence(self) -> None:
        handlers, gateway, _, _, _ = build_handlers()
        await handlers.on_menu(CTX)
        assert gateway.texts[-1][1] == "У этого ассистента нет меню. Задайте вопрос в чате."

    async def test_menu_with_scenario_starts_menu(self) -> None:
        handlers, gateway, repository, _, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_menu(CTX)
        assert len(gateway.keyboards) == 1
        assert repository.sessions[SESSION_ID].scenario_state is not None


class TestInlineRendering:
    async def test_inline_columns_open_url_and_web_app(self) -> None:
        definition = {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "channels": {"telegram": {"layout": "inline", "columns": 2}},
                    "buttons": [
                        {"id": "a", "text": "A", "next": "root"},
                        {"id": "b", "text": "B", "next": "root"},
                        {"id": "c", "text": "C", "action": "open_url", "url": "https://example.com"},
                        {
                            "id": "d",
                            "text": "D",
                            "action": "open_url",
                            "url": "https://example.org",
                            "channels": {"telegram": {"open_as": "web_app"}},
                        },
                    ],
                }
            },
        }
        handlers, gateway, _, _, _ = build_handlers(scenario=definition)
        await handlers.on_start(CTX)
        call = gateway.keyboards[0]
        assert call.inline_rows is not None
        assert [len(row) for row in call.inline_rows] == [2, 2]
        flat = [spec for row in call.inline_rows for spec in row]
        assert flat[0].callback_data == "sc:1:0"
        assert flat[2].url == "https://example.com/"
        assert flat[3].web_app_url == "https://example.org/"

    async def test_callback_data_fits_64_bytes_with_long_ids(self) -> None:
        long_node = "n" * 64
        long_button = "b" * 64
        definition = {
            "version": 1,
            "entry": long_node,
            "nodes": {
                long_node: {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [{"id": long_button, "text": "Кнопка", "next": long_node}],
                }
            },
        }
        handlers, gateway, _, _, _ = build_handlers(scenario=definition)
        await handlers.on_start(CTX)
        flat = [spec for row in gateway.keyboards[0].inline_rows for spec in row]
        assert flat[0].callback_data is not None
        assert len(flat[0].callback_data.encode("utf-8")) <= 64
        assert flat[0].callback_data == scenario_button_callback_data(1, 0)
        assert parse_scenario_callback(flat[0].callback_data) == (1, 0)


class TestCallbacks:
    async def test_stale_step_seq_is_rejected_and_answered(self) -> None:
        handlers, gateway, repository, _, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        before = repository.sessions[SESSION_ID].scenario_state
        assert before is not None
        await handlers.on_scenario_button(CTX, step_seq=99, button_index=0, callback_query_id="cq1")
        assert gateway.answers == [("cq1", "Меню обновилось, выберите актуальный вариант")]
        assert repository.sessions[SESSION_ID].scenario_state == before

    async def test_button_click_transitions_to_input(self) -> None:
        handlers, gateway, repository, _, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        await handlers.on_scenario_button(CTX, step_seq=1, button_index=0, callback_query_id="cq1")
        assert gateway.answers == [("cq1", None)]
        state = repository.sessions[SESSION_ID].scenario_state
        assert state is not None
        assert state.current_node_id == "ask_phone"
        assert state.step_seq == 2
        call = gateway.keyboards[-1]
        assert call.reply_rows is not None
        assert call.reply_rows[0][0].request_contact is True
        assert call.reply_rows[0][0].text == "Отправить телефон"
        assert call.reply_rows[1][0].text == "Отмена"

    async def test_callback_answered_when_escalated(self) -> None:
        handlers, gateway, repository, _, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        repository.sessions[SESSION_ID] = replace(repository.sessions[SESSION_ID], is_escalated=True)
        await handlers.on_scenario_button(CTX, step_seq=1, button_index=0, callback_query_id="cq1")
        assert gateway.answers == [("cq1", "Диалог ведёт оператор")]

    async def test_inline_cancel_clears_input(self) -> None:
        definition = {
            "version": 1,
            "entry": "ask",
            "nodes": {
                "ask": {
                    "type": "input",
                    "text": "Введите имя",
                    "save_as": "name",
                    "next": "done",
                    "cancel_next": "root",
                },
                "done": {"type": "message", "text": "Готово", "action": "start_ai_chat"},
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [{"id": "a", "text": "A", "action": "start_ai_chat"}],
                },
            },
        }
        handlers, gateway, repository, _, _ = build_handlers(scenario=definition)
        await handlers.on_start(CTX)
        state = repository.sessions[SESSION_ID].scenario_state
        assert state is not None
        assert state.step_seq == 1
        await handlers.on_scenario_cancel(CTX, step_seq=1, callback_query_id="cq2")
        assert gateway.answers == [("cq2", None)]
        state = repository.sessions[SESSION_ID].scenario_state
        assert state is not None
        assert state.current_node_id == "root"


class TestMessageRouting:
    async def test_reply_menu_selected_by_text(self) -> None:
        definition = {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "channels": {"telegram": {"layout": "reply"}},
                    "buttons": [
                        {"id": "book", "text": "Записаться", "next": "done"},
                        {"id": "ask", "text": "Спросить", "action": "start_ai_chat"},
                    ],
                },
                "done": {"type": "message", "text": "Готово", "action": "start_ai_chat"},
            },
        }
        handlers, gateway, repository, runner, _ = build_handlers(scenario=definition)
        await handlers.on_start(CTX)
        call = gateway.keyboards[0]
        assert call.reply_rows is not None
        assert [spec.text for row in call.reply_rows for spec in row] == ["Записаться", "Спросить"]

        await handlers.on_message(CTX, "Записаться")
        assert repository.sessions[SESSION_ID].scenario_state is None
        assert any("Готово" in call.text for call in gateway.keyboards)
        assert gateway.keyboards[-1].remove_reply_keyboard is True
        assert runner.run_calls == []

    async def test_inline_menu_free_text_reminds_without_breaking_state(self) -> None:
        handlers, gateway, repository, runner, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        state_before = repository.sessions[SESSION_ID].scenario_state
        await handlers.on_message(CTX, "просто текст")
        assert repository.sessions[SESSION_ID].scenario_state == state_before
        assert runner.run_calls == []
        assert "выберите пункт меню" in gateway.texts[-1][1]

    async def test_contact_phone_input_and_keyboard_removal(self) -> None:
        handlers, gateway, repository, _, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        await handlers.on_scenario_button(CTX, step_seq=1, button_index=0, callback_query_id="cq1")
        await handlers.on_message(CTX, "[Контакт]", contact_phone="+79991234567")
        state = repository.sessions[SESSION_ID].scenario_state
        # После message с action=start_ai_chat сценарий завершён.
        assert state is None
        assert any("Спасибо, +79991234567!" in call.text for call in gateway.keyboards)
        assert gateway.keyboards[-1].remove_reply_keyboard is True

    async def test_escalated_session_ignores_scenario(self) -> None:
        handlers, gateway, repository, runner, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        state_before = repository.sessions[SESSION_ID].scenario_state
        repository.sessions[SESSION_ID] = replace(
            repository.sessions[SESSION_ID],
            is_escalated=True,
            topic_id=555,
            last_escalation_id=7,
        )
        await handlers.on_message(CTX, "Привет оператору")
        assert runner.run_calls == []
        # Сообщение ушло в операторский чат, состояние сценария не изменилось.
        assert any("Привет оператору" in text for _, text in gateway.htmls)
        assert repository.sessions[SESSION_ID].scenario_state == state_before

    async def test_start_ai_chat_clears_state_and_next_message_goes_to_runner(self) -> None:
        handlers, gateway, repository, runner, _ = build_handlers(scenario=menu_scenario())
        await handlers.on_start(CTX)
        await handlers.on_scenario_button(CTX, step_seq=1, button_index=1, callback_query_id="cq1")
        assert repository.sessions[SESSION_ID].scenario_state is None
        # Новых сообщений с клавиатурой нет: осталось только стартовое inline-меню.
        assert len(gateway.keyboards) == 1

        await handlers.on_message(CTX, "Вопрос ассистенту")
        assert len(runner.run_calls) == 1
        assert runner.run_calls[0]["prompt"] == "Вопрос ассистенту"

    async def test_escalate_action_calls_escalate_session_and_creates_ticket(self) -> None:
        definition = {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [
                        {
                            "id": "op",
                            "text": "Оператор",
                            "action": "escalate",
                            "reason": "Нужна помощь",
                            "urgency": "high",
                        }
                    ],
                }
            },
        }
        core = FakeMessageCore()
        handlers, gateway, repository, runner, _ = build_handlers(
            scenario=definition,
            messages=SessionMessageRecorder(core=core, service_code=SERVICE_CODE),
        )
        await handlers.on_start(CTX)
        await handlers.on_scenario_button(CTX, step_seq=1, button_index=0, callback_query_id="cq1")

        assert runner.run_calls == []
        assert runner.escalate_calls == [
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "reason": "Нужна помощь",
                "urgency": "high",
                "summary": "",
            }
        ]
        # Системное сообщение об эскалации пишет ai-runner, бот его не дублирует.
        assert core.calls == []
        session = repository.sessions[SESSION_ID]
        assert session.scenario_state is None
        assert session.is_escalated is True
        assert session.last_escalation_id == 77
        assert len(gateway.cards) == 1
        card = gateway.cards[0]
        assert card["chat_id"] == -1001234567890
        assert "#77" in card["text"]
        assert "Нужна помощь" in card["text"]
        assert "high" in card["text"]
        assert len(gateway.topics) == 1

    async def test_escalate_action_passes_summary_and_removes_reply_keyboard(self) -> None:
        definition = {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "channels": {"telegram": {"layout": "reply"}},
                    "buttons": [{"id": "book", "text": "Записаться", "next": "ask_phone"}],
                },
                "ask_phone": {
                    "type": "input",
                    "text": "Введите телефон",
                    "input_type": "phone",
                    "save_as": "client_phone",
                    "next": "confirm",
                    "channels": {"telegram": {"offer_contact_button": True}},
                },
                "confirm": {
                    "type": "message",
                    "text": "Готово",
                    "action": "escalate",
                    "reason": "Клиент {client_phone} просит оператора",
                    "urgency": "critical",
                },
            },
        }
        handlers, gateway, repository, runner, _ = build_handlers(scenario=definition)
        await handlers.on_start(CTX)
        await handlers.on_scenario_button(CTX, step_seq=1, button_index=0, callback_query_id="cq1")
        await handlers.on_message(CTX, "[Контакт]", contact_phone="+79991234567")

        assert runner.run_calls == []
        assert runner.escalate_calls == [
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "reason": "Клиент +79991234567 просит оператора",
                "urgency": "critical",
                "summary": "client_phone: +79991234567",
            }
        ]
        assert repository.sessions[SESSION_ID].is_escalated is True
        assert any(call.remove_reply_keyboard for call in gateway.keyboards)

    async def test_escalate_already_escalated_same_id_does_not_duplicate_ticket(self) -> None:
        handlers, gateway, repository, runner, _ = build_handlers(scenario=menu_scenario())
        state = ScenarioState(agent_id=AGENT_ID, scenario_hash="hash-1", current_node_id="root")
        session = SessionSnapshot(
            user_id=USER_ID,
            chat_id=CHAT_ID,
            service_code=SERVICE_CODE,
            active_agent="Dental Support",
            session_id=SESSION_ID,
            is_escalated=True,
            topic_id=555,
            last_escalation_id=77,
            agent_id=AGENT_ID,
            active_agent_id=AGENT_ID,
            scenario_state=state,
        )
        repository.seed(session)
        runner.escalate_response = EscalateSessionResponse(
            escalation_id=77,
            session_id=SESSION_ID,
            agent_id=AGENT_ID,
            status="ESCALATED",
            reason="Нужна помощь",
            urgency="high",
            summary="",
            created_at=NOW,
            already_escalated=True,
        )
        action = EscalateAction(reason="Нужна помощь", urgency="high")
        config = TelegramBotConfig(
            default_agent="Dental Support",
            default_agent_id=AGENT_ID,
            operator_chat_id=-1001234567890,
        )

        await handlers._escalate_from_scenario(CTX, session, action, config)

        assert gateway.cards == []
        assert gateway.topics == []
        assert repository.sessions[SESSION_ID].scenario_state is None
        assert repository.sessions[SESSION_ID].is_escalated is True
        assert repository.sessions[SESSION_ID].last_escalation_id == 77

    async def test_escalate_session_error_does_not_mark_escalated(self) -> None:
        definition = {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [
                        {
                            "id": "op",
                            "text": "Оператор",
                            "action": "escalate",
                            "reason": "Нужна помощь",
                            "urgency": "high",
                        }
                    ],
                }
            },
        }
        runner = FakeAgentRunner()
        runner.raise_on_escalate = httpx.ConnectError("ai-runner is down")
        handlers, gateway, repository, runner, _ = build_handlers(scenario=definition, runner=runner)
        await handlers.on_start(CTX)
        await handlers.on_scenario_button(CTX, step_seq=1, button_index=0, callback_query_id="cq1")

        assert runner.run_calls == []
        assert runner.escalate_calls == []
        assert repository.sessions[SESSION_ID].is_escalated is False
        assert repository.sessions[SESSION_ID].scenario_state is None
        assert gateway.cards == []
        assert gateway.texts[-1][1] == TelegramBotConfig().error_fallback_message
