"""Unit-тесты обработчиков ``tg_universal_bot`` (без сети, БД и Telegram API)."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import Message, Update

from ai_runner_client.escalation_release import EscalationReleaseOutcome
from ai_runner_client.escalation_timeout import EscalationTimeoutMessage, TimeoutSessionState
from ai_runner_client.schemas import EscalationEvent, RunResponse, SessionStatusResponse
from ai_runner_client.session_messages import SessionMessageRecorder, release_event_text
from tg_universal_bot.aiogram_gateway import build_agent_keyboard
from tg_universal_bot.bot_config import AgentOption, TelegramBotConfig
from tg_universal_bot.formatting import (
    escape_html,
    format_assistant_message,
    format_operator_message,
    format_system_closed_card,
    format_user_message,
    split_text,
)
from tg_universal_bot.handlers.operator import OperatorHandlers, release_callback_data
from tg_universal_bot.handlers.user import UserContext, UserHandlers, build_session_id, cancel_callback_data
from tg_universal_bot.main import build_router
from tg_universal_bot.release import EscalationTimeoutHandler, create_release_use_case
from tg_universal_bot.repository import SessionSnapshot, escalation_deadline

SERVICE_CODE = "tg_test_bot"
OPERATOR_CHAT_ID = -1001234567890
USER_ID = 42
CHAT_ID = 42
DEFAULT_AGENT_ID = 303
SESSION_ID = build_session_id(SERVICE_CODE, USER_ID, "Dental Support", DEFAULT_AGENT_ID)
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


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
    message_id: int = 0


class FakeGateway:
    """Записывает все вызовы Telegram Bot API вместо реальной сети."""

    def __init__(self) -> None:
        self.messages: list[SentMessage] = []
        self.html_messages: list[SentMessage] = []
        self.html_attempts: list[SentMessage] = []
        self.html_errors: list[Exception] = []
        self.typing: list[int] = []
        self.topics: list[tuple[int, str]] = []
        self.cards: list[SentCard] = []
        self.agent_choices: list[tuple[int, list[AgentOption], str, str | None]] = []
        self.edited_agent_choices: list[tuple[int, int, list[AgentOption], str | None, str]] = []
        self.cancel_choices: list[tuple[int, str, str]] = []
        self.cleared_keyboards: list[tuple[int, int]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.closed_cards: list[tuple[int, int, str]] = []
        self.closed_topics: list[tuple[int, int]] = []
        self.answers: list[tuple[str, str]] = []
        self._next_message_id = 700
        self._next_topic_id = 900

    async def send_text(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        self.messages.append(SentMessage(chat_id=chat_id, text=text, thread_id=thread_id))
        self._next_message_id += 1
        return self._next_message_id

    async def send_html(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        self.html_attempts.append(SentMessage(chat_id=chat_id, text=text, thread_id=thread_id))
        if self.html_errors:
            raise self.html_errors.pop(0)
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
        active_agent: str | None = None,
    ) -> int:
        self.agent_choices.append((chat_id, list(agents), text, active_agent))
        self._next_message_id += 1
        return self._next_message_id

    async def edit_agent_choice(
        self,
        chat_id: int,
        message_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        active_agent: str | None = None,
    ) -> None:
        self.edited_agent_choices.append((chat_id, message_id, list(agents), active_agent, text))

    async def send_cancel_choice(self, chat_id: int, text: str, *, callback_data: str) -> int:
        self.cancel_choices.append((chat_id, text, callback_data))
        self._next_message_id += 1
        return self._next_message_id

    async def clear_keyboard(self, chat_id: int, message_id: int) -> None:
        self.cleared_keyboards.append((chat_id, message_id))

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
                message_id=self._next_message_id + 1,
            )
        )
        self._next_message_id += 1
        return self._next_message_id

    async def edit_card(self, chat_id: int, message_id: int, text: str) -> None:
        self.edited.append((chat_id, message_id, text))

    async def close_card(self, chat_id: int, message_id: int, text: str) -> None:
        self.closed_cards.append((chat_id, message_id, text))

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
        agent_id: int,
        prompt: str,
        session_id: str,
        client_context: dict[str, Any] | None = None,
    ) -> RunResponse:
        if self.raise_on_run is not None:
            raise self.raise_on_run
        self.run_calls.append(
            {
                "agent_id": agent_id,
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


@dataclass
class _FakeUser:
    chat_id: int
    service_code: str
    active_agent: str
    active_agent_id: int | None = None


class FakeSessionRepository:
    """In-memory копия ``tg_bot.user_sessions`` + ``tg_bot.user_agent_sessions``."""

    def __init__(self) -> None:
        self._users: dict[int, _FakeUser] = {}
        self._sessions: dict[str, SessionSnapshot] = {}
        self.mark_calls: list[tuple[str, int | None, int]] = []
        self.release_calls: list[str] = []
        self.touch_calls: list[tuple[str, int | None]] = []
        self.activity_calls: list[tuple[str, int | None]] = []
        self.expires_calls: list[tuple[str, datetime | None]] = []
        self.ensure_calls: list[tuple[str, int]] = []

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
        user = self._users.get(user_id)
        if user is None:
            user = _FakeUser(
                chat_id=chat_id,
                service_code=service_code,
                active_agent=default_agent,
                active_agent_id=default_agent_id,
            )
            self._users[user_id] = user
            active_session_id = session_id
        else:
            if user.chat_id != chat_id:
                user.chat_id = chat_id
            if user.active_agent_id is None and default_agent_id is not None and user.active_agent == default_agent:
                user.active_agent_id = default_agent_id
            active_session_id = build_session_id(
                user.service_code,
                user_id,
                user.active_agent,
                user.active_agent_id,
            )
        existing = self._find_user_agent(user_id, user.active_agent, user.active_agent_id)
        if existing is not None:
            return self._backfill_agent_identity(
                existing,
                agent_id=user.active_agent_id,
                agent_name=user.active_agent,
                user=user,
            )
        snapshot = SessionSnapshot(
            user_id=user_id,
            chat_id=chat_id,
            service_code=user.service_code,
            active_agent=user.active_agent,
            session_id=active_session_id,
            is_escalated=False,
            topic_id=None,
            last_escalation_id=None,
            agent_id=user.active_agent_id,
            active_agent_id=user.active_agent_id,
        )
        self._sessions[active_session_id] = snapshot
        return snapshot

    async def get_session_by_session_id(self, session_id: str) -> SessionSnapshot | None:
        return self._sessions.get(session_id)

    async def get_session_by_user_id(self, user_id: int) -> SessionSnapshot | None:
        user = self._users.get(user_id)
        if user is None:
            return None
        return self._find_user_agent(user_id, user.active_agent, user.active_agent_id)

    async def set_cancel_message_id(self, session_id: str, message_id: int | None) -> None:
        self._update(session_id, cancel_message_id=message_id)

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None:
        return next((row for row in self._sessions.values() if row.topic_id == topic_id), None)

    async def get_escalated_session_by_escalation_id(self, escalation_id: int) -> SessionSnapshot | None:
        return next(
            (row for row in self._sessions.values() if row.is_escalated and row.last_escalation_id == escalation_id),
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
        user = self._users[user_id]
        user.active_agent = agent
        user.active_agent_id = agent_id
        existing = self._find_user_agent(user_id, agent, agent_id)
        if existing is not None:
            return self._backfill_agent_identity(
                existing,
                agent_id=agent_id,
                agent_name=agent,
                user=user,
            )
        snapshot = SessionSnapshot(
            user_id=user_id,
            chat_id=user.chat_id,
            service_code=user.service_code,
            active_agent=agent,
            session_id=session_id,
            is_escalated=False,
            topic_id=None,
            last_escalation_id=None,
            agent_id=agent_id,
            active_agent_id=agent_id,
        )
        self._sessions[session_id] = snapshot
        return snapshot

    async def ensure_agent_id(
        self,
        *,
        session_id: str,
        agent_id: int,
        agent_name: str | None = None,
    ) -> SessionSnapshot | None:
        """Ленивое заполнение ``agent_id`` + перевод ``session_id`` на формат с ним."""
        self.ensure_calls.append((session_id, agent_id))
        row = self._sessions.get(session_id)
        if row is None:
            return None
        user = self._users.get(row.user_id)
        if user is None:
            return None
        previous_name = row.active_agent
        row = self._backfill_agent_identity(row, agent_id=agent_id, agent_name=agent_name, user=user)
        if agent_name is not None and row.active_agent == agent_name and user.active_agent == previous_name:
            user.active_agent = agent_name
        if user.active_agent == row.active_agent and user.active_agent_id is None:
            user.active_agent_id = agent_id
            row = replace(row, active_agent_id=agent_id)
            self._sessions[row.session_id] = row
        return row

    def _find_user_agent(
        self,
        user_id: int,
        agent_name: str,
        agent_id: int | None = None,
    ) -> SessionSnapshot | None:
        """Сначала ищет по ``agent_id``, затем по имени (как ``_select_agent_by_user_identity``)."""
        if agent_id is not None:
            row = next(
                (row for row in self._sessions.values() if row.user_id == user_id and row.agent_id == agent_id),
                None,
            )
            if row is not None:
                return row
        return next(
            (row for row in self._sessions.values() if row.user_id == user_id and row.active_agent == agent_name),
            None,
        )

    def _backfill_agent_identity(
        self,
        row: SessionSnapshot,
        *,
        agent_id: int | None,
        user: _FakeUser,
        agent_name: str | None = None,
    ) -> SessionSnapshot:
        changes: dict[str, Any] = {}
        if agent_name is not None and row.active_agent != agent_name:
            changes["active_agent"] = agent_name
        if user.active_agent == row.active_agent and row.active_agent_id is None:
            changes["active_agent_id"] = user.active_agent_id
        if row.agent_id is None and agent_id is not None:
            changes["agent_id"] = agent_id
            target = build_session_id(
                row.service_code,
                row.user_id,
                changes.get("active_agent", row.active_agent),
                agent_id,
            )
            if target != row.session_id and target not in self._sessions:
                del self._sessions[row.session_id]
                changes["session_id"] = target
        if not changes:
            return row
        updated = replace(row, **changes)
        self._sessions[updated.session_id] = updated
        return updated

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None:
        self._update(session_id, is_escalated=is_escalated)

    async def mark_escalated(
        self,
        session_id: str,
        *,
        topic_id: int | None,
        escalation_id: int,
        timeout_minutes: int | None = None,
    ) -> datetime | None:
        self.mark_calls.append((session_id, topic_id, escalation_id))
        row = self._find(session_id)
        last = row.last_escalation_id
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        self._update(
            session_id,
            is_escalated=True,
            topic_id=topic_id,
            last_escalation_id=escalation_id if last is None or escalation_id >= last else last,
            escalation_activity_at=now,
            escalation_expires_at=expires_at,
            operator_replied_at=None,
            last_activity_at=now,
        )
        return expires_at

    async def clear_escalation(self, session_id: str) -> None:
        self._update(
            session_id,
            is_escalated=False,
            topic_id=None,
            escalation_activity_at=None,
            escalation_expires_at=None,
            operator_replied_at=None,
            last_activity_at=None,
        )

    async def touch_escalation(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        self.touch_calls.append((session_id, timeout_minutes))
        row = self.get_session_by_session_id_sync(session_id)
        if row is None or not row.is_escalated:
            return None
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        self._update(
            session_id,
            operator_replied_at=now,
            last_activity_at=now,
            escalation_activity_at=now,
            escalation_expires_at=expires_at,
        )
        return expires_at

    async def touch_activity(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        self.activity_calls.append((session_id, timeout_minutes))
        row = self.get_session_by_session_id_sync(session_id)
        if row is None or not row.is_escalated:
            return None
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        self._update(
            session_id,
            last_activity_at=now,
            escalation_activity_at=now,
            escalation_expires_at=expires_at,
        )
        return expires_at

    async def set_escalation_expires_at(self, session_id: str, expires_at: datetime | None) -> None:
        self.expires_calls.append((session_id, expires_at))
        self._update(session_id, escalation_expires_at=expires_at)

    async def get_timeout_state(self, session_id: str) -> TimeoutSessionState | None:
        row = self.get_session_by_session_id_sync(session_id)
        if row is None:
            return None
        return TimeoutSessionState(
            is_escalated=row.is_escalated,
            escalation_id=row.last_escalation_id,
            escalation_expires_at=row.escalation_expires_at,
        )

    async def get_escalated_sessions(self, *, service_code: str | None = None) -> list[SessionSnapshot]:
        return [
            row
            for row in self._sessions.values()
            if row.is_escalated and (service_code is None or row.service_code == service_code)
        ]

    async def release_if_escalated(self, session_id: str) -> EscalationReleaseOutcome | None:
        row = self.get_session_by_session_id_sync(session_id)
        if row is None or not row.is_escalated:
            return None
        self.release_calls.append(session_id)
        self._update(
            session_id,
            is_escalated=False,
            topic_id=None,
            escalation_activity_at=None,
            escalation_expires_at=None,
            operator_replied_at=None,
            last_activity_at=None,
        )
        return EscalationReleaseOutcome(
            status="released",
            session_id=session_id,
            external_thread_id=str(row.topic_id) if row.topic_id is not None else None,
            escalation_id=row.last_escalation_id,
            operator_replied=row.operator_replied_at is not None,
        )

    def get_session_by_session_id_sync(self, session_id: str) -> SessionSnapshot | None:
        return self._sessions.get(session_id)

    def force_activity_at(self, session_id: str, value: datetime | None) -> None:
        """Тестовая правка точки отсчёта TTL."""
        self._update(session_id, escalation_activity_at=value, last_activity_at=value)

    def _find(self, session_id: str) -> SessionSnapshot:
        row = self._sessions.get(session_id)
        assert row is not None, f"session {session_id!r} is missing"
        return row

    def _update(self, session_id: str, **changes: Any) -> None:
        row = self._find(session_id)
        self._sessions[session_id] = replace(row, **changes)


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
    timer: FakeTimer
    messages: SessionMessageRecorder
    message_core: FakeMessageCore


class FakeMessageCore:
    """Фейк ``AiRunnerClient.save_session_message`` под реальным рекордером SDK."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str, str | None]] = []
        self.error = error

    async def save_session_message(
        self,
        session_id: str,
        role: str,
        content: str,
        correlation_id: str | None = None,
    ) -> object:
        if self.error is not None:
            raise self.error
        self.calls.append((session_id, role, content, correlation_id))
        return object()


class FakeTimer:
    """Фейк ``EscalationTimer``: запоминает запланированные сроки автовозврата."""

    def __init__(self) -> None:
        self.scheduled: list[tuple[str, int | None, datetime]] = []

    async def schedule(
        self,
        *,
        session_id: str,
        escalation_id: int | None,
        expected_expires_at: datetime,
    ) -> None:
        self.scheduled.append((session_id, escalation_id, expected_expires_at))


def make_config(**overrides: Any) -> TelegramBotConfig:
    # Contract-фаза: вызов агента идёт по agent_id, поэтому он задан по умолчанию.
    payload: dict[str, Any] = {
        "mode": "single",
        "default_agent": "Dental Support",
        "default_agent_id": DEFAULT_AGENT_ID,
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
    current_config = config or make_config()
    config_manager = FakeConfigManager(current_config, is_active=is_active)
    repository = FakeSessionRepository()
    gateway = FakeGateway()
    ai_runner = FakeAgentRunner(response)
    timer = FakeTimer()
    message_core = FakeMessageCore()
    messages = SessionMessageRecorder(core=message_core, service_code=SERVICE_CODE)
    releaser = create_release_use_case(
        config=config_manager,  # type: ignore[arg-type]
        repository=repository,  # type: ignore[arg-type]
        ai_runner=ai_runner,
        gateway=gateway,  # type: ignore[arg-type]
        service_code=SERVICE_CODE,
        messages=messages,
    )
    user_handlers = UserHandlers(
        config_manager=config_manager,
        repository=repository,  # type: ignore[arg-type]
        ai_runner=ai_runner,
        gateway=gateway,  # type: ignore[arg-type]
        service_code=SERVICE_CODE,
        releaser=releaser,
        timer=timer,
        timeout_minutes=lambda: current_config.escalation_timeout_minutes,
        messages=messages,
    )
    operator_handlers = OperatorHandlers(
        config_manager=config_manager,
        repository=repository,  # type: ignore[arg-type]
        ai_runner=ai_runner,
        gateway=gateway,  # type: ignore[arg-type]
        service_code=SERVICE_CODE,
        releaser=releaser,
        timer=timer,
        timeout_minutes=lambda: current_config.escalation_timeout_minutes,
        messages=messages,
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
        timer=timer,
        messages=messages,
        message_core=message_core,
    )


async def open_session(fixture: BotFixture) -> SessionSnapshot:
    return await fixture.repository.get_or_create_session(
        user_id=USER_ID,
        chat_id=CHAT_ID,
        service_code=SERVICE_CODE,
        default_agent="Dental Support",
        session_id=SESSION_ID,
    )


def make_timeout_message(
    *,
    escalation_id: int = 7,
    expected_expires_at: datetime | None = None,
    session_id: str = SESSION_ID,
) -> EscalationTimeoutMessage:
    """Тело «созревшего» таймера из рабочей очереди."""
    return EscalationTimeoutMessage(
        session_id=session_id,
        service_code=SERVICE_CODE,
        escalation_id=escalation_id,
        expected_expires_at=expected_expires_at or datetime.now(UTC) - timedelta(minutes=1),
    )


def make_timeout_handler(fixture: BotFixture) -> EscalationTimeoutHandler:
    """Собирает обработчик таймаутов поверх фейков фикстуры."""
    releaser = create_release_use_case(
        config=fixture.config_manager,  # type: ignore[arg-type]
        repository=fixture.repository,  # type: ignore[arg-type]
        ai_runner=fixture.ai_runner,
        gateway=fixture.gateway,  # type: ignore[arg-type]
        service_code=SERVICE_CODE,
        messages=fixture.messages,
    )
    return EscalationTimeoutHandler(
        repository=fixture.repository,  # type: ignore[arg-type]
        timer=fixture.timer,
        releaser=releaser,
        service_code=SERVICE_CODE,
    )


def make_event(
    escalation_id: int = 7,
    *,
    session_id: str = SESSION_ID,
    agent_name: str = "Dental Support",
) -> EscalationEvent:
    return EscalationEvent(
        escalation_id=escalation_id,
        session_id=session_id,
        service_code=SERVICE_CODE,
        agent_name=agent_name,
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
            "agent_id": DEFAULT_AGENT_ID,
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
    # Режим single: ответ уходит без заголовка агента.
    assert [message.text for message in fixture.gateway.html_messages] == ["Ответ агента"]
    assert fixture.gateway.html_messages[0].thread_id is None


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
    # Системное сообщение об эскалации пишет ai-runner, бот его не дублирует.
    assert not any(call[1] == "system" for call in fixture.message_core.calls)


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
    assert "Пользователь (Тикет #7):" in forwarded.text
    assert "Оператор:</b>" not in forwarded.text
    # Сообщение в обход /run сохраняется в историю ядра с ролью user.
    assert (SESSION_ID, "user", "Оператор, вы здесь?", "escalation:7") in fixture.message_core.calls


async def test_escalated_message_save_failure_does_not_block_forwarding() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.repository.mark_escalated(SESSION_ID, topic_id=555, escalation_id=7)
    fixture.message_core.error = httpx.ConnectError("ai-runner is down")

    await fixture.user_handlers.on_message(fixture.context, "Оператор, вы здесь?")

    assert len(fixture.gateway.html_messages) == 1
    assert "Оператор, вы здесь?" in fixture.gateway.html_messages[0].text


async def test_escalation_initiator_is_not_saved_as_user_by_bot() -> None:
    fixture = make_fixture(
        response=RunResponse(
            agent="Dental Support",
            output="Подключаю оператора",
            session_status="escalated",
            escalated=True,
        )
    )
    await open_session(fixture)

    await fixture.user_handlers.on_message(fixture.context, "Хочу к человеку")

    # Инициатор уже сохранён пайплайном /run — бот не дублирует его как user.
    assert not any(call[1] == "user" for call in fixture.message_core.calls)


def test_extract_message_content_uses_caption_or_attachment_label() -> None:
    from tg_universal_bot.main import extract_message_content

    photo = Message.model_construct(
        message_id=1,
        date=NOW,
        chat={"id": CHAT_ID, "type": "private"},
        photo=[{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}],
    )
    assert extract_message_content(photo) == "[Фото]"

    photo_with_caption = Message.model_construct(
        message_id=2,
        date=NOW,
        chat={"id": CHAT_ID, "type": "private"},
        photo=[{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}],
        caption="Подпись к фото",
    )
    assert extract_message_content(photo_with_caption) == "Подпись к фото"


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


async def test_operator_reply_is_saved_and_escalation_does_not_save_system_event() -> None:
    fixture = make_fixture()
    await open_session(fixture)

    await fixture.operator_handlers.handle_escalation(make_event(7))
    # Сообщение «Диалог переведён на оператора.» пишет сам ai-runner при создании эскалации.
    assert fixture.message_core.calls == []
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None

    await fixture.operator_handlers.on_operator_message(topic_id, "Я на связи")

    assert fixture.message_core.calls == [
        (SESSION_ID, "operator", "Я на связи", "escalation:7"),
    ]


async def test_core_message_failure_does_not_block_operator_reply() -> None:
    fixture = make_fixture()
    fixture.message_core.error = httpx.ConnectError("ai-runner is down")
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None

    delivered = await fixture.operator_handlers.on_operator_message(topic_id, "Я на связи")

    assert delivered is True
    assert fixture.gateway.html_messages[-1].chat_id == CHAT_ID
    assert "Я на связи" in fixture.gateway.html_messages[-1].text


async def test_escalation_does_not_save_system_event() -> None:
    fixture = make_fixture()
    await open_session(fixture)

    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.operator_handlers.handle_escalation(make_event(7))

    assert fixture.message_core.calls == []


async def test_release_by_operator_records_system_event() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))

    released = await fixture.operator_handlers.on_release(SESSION_ID, callback_query_id="callback-1")

    assert released is True
    assert (SESSION_ID, "system", release_event_text("operator"), "escalation:7") in fixture.message_core.calls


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


# --- Отмена пользователем и автовозврат по таймауту ----------------------


async def test_escalation_notice_offers_cancel_button() -> None:
    fixture = make_fixture(
        response=RunResponse(
            agent="Dental Support",
            output="Подключаю оператора",
            session_status="escalated",
            escalated=True,
        )
    )

    await fixture.user_handlers.on_message(fixture.context, "Хочу к человеку")

    assert fixture.gateway.cancel_choices == [
        (CHAT_ID, fixture.config_manager.current_config.escalation_user_notice, cancel_callback_data(SESSION_ID))
    ]


async def test_escalation_notice_has_no_button_when_cancel_disabled() -> None:
    config = make_config(allow_user_cancel_escalation=False)
    fixture = make_fixture(
        config=config,
        response=RunResponse(
            agent="Dental Support",
            output="Подключаю оператора",
            session_status="escalated",
            escalated=True,
        ),
    )

    await fixture.user_handlers.on_message(fixture.context, "Хочу к человеку")

    assert fixture.gateway.cancel_choices == []
    assert fixture.gateway.messages[-1].text == config.escalation_user_notice


async def test_user_cancel_releases_session_and_clears_keyboard() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id

    released = await fixture.user_handlers.on_user_cancel(fixture.context, message_id=555)

    assert released is True
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert session.topic_id is None
    assert session.last_escalation_id == 7
    assert fixture.gateway.cleared_keyboards == [(CHAT_ID, 555)]
    assert fixture.ai_runner.release_calls == [SESSION_ID]
    assert fixture.gateway.closed_topics == [(OPERATOR_CHAT_ID, topic_id)]
    assert fixture.gateway.messages[-1].text == "Вы отменили вызов оператора. Виртуальный ассистент снова на связи!"


async def test_user_cancel_is_ignored_when_disabled() -> None:
    fixture = make_fixture(config=make_config(allow_user_cancel_escalation=False))
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))

    released = await fixture.user_handlers.on_user_cancel(fixture.context, message_id=555)

    assert released is False
    assert fixture.gateway.cleared_keyboards == []
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is True


async def test_start_resets_pending_escalation() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))

    await fixture.user_handlers.on_start(fixture.context)

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert fixture.ai_runner.release_calls == [SESSION_ID]
    assert fixture.gateway.closed_topics == [(OPERATOR_CHAT_ID, fixture.gateway.cards[0].thread_id)]
    # Пользователь получил уведомление об отмене, затем обычное приветствие /start.
    assert [message.text for message in fixture.gateway.messages] == [
        "Вы отменили вызов оператора. Виртуальный ассистент снова на связи!",
        fixture.config_manager.current_config.welcome_message,
    ]


async def test_expired_escalation_is_released_on_incoming_message() -> None:
    """Ленивая страховка: просроченный срок возвращает диалог ассистенту до вызова агента."""
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.repository.set_escalation_expires_at(SESSION_ID, datetime.now(UTC) - timedelta(minutes=1))

    await fixture.user_handlers.on_message(fixture.context, "Ау?")

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert [call["prompt"] for call in fixture.ai_runner.run_calls] == ["Ау?"]
    # В топик операторов ушло сервисное сообщение о закрытии, пользователю — уведомление
    # и ответ агента (HTML).
    assert "⏱ Тикет #7 автоматически закрыт по таймауту; диалог возвращён боту." in [
        message.text for message in fixture.gateway.html_messages
    ]
    assert fixture.gateway.messages[0].text == (
        "Оператор сейчас не смог подключиться. Виртуальный ассистент снова на связи — "
        "Вы можете продолжить диалог здесь."
    )


async def test_escalation_schedules_timeout_timer() -> None:
    fixture = make_fixture()

    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))

    assert len(fixture.timer.scheduled) == 1
    session_id, escalation_id, expires_at = fixture.timer.scheduled[0]
    assert (session_id, escalation_id) == (SESSION_ID, 7)
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.escalation_expires_at == expires_at
    assert session.escalation_activity_at is not None


async def test_escalation_without_timeout_does_not_schedule() -> None:
    fixture = make_fixture(config=make_config(escalation_timeout_minutes=None))

    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))

    assert fixture.timer.scheduled == []
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.escalation_expires_at is None


async def test_operator_message_extends_escalation_deadline() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None
    fixture.timer.scheduled.clear()

    assert await fixture.operator_handlers.on_operator_message(topic_id, "Я на связи") is True

    assert fixture.repository.touch_calls == [(SESSION_ID, 30)]
    assert len(fixture.timer.scheduled) == 1
    assert fixture.timer.scheduled[0][:2] == (SESSION_ID, 7)


async def test_timeout_handler_releases_session_and_closes_topic() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    await fixture.repository.set_escalation_expires_at(SESSION_ID, datetime.now(UTC) - timedelta(minutes=1))
    handler = make_timeout_handler(fixture)

    await handler.on_timeout(make_timeout_message())

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert fixture.gateway.closed_topics == [(OPERATOR_CHAT_ID, topic_id)]
    assert fixture.gateway.messages[-1].text == (
        "Оператор сейчас не смог подключиться. Виртуальный ассистент снова на связи — "
        "Вы можете продолжить диалог здесь."
    )


async def test_timeout_without_operator_reply_records_system_event_and_clears_fields() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.repository.set_escalation_expires_at(SESSION_ID, datetime.now(UTC) - timedelta(minutes=1))

    await make_timeout_handler(fixture).on_timeout(make_timeout_message())

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert session.operator_replied_at is None
    assert session.last_activity_at is None
    assert fixture.gateway.messages[-1].text == (
        "Оператор сейчас не смог подключиться. Виртуальный ассистент снова на связи — "
        "Вы можете продолжить диалог здесь."
    )
    assert (
        SESSION_ID,
        "system",
        release_event_text("timeout", operator_replied=False),
        "escalation:7",
    ) in fixture.message_core.calls


async def test_operator_reply_updates_activity_and_timeout_uses_after_reply_notice() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None

    assert await fixture.operator_handlers.on_operator_message(topic_id, "Я на связи") is True

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.operator_replied_at is not None
    assert session.last_activity_at is not None
    assert session.escalation_expires_at == session.last_activity_at + timedelta(minutes=30)
    fixture.gateway.messages.clear()

    await fixture.repository.set_escalation_expires_at(SESSION_ID, datetime.now(UTC) - timedelta(minutes=1))
    await make_timeout_handler(fixture).on_timeout(make_timeout_message())

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert session.operator_replied_at is None
    assert session.last_activity_at is None
    assert fixture.gateway.messages[-1].text == (
        "Диалог с оператором завершён из-за неактивности. Виртуальный ассистент снова на связи — "
        "Вы можете продолжить диалог здесь."
    )
    assert (
        SESSION_ID,
        "system",
        release_event_text("timeout", operator_replied=True),
        "escalation:7",
    ) in fixture.message_core.calls


async def test_user_message_forwarded_to_operator_updates_last_activity() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    fixture.timer.scheduled.clear()

    await fixture.user_handlers.on_message(fixture.context, "Оператор, вы здесь?")

    assert fixture.repository.activity_calls == [(SESSION_ID, 30)]
    assert len(fixture.timer.scheduled) == 1
    assert fixture.timer.scheduled[0][:2] == (SESSION_ID, 7)
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.last_activity_at is not None
    assert session.operator_replied_at is None


async def test_timeout_save_system_failure_still_releases_and_notifies() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    fixture.message_core.error = httpx.ConnectError("ai-runner is down")
    await fixture.repository.set_escalation_expires_at(SESSION_ID, datetime.now(UTC) - timedelta(minutes=1))

    await make_timeout_handler(fixture).on_timeout(make_timeout_message())

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert fixture.gateway.messages[-1].text == (
        "Оператор сейчас не смог подключиться. Виртуальный ассистент снова на связи — "
        "Вы можете продолжить диалог здесь."
    )


async def test_timeout_handler_ignores_already_released_session() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    handler = make_timeout_handler(fixture)

    await handler.on_timeout(make_timeout_message())

    assert fixture.ai_runner.release_calls == []
    assert fixture.timer.scheduled == []


async def test_apply_timeout_config_releases_expired_escalation() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.repository.set_escalation_expires_at(SESSION_ID, datetime.now(UTC) - timedelta(minutes=5))
    fixture.repository.force_activity_at(SESSION_ID, datetime.now(UTC) - timedelta(hours=2))
    handler = make_timeout_handler(fixture)

    await handler.apply_timeout_config(30)

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False


async def test_apply_timeout_config_disables_autoreturn() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    handler = make_timeout_handler(fixture)
    fixture.timer.scheduled.clear()

    await handler.apply_timeout_config(None)

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.escalation_expires_at is None
    assert fixture.timer.scheduled == []


async def test_apply_timeout_config_reschedules_open_escalation() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    handler = make_timeout_handler(fixture)
    fixture.timer.scheduled.clear()

    await handler.apply_timeout_config(10)

    assert len(fixture.timer.scheduled) == 1
    session_id, escalation_id, expires_at = fixture.timer.scheduled[0]
    assert (session_id, escalation_id) == (SESSION_ID, 7)
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.escalation_expires_at == expires_at


async def test_release_card_is_not_rewritten_when_session_already_released() -> None:
    """Гонка «оператор нажал кнопку, таймер уже вернул диалог» не дублирует уведомления."""
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.repository.release_if_escalated(SESSION_ID)
    fixture.gateway.messages.clear()

    released = await fixture.operator_handlers.on_release(SESSION_ID, message_id=701, callback_query_id="callback-3")

    assert released is False
    assert fixture.gateway.edited == []
    assert fixture.gateway.messages == []
    assert fixture.gateway.answers == [("callback-3", "Диалог уже возвращён ассистенту")]


# --- Режим единого чата: закрытие карточки тикета -------------------------


async def test_single_chat_ticket_card_closed_on_user_cancel() -> None:
    """``use_forum_topics=False``: карточка редактируется, кнопка возврата снимается."""
    fixture = make_fixture(config=make_config(use_forum_topics=False))
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    card = fixture.gateway.cards[0]
    assert card.thread_id is None
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    # В едином чате роль ``topic_id`` играет ``message_id`` карточки.
    assert session.topic_id == card.message_id

    released = await fixture.user_handlers.on_user_cancel(fixture.context)

    assert released is True
    assert fixture.gateway.closed_cards == [
        (OPERATOR_CHAT_ID, card.message_id, format_system_closed_card("user_cancel"))
    ]
    assert fixture.gateway.closed_topics == []
    assert fixture.gateway.html_messages == []
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.topic_id is None


async def test_single_chat_ticket_card_closed_on_timeout() -> None:
    """``use_forum_topics=False``: таймаут закрывает карточку без закрытия топика."""
    fixture = make_fixture(config=make_config(use_forum_topics=False))
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    card = fixture.gateway.cards[0]
    await fixture.repository.set_escalation_expires_at(SESSION_ID, datetime.now(UTC) - timedelta(minutes=1))

    await make_timeout_handler(fixture).on_timeout(make_timeout_message())

    assert fixture.gateway.closed_cards == [
        (OPERATOR_CHAT_ID, card.message_id, format_system_closed_card("timeout", 7))
    ]
    assert fixture.gateway.closed_topics == []


async def test_start_during_escalation_closes_ticket_and_clears_cancel_button() -> None:
    """``/start`` во время эскалации закрывает тикет и снимает кнопку отмены."""
    fixture = make_fixture(
        config=make_config(use_forum_topics=False),
        response=RunResponse(
            agent="Dental Support",
            output="Подключаю оператора",
            session_status="escalated",
            escalated=True,
        ),
    )
    await fixture.user_handlers.on_message(fixture.context, "Хочу к человеку")
    await fixture.operator_handlers.handle_escalation(make_event(7))
    card = fixture.gateway.cards[0]
    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is True
    cancel_message_id = session.cancel_message_id
    assert cancel_message_id is not None

    await fixture.user_handlers.on_start(fixture.context)

    session = await fixture.repository.get_session_by_session_id(SESSION_ID)
    assert session is not None
    assert session.is_escalated is False
    assert fixture.ai_runner.release_calls == [SESSION_ID]
    # Кнопка «Вернуться к ассистенту» снята, карточка тикета закрыта системой.
    assert fixture.gateway.cleared_keyboards == [(CHAT_ID, cancel_message_id)]
    assert fixture.gateway.closed_cards == [
        (OPERATOR_CHAT_ID, card.message_id, format_system_closed_card("user_cancel"))
    ]
    assert session.cancel_message_id is None


# --- Режим multi: поагентные сессии --------------------------------------

AGENT_A = "Support Escalator"
AGENT_B = "Dental Support"
AGENT_ID_A = 101
AGENT_ID_B = 202
RENAMED_AGENT_A = "Support 2.0"
SESSION_A = build_session_id(SERVICE_CODE, USER_ID, AGENT_A, AGENT_ID_A)
SESSION_B = build_session_id(SERVICE_CODE, USER_ID, AGENT_B, AGENT_ID_B)
SESSION_A_BY_SLUG = build_session_id(SERVICE_CODE, USER_ID, AGENT_A)
SESSION_B_BY_SLUG = build_session_id(SERVICE_CODE, USER_ID, AGENT_B)


def make_multi_config_with_ids(**overrides: Any) -> TelegramBotConfig:
    """Конфиг ``multi``, где каждый агент имеет устойчивый ``agent_id``."""
    payload: dict[str, Any] = {
        "mode": "multi",
        "default_agent": AGENT_B,
        "default_agent_id": AGENT_ID_B,
        "available_agents": [
            AgentOption(agent_name=AGENT_B, agent_id=AGENT_ID_B, title="Стоматология", description="Консультация"),
            AgentOption(agent_name=AGENT_A, agent_id=AGENT_ID_A, title="Оператор", description="Сложные случаи"),
        ],
    }
    payload.update(overrides)
    return make_config(**payload)


def make_legacy_multi_config(**overrides: Any) -> TelegramBotConfig:
    """Конфиг ``multi`` без ``agent_id``: только привязка по имени (легаси)."""
    payload: dict[str, Any] = {
        "mode": "multi",
        "default_agent": AGENT_B,
        "default_agent_id": None,
        "available_agents": [
            AgentOption(agent_name=AGENT_B, title="Стоматология", description="Консультация по лечению"),
            AgentOption(agent_name=AGENT_A, title="Оператор", description="Сложные случаи"),
        ],
    }
    payload.update(overrides)
    return make_config(**payload)


async def _escalate_both_agents(fixture: BotFixture) -> None:
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500)
    await fixture.operator_handlers.handle_escalation(make_event(7, session_id=SESSION_A, agent_name=AGENT_A))
    await fixture.operator_handlers.handle_escalation(make_event(8, session_id=SESSION_B, agent_name=AGENT_B))


async def test_multi_mode_switches_between_escalated_and_free_agent() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())
    await open_session(fixture)
    assert await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500) is True
    await fixture.operator_handlers.handle_escalation(make_event(7, session_id=SESSION_A, agent_name=AGENT_A))
    topic_a = fixture.gateway.cards[0].thread_id
    assert topic_a is not None

    # Переключение на свободного агента B не блокируется эскалацией A.
    assert await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_B, message_id=500) is True
    fixture.gateway.html_messages.clear()
    await fixture.user_handlers.on_message(fixture.context, "Вопрос стоматологу")

    assert fixture.ai_runner.run_calls[-1]["agent_id"] == AGENT_ID_B
    assert fixture.ai_runner.run_calls[-1]["session_id"] == SESSION_B
    # Ответ свободного агента уходит пользователю (с заголовком агента), а не в тикет A.
    assert [message.text for message in fixture.gateway.html_messages] == [f"<b>{AGENT_B}</b>\n\nОтвет агента"]
    assert all(message.chat_id != OPERATOR_CHAT_ID for message in fixture.gateway.html_messages)

    # Возврат к A: сообщения снова уходят в его открытый тикет.
    assert await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500) is True
    await fixture.user_handlers.on_message(fixture.context, "Оператор, вы здесь?")

    assert len(fixture.ai_runner.run_calls) == 1
    forwarded = fixture.gateway.html_messages[-1]
    assert forwarded.chat_id == OPERATOR_CHAT_ID
    assert forwarded.thread_id == topic_a
    assert "Оператор, вы здесь?" in forwarded.text


async def test_operator_release_of_one_agent_keeps_other_agent_escalated() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())
    await _escalate_both_agents(fixture)
    topic_b = await fixture.repository.get_session_by_session_id(SESSION_B)
    assert topic_b is not None and topic_b.topic_id is not None

    released = await fixture.operator_handlers.on_release(SESSION_A, message_id=701, callback_query_id="cb-1")

    assert released is True
    session_a = await fixture.repository.get_session_by_session_id(SESSION_A)
    session_b = await fixture.repository.get_session_by_session_id(SESSION_B)
    assert session_a is not None and session_a.is_escalated is False
    assert session_b is not None
    assert session_b.is_escalated is True
    assert session_b.topic_id == topic_b.topic_id
    assert session_b.last_escalation_id == 8


async def test_user_cancel_of_one_agent_keeps_other_agent_escalated() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())
    await _escalate_both_agents(fixture)

    released = await fixture.user_handlers.on_user_cancel(
        fixture.context,
        message_id=555,
        session_id=SESSION_A,
    )

    assert released is True
    session_a = await fixture.repository.get_session_by_session_id(SESSION_A)
    session_b = await fixture.repository.get_session_by_session_id(SESSION_B)
    assert session_a is not None and session_a.is_escalated is False
    assert session_b is not None and session_b.is_escalated is True


async def test_start_releases_only_current_active_agent_escalation() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())
    await _escalate_both_agents(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500)

    await fixture.user_handlers.on_start(fixture.context)

    session_a = await fixture.repository.get_session_by_session_id(SESSION_A)
    session_b = await fixture.repository.get_session_by_session_id(SESSION_B)
    assert session_a is not None and session_a.is_escalated is False
    assert session_b is not None and session_b.is_escalated is True


async def test_timeout_release_of_one_agent_keeps_other_agent_escalated() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())
    await _escalate_both_agents(fixture)
    await fixture.repository.set_escalation_expires_at(SESSION_A, datetime.now(UTC) - timedelta(minutes=1))

    await make_timeout_handler(fixture).on_timeout(make_timeout_message(escalation_id=7, session_id=SESSION_A))

    session_a = await fixture.repository.get_session_by_session_id(SESSION_A)
    session_b = await fixture.repository.get_session_by_session_id(SESSION_B)
    assert session_a is not None and session_a.is_escalated is False
    assert session_b is not None and session_b.is_escalated is True


async def test_multi_menu_renders_agent_descriptions_with_html_escape() -> None:
    config = make_multi_config_with_ids(
        welcome_message="Привет, <друг>",
        available_agents=[
            AgentOption(
                agent_name=AGENT_B,
                title="Стоматология <b>",
                description="  Консультация & запись <script>  ",
            ),
            AgentOption(agent_name=AGENT_A, title="Оператор", description="Сложные случаи"),
        ],
    )
    fixture = make_fixture(config=config)
    await open_session(fixture)

    await fixture.user_handlers.on_start(fixture.context)

    assert len(fixture.gateway.agent_choices) == 1
    chat_id, _agents, text, active_agent = fixture.gateway.agent_choices[0]
    assert chat_id == CHAT_ID
    assert active_agent == AGENT_B
    assert text.startswith("Привет, &lt;друг&gt;\n\n")
    assert "• <b>Стоматология &lt;b&gt;</b> — Консультация &amp; запись &lt;script&gt;" in text
    assert "• <b>Оператор</b> — Сложные случаи" in text
    assert "Текущий агент: <b>Dental Support</b>.\nПри необходимости выберите другого агента из списка." in text


async def test_multi_menu_without_descriptions_keeps_compact_text() -> None:
    config = make_multi_config_with_ids(
        available_agents=[
            AgentOption(agent_name=AGENT_B, title="Стоматология"),
            AgentOption(agent_name=AGENT_A, title="Оператор"),
        ],
    )
    fixture = make_fixture(config=config)
    await open_session(fixture)

    await fixture.user_handlers.on_start(fixture.context)

    _chat_id, _agents, text, active_agent = fixture.gateway.agent_choices[0]
    assert text == (
        f"{config.welcome_message}\n\n"
        "Текущий агент: <b>Dental Support</b>.\n"
        "При необходимости выберите другого агента из списка."
    )
    assert active_agent == AGENT_B


async def test_multi_menu_updates_active_agent_markup_and_confirms_switch() -> None:
    config = make_multi_config_with_ids()
    fixture = make_fixture(config=config)
    await open_session(fixture)
    await fixture.user_handlers.on_start(fixture.context)
    assert fixture.gateway.agent_choices[0][3] == AGENT_B

    menu_message_id = 777
    selected = await fixture.user_handlers.on_agent_selected(
        fixture.context,
        AGENT_A,
        message_id=menu_message_id,
    )

    assert selected is True
    chat_id, edited_message_id, edited_agents, active_agent, text = fixture.gateway.edited_agent_choices[0]
    assert (chat_id, edited_message_id, edited_agents, active_agent) == (
        CHAT_ID,
        menu_message_id,
        config.available_agents,
        AGENT_A,
    )
    # Текст меню обновляется вместе с клавиатурой: строка «Текущий агент» соответствует выбору.
    assert f"Текущий агент: <b>{AGENT_A}</b>." in text
    assert "При необходимости выберите другого агента из списка." in text
    assert fixture.gateway.messages[-1].text == "✅ Активный ассистент: Оператор"


async def test_repeated_selection_of_current_agent_does_not_edit_menu() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_B)

    # Повторный клик по уже активному агенту: меню не редактируется (иначе
    # Telegram отвечает «message is not modified»).
    assert await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_B, message_id=500) is True

    assert fixture.gateway.edited_agent_choices == []
    assert fixture.ai_runner.run_calls == []


def test_agent_keyboard_marks_active_agent_with_checkmark() -> None:
    agents = [
        AgentOption(agent_name=AGENT_B, title="Стоматология"),
        AgentOption(agent_name=AGENT_A, title="Оператор"),
    ]

    keyboard = build_agent_keyboard(agents, active_agent=AGENT_A)

    buttons = [row[0] for row in keyboard.inline_keyboard]
    assert [button.text for button in buttons] == ["Стоматология", "✅ Оператор"]
    assert [button.callback_data for button in buttons] == [f"agent:{AGENT_B}", f"agent:{AGENT_A}"]


# --- Форматирование ответа ассистента ------------------------------------


async def test_multi_mode_response_is_prefixed_with_agent_name() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A)

    await fixture.user_handlers.on_message(fixture.context, "Здравствуйте")

    assert fixture.ai_runner.run_calls[-1]["agent_id"] == AGENT_ID_A
    assert len(fixture.gateway.html_messages) == 1
    assert fixture.gateway.html_messages[0].text == f"<b>{AGENT_A}</b>\n\nОтвет агента"


async def test_multi_mode_response_converts_basic_markdown() -> None:
    fixture = make_fixture(
        config=make_multi_config_with_ids(),
        response=RunResponse(
            agent=AGENT_A,
            output="**Важно** и *срочно*, см. `приём.py`",
            session_status="active",
        ),
    )
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A)

    await fixture.user_handlers.on_message(fixture.context, "Что дальше?")

    assert fixture.gateway.html_messages[0].text == (
        f"<b>{AGENT_A}</b>\n\n<b>Важно</b> и <i>срочно</i>, см. <code>приём.py</code>"
    )


async def test_multi_mode_response_escapes_html_from_agent() -> None:
    fixture = make_fixture(
        config=make_multi_config_with_ids(),
        response=RunResponse(
            agent=AGENT_A,
            output="<script>alert(1)</script> и 5 < 6",
            session_status="active",
        ),
    )
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A)

    await fixture.user_handlers.on_message(fixture.context, "Проверка экранирования")

    assert fixture.gateway.html_messages[0].text == (
        f"<b>{AGENT_A}</b>\n\n&lt;script&gt;alert(1)&lt;/script&gt; и 5 &lt; 6"
    )


def test_format_assistant_message_converts_markdown_and_escapes_html() -> None:
    parts = format_assistant_message(
        output="**жирный** *курсив* `код`\n```bash\nls | grep **\n```\n<tag> & текст",
    )

    assert parts == ["<b>жирный</b> <i>курсив</i> <code>код</code>\n<pre>ls | grep **</pre>\n&lt;tag&gt; &amp; текст"]


def test_format_assistant_message_without_agent_name_keeps_plain_body() -> None:
    assert format_assistant_message(output="  Ответ  ") == ["Ответ"]
    assert format_assistant_message(output="   ") == []


def _rendered_length(html_text: str) -> int:
    """Длина сообщения после разбора HTML-сущностей (tags не считаются Telegram)."""
    return len(re.sub(r"<[^>]+>", "", html_text))


def test_format_assistant_message_adds_header_only_to_first_chunk() -> None:
    body = "первый чанк " * 20

    parts = format_assistant_message(output=body, agent_name="Dental Support", limit=120)

    assert len(parts) > 1
    assert parts[0].startswith("<b>Dental Support</b>\n\n")
    assert all(not part.startswith("<b>") for part in parts[1:])
    # Длина учтена: заголовок не приводит к превышению лимита сообщения.
    assert all(_rendered_length(part) <= 120 for part in parts)


def test_format_assistant_message_counts_header_length_when_splitting() -> None:
    body = "абвгд " * 30

    without_header = format_assistant_message(output=body, limit=100)
    with_header = format_assistant_message(output=body, agent_name="Support Escalator", limit=100)

    # Заголовок не выводит первое сообщение за лимит, а текст в нём короче, чем без заголовка.
    header_len = len("Support Escalator") + 2
    assert _rendered_length(with_header[0]) <= 100
    assert _rendered_length(with_header[0]) - header_len < _rendered_length(without_header[0])
    assert len(with_header) >= len(without_header)


# --- Привязка к agent_id (Contract-фаза) ----------------------------------


async def test_selected_agent_is_bound_by_agent_id() -> None:
    fixture = make_fixture(config=make_multi_config_with_ids())

    assert await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500) is True
    await fixture.user_handlers.on_message(fixture.context, "Здравствуйте")

    session = await fixture.repository.get_session_by_session_id(SESSION_A)
    assert session is not None
    assert session.agent_id == AGENT_ID_A
    assert session.active_agent_id == AGENT_ID_A
    assert fixture.ai_runner.run_calls[-1]["session_id"] == SESSION_A
    assert "agent_id" not in (fixture.ai_runner.run_calls[-1]["client_context"] or {})


async def test_legacy_config_without_agent_id_does_not_call_ai_runner() -> None:
    """Fallback по имени убран: без ``agent_id`` вызова нет, пользователь получает ошибку."""
    fixture = make_fixture(config=make_legacy_multi_config(error_fallback_message="Агент не настроен"))

    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500)
    await fixture.user_handlers.on_message(fixture.context, "Здравствуйте")

    session = await fixture.repository.get_session_by_session_id(SESSION_A_BY_SLUG)
    assert session is not None
    assert session.agent_id is None
    assert session.active_agent_id is None
    assert fixture.ai_runner.run_calls == []
    assert fixture.gateway.messages[-1].text == "Агент не настроен"


async def test_default_agent_session_id_migrates_when_agent_id_appears() -> None:
    """Ленивое заполнение: сессия, созданная по старому конфигу, переводится на ``agent_id``."""
    fixture = make_fixture(config=make_config(default_agent_id=None))
    await open_session(fixture)
    await fixture.user_handlers.on_message(fixture.context, "Здравствуйте")

    assert fixture.ai_runner.run_calls == []

    fixture.config_manager.current_config = make_config(default_agent_id=AGENT_ID_B)
    await fixture.user_handlers.on_message(fixture.context, "Здравствуйте ещё раз")

    session = await fixture.repository.get_session_by_session_id(SESSION_B)
    assert session is not None
    assert session.agent_id == AGENT_ID_B
    assert session.active_agent_id == AGENT_ID_B
    assert fixture.ai_runner.run_calls[-1]["session_id"] == SESSION_B
    assert fixture.ai_runner.run_calls[-1]["agent_id"] == AGENT_ID_B
    assert "agent_id" not in (fixture.ai_runner.run_calls[-1]["client_context"] or {})


async def test_switched_agent_session_id_backfilled_lazily_on_message() -> None:
    """``ensure_agent_id`` вызывается для агента, выбранного до появления ``agent_id``."""
    fixture = make_fixture(config=make_legacy_multi_config())
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500)
    assert (await fixture.repository.get_session_by_session_id(SESSION_A_BY_SLUG)).agent_id is None

    fixture.config_manager.current_config = make_multi_config_with_ids()
    await fixture.user_handlers.on_message(fixture.context, "Здравствуйте ещё раз")

    assert (SESSION_A_BY_SLUG, AGENT_ID_A) in fixture.repository.ensure_calls
    session = await fixture.repository.get_session_by_session_id(SESSION_A)
    assert session is not None
    assert session.agent_id == AGENT_ID_A
    assert session.active_agent_id == AGENT_ID_A
    assert fixture.ai_runner.run_calls[-1]["session_id"] == SESSION_A


async def test_agent_rename_keeps_agent_id_binding_and_session_id() -> None:
    """Переименование агента в ``ai-runner`` не теряет связь: ``agent_id`` и ``session_id`` те же."""
    fixture = make_fixture(config=make_multi_config_with_ids())
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500)

    fixture.config_manager.current_config = make_multi_config_with_ids(
        available_agents=[
            AgentOption(agent_name=AGENT_B, agent_id=AGENT_ID_B, title="Стоматология"),
            AgentOption(agent_name=RENAMED_AGENT_A, agent_id=AGENT_ID_A, title="Оператор"),
        ],
    )
    await fixture.user_handlers.on_message(fixture.context, "Вы здесь?")

    assert fixture.ai_runner.run_calls[-1]["agent_id"] == AGENT_ID_A
    assert fixture.ai_runner.run_calls[-1]["session_id"] == SESSION_A
    assert "agent_id" not in (fixture.ai_runner.run_calls[-1]["client_context"] or {})
    session = await fixture.repository.get_session_by_session_id(SESSION_A)
    assert session is not None
    assert session.active_agent == RENAMED_AGENT_A
    assert session.agent_id == AGENT_ID_A


async def test_escalation_survives_agent_rename() -> None:
    """Открытый тикет остаётся привязанным к сессии после переименования агента."""
    fixture = make_fixture(config=make_multi_config_with_ids())
    await open_session(fixture)
    await fixture.user_handlers.on_agent_selected(fixture.context, AGENT_A, message_id=500)
    await fixture.operator_handlers.handle_escalation(
        make_event(7, session_id=SESSION_A, agent_name=AGENT_A),
    )
    escalated = await fixture.repository.get_session_by_session_id(SESSION_A)
    assert escalated is not None and escalated.topic_id is not None

    fixture.config_manager.current_config = make_multi_config_with_ids(
        available_agents=[
            AgentOption(agent_name=AGENT_B, agent_id=AGENT_ID_B, title="Стоматология"),
            AgentOption(agent_name=RENAMED_AGENT_A, agent_id=AGENT_ID_A, title="Оператор"),
        ],
    )
    await fixture.user_handlers.on_message(fixture.context, "Оператор, вы здесь?")

    session = await fixture.repository.get_session_by_session_id(SESSION_A)
    assert session is not None
    assert session.is_escalated is True
    assert session.topic_id == escalated.topic_id
    assert session.active_agent == RENAMED_AGENT_A
    assert session.agent_id == AGENT_ID_A
    # Сообщение ушло в тот же топик, а не в новый.
    assert fixture.gateway.html_messages[-1].thread_id == escalated.topic_id
    assert fixture.ai_runner.run_calls == []


# --- Маршрутизация сообщений роутера (aiogram) ---------------------------


def make_tg_message(
    *,
    chat_id: int,
    chat_type: str,
    text: str,
    user_id: int = USER_ID,
    message_id: int = 1,
    thread_id: int | None = None,
    reply_to_message_id: int | None = None,
    reply_to_text: str = "Тикет #7",
    entities: list[dict[str, Any]] | None = None,
) -> Message:
    """Реалистичный ``Message`` из Telegram Bot API (только нужные поля)."""
    payload: dict[str, Any] = {
        "message_id": message_id,
        "date": int(NOW.timestamp()),
        "chat": {"id": chat_id, "type": chat_type, "title": "Чат"}
        if chat_type != "private"
        else {"id": chat_id, "type": "private"},
        "from_user": {"id": user_id, "is_bot": False, "first_name": "Иван"},
        "text": text,
    }
    if entities is not None:
        payload["entities"] = entities
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    if reply_to_message_id is not None:
        payload["reply_to_message"] = {
            "message_id": reply_to_message_id,
            "date": int(NOW.timestamp()),
            "chat": {"id": chat_id, "type": chat_type, "title": "Чат"},
            "from_user": {"id": 1, "is_bot": True, "first_name": "bot"},
            "text": reply_to_text,
        }
    return Message.model_validate(payload)


async def dispatch_message(router: Router, message: Message) -> bool:
    """Прогоняет сообщение через настоящий ``Dispatcher`` (фильтры + порядок роутеров)."""
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    bot = Bot(token="123:TEST")
    update = Update(
        update_id=message.message_id,
        message=message,
    )
    await dispatcher.feed_update(bot, update)
    return True


def make_router(fixture: BotFixture) -> Router:
    """Роутер сервиса поверх фейков фикстуры."""
    return build_router(
        user_handlers=fixture.user_handlers,
        operator_handlers=fixture.operator_handlers,
        config_manager=fixture.config_manager,  # type: ignore[arg-type]
    )


async def test_operator_reply_to_ticket_in_single_chat_reaches_user() -> None:
    """Регресс: ``use_forum_topics=False`` — реплай на карточку тикета обрабатывает операторский хендлер.

    Один и тот же ``user_id``: клиент в личке (его сессия эскалирована) и оператор,
    отвечающий реплаем на карточку в ``operator_chat_id``. Ответ должен уйти клиенту
    и сохраниться в истории ``ai-runner`` с ролью ``operator`` — и не быть переслан
    обратно в операторский чат как сообщение пользователя.
    """
    fixture = make_fixture(config=make_config(use_forum_topics=False))
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    card_message_id = fixture.gateway.cards[0].message_id
    router = make_router(fixture)

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=OPERATOR_CHAT_ID,
            chat_type="supergroup",
            text="Я на связи",
            reply_to_message_id=card_message_id,
        ),
    )
    assert fixture.gateway.html_messages[-1].chat_id == CHAT_ID
    assert "Я на связи" in fixture.gateway.html_messages[-1].text
    assert (SESSION_ID, "operator", "Я на связи", "escalation:7") in fixture.message_core.calls
    # В операторский чат ничего не ушло как реплика пользователя.
    assert [m.chat_id for m in fixture.gateway.html_messages] == [CHAT_ID]
    assert fixture.ai_runner.run_calls == []


async def test_operator_reply_to_forwarded_user_message_in_single_chat_reaches_user() -> None:
    """``use_forum_topics=False`` — реплай на пересланное сообщение с ``Тикет #N`` доходит клиенту."""
    fixture = make_fixture(config=make_config(use_forum_topics=False))
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    router = make_router(fixture)

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=OPERATOR_CHAT_ID,
            chat_type="supergroup",
            text="Уже проверяю заказ",
            reply_to_message_id=900,
            reply_to_text="👤 Пользователь (Тикет #7): Где мой заказ?",
        ),
    )

    assert fixture.gateway.html_messages[-1].chat_id == CHAT_ID
    assert "Уже проверяю заказ" in fixture.gateway.html_messages[-1].text
    assert (SESSION_ID, "operator", "Уже проверяю заказ", "escalation:7") in fixture.message_core.calls
    assert [m.chat_id for m in fixture.gateway.html_messages] == [CHAT_ID]
    assert fixture.ai_runner.run_calls == []


async def test_operator_reply_to_closed_ticket_is_ignored() -> None:
    """Реплай на старый ``Тикет #7`` при открытом ``Тикет #8`` не уходит клиенту."""
    fixture = make_fixture(config=make_config(use_forum_topics=False))
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    await fixture.repository.release_if_escalated(SESSION_ID)
    await fixture.operator_handlers.handle_escalation(make_event(8))
    router = make_router(fixture)

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=OPERATOR_CHAT_ID,
            chat_type="supergroup",
            text="Ответ в закрытый тикет",
            reply_to_message_id=900,
            reply_to_text="Тикет #7",
        ),
    )

    assert fixture.gateway.html_messages == []
    assert not any(call[1] == "operator" for call in fixture.message_core.calls)

    # Роутер привязан к первому Dispatcher, поэтому для второго прогона собираем новый.
    await dispatch_message(
        make_router(fixture),
        make_tg_message(
            chat_id=OPERATOR_CHAT_ID,
            chat_type="supergroup",
            text="Ответ в активный тикет",
            message_id=2,
            reply_to_message_id=901,
            reply_to_text="Тикет #8",
        ),
    )

    assert fixture.gateway.html_messages[-1].chat_id == CHAT_ID
    assert "Ответ в активный тикет" in fixture.gateway.html_messages[-1].text
    assert (SESSION_ID, "operator", "Ответ в активный тикет", "escalation:8") in fixture.message_core.calls


async def test_operator_reply_in_forum_topic_reaches_user() -> None:
    """``use_forum_topics=True`` — реплай внутри ветки тикета обрабатывает операторский хендлер."""
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None
    router = make_router(fixture)

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=OPERATOR_CHAT_ID,
            chat_type="supergroup",
            text="Я на связи",
            thread_id=topic_id,
            reply_to_message_id=fixture.gateway.cards[0].message_id,
        ),
    )
    assert fixture.gateway.html_messages[-1].chat_id == CHAT_ID
    assert "Я на связи" in fixture.gateway.html_messages[-1].text
    assert (SESSION_ID, "operator", "Я на связи", "escalation:7") in fixture.message_core.calls


async def test_group_message_outside_operator_chat_is_not_routed_to_client() -> None:
    """Сообщения из любых не-личных чатов, кроме операторского, игнорируются."""
    fixture = make_fixture()
    router = make_router(fixture)

    await dispatch_message(
        router,
        make_tg_message(chat_id=-100999, chat_type="supergroup", text="Привет"),
    )

    assert fixture.ai_runner.run_calls == []
    assert fixture.gateway.messages == []


async def test_private_client_message_still_reaches_user_handler() -> None:
    """Личное сообщение клиента по-прежнему обрабатывается клиентским хендлером."""
    fixture = make_fixture()
    router = make_router(fixture)

    await dispatch_message(
        router,
        make_tg_message(chat_id=CHAT_ID, chat_type="private", text="Здравствуйте!"),
    )

    assert fixture.ai_runner.run_calls[-1]["prompt"] == "Здравствуйте!"


# --- Сохранение форматирования при пересылке (Шаг 15) ----------------------


def telegram_bad_request(message: str) -> TelegramBadRequest:
    """``TelegramBadRequest`` с произвольным текстом ошибки Bot API."""
    return TelegramBadRequest(SendMessage(chat_id=1, text="x"), message)


def code_entity(text: str, fragment: str) -> list[dict[str, Any]]:
    """Сущность ``code`` для единственного вхождения ``fragment`` в ``text``."""
    offset = text.index(fragment)
    return [{"type": "code", "offset": offset, "length": len(fragment)}]


def test_format_operator_message_uses_html_text_without_re_escaping() -> None:
    html_text = "Смотри <code>код</code> и &lt;tag&gt;"

    assert format_operator_message("Смотри код и <tag>", html_text=html_text) == (f"👩‍💼 <b>Оператор:</b> {html_text}")
    assert format_operator_message("a < b & c") == "👩‍💼 <b>Оператор:</b> a &lt; b &amp; c"
    assert format_operator_message("a < b & c", html_text="") == "👩‍💼 <b>Оператор:</b> a &lt; b &amp; c"


def test_format_user_message_uses_html_text_and_keeps_ticket_prefix() -> None:
    html_text = "<b>Где</b> <code>заказ</code>?"

    assert format_user_message("Где заказ?", escalation_id=7, html_text=html_text) == (
        f"👤 <b>Пользователь (Тикет #7):</b> {html_text}"
    )
    assert format_user_message("Где заказ?", html_text=html_text) == f"👤 <b>Пользователь:</b> {html_text}"
    assert format_user_message("<tag> & x", escalation_id=7) == (
        "👤 <b>Пользователь (Тикет #7):</b> &lt;tag&gt; &amp; x"
    )
    assert format_user_message("<tag> & x", escalation_id=7, html_text="") == (
        "👤 <b>Пользователь (Тикет #7):</b> &lt;tag&gt; &amp; x"
    )


async def test_operator_reply_in_forum_topic_preserves_html_formatting() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    router = make_router(fixture)
    text = "Смотри <tag> & код"
    entities = code_entity(text, "код")

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=OPERATOR_CHAT_ID,
            chat_type="supergroup",
            text=text,
            thread_id=topic_id,
            reply_to_message_id=fixture.gateway.cards[0].message_id,
            entities=entities,
        ),
    )

    assert fixture.gateway.html_messages[-1].text == ("👩‍💼 <b>Оператор:</b> Смотри &lt;tag&gt; &amp; <code>код</code>")
    # В историю ai-runner по-прежнему попадает чистый текст без HTML-тегов.
    assert (SESSION_ID, "operator", text, "escalation:7") in fixture.message_core.calls


async def test_operator_reply_in_single_chat_preserves_html_formatting() -> None:
    fixture = make_fixture(config=make_config(use_forum_topics=False))
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    card_message_id = fixture.gateway.cards[0].message_id
    router = make_router(fixture)
    text = "Уже проверяю <tag> & код"
    entities = code_entity(text, "код")

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=OPERATOR_CHAT_ID,
            chat_type="supergroup",
            text=text,
            reply_to_message_id=card_message_id,
            entities=entities,
        ),
    )

    assert fixture.gateway.html_messages[-1].text == (
        "👩‍💼 <b>Оператор:</b> Уже проверяю &lt;tag&gt; &amp; <code>код</code>"
    )
    assert (SESSION_ID, "operator", text, "escalation:7") in fixture.message_core.calls


async def test_escalated_user_message_to_operator_preserves_html_formatting() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    router = make_router(fixture)
    text = "Оператор, проверьте <tag> & код"
    entities = code_entity(text, "код")

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=CHAT_ID,
            chat_type="private",
            text=text,
            entities=entities,
        ),
    )

    forwarded = fixture.gateway.html_messages[-1]
    assert forwarded.chat_id == OPERATOR_CHAT_ID
    assert forwarded.text == (
        "👤 <b>Пользователь (Тикет #7):</b> Оператор, проверьте &lt;tag&gt; &amp; <code>код</code>"
    )
    assert fixture.ai_runner.run_calls == []
    # В историю ai-runner сохраняется чистый текст без HTML-тегов.
    assert (SESSION_ID, "user", text, "escalation:7") in fixture.message_core.calls


async def test_active_user_message_sends_plain_text_to_ai_runner() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    router = make_router(fixture)
    text = "Проверьте <tag> & код"
    entities = code_entity(text, "код")

    await dispatch_message(
        router,
        make_tg_message(
            chat_id=CHAT_ID,
            chat_type="private",
            text=text,
            entities=entities,
        ),
    )

    assert fixture.ai_runner.run_calls[-1]["prompt"] == text


async def test_operator_reply_html_fallback_retries_with_plain_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None
    fixture.gateway.html_errors.append(telegram_bad_request("Bad Request: can't parse entities: Unsupported start tag"))
    text = "Смотри <tag> & код"
    html_text = "Смотри &lt;tag&gt; &amp; <code>код</code>"

    with caplog.at_level(logging.WARNING):
        delivered = await fixture.operator_handlers.on_operator_message(topic_id, text, html_text=html_text)

    assert delivered is True
    assert len(fixture.gateway.html_attempts) == 2
    assert "<code>код</code>" in fixture.gateway.html_attempts[0].text
    assert fixture.gateway.html_attempts[1].text == "👩‍💼 <b>Оператор:</b> Смотри &lt;tag&gt; &amp; код"
    assert fixture.gateway.html_messages[-1].text == fixture.gateway.html_attempts[1].text
    assert (SESSION_ID, "operator", text, "escalation:7") in fixture.message_core.calls
    warning = next(record for record in caplog.records if record.levelno == logging.WARNING)
    assert warning.getMessage() == "failed to send formatted html message, retrying with plain escaped text"
    assert text not in caplog.text


async def test_user_message_html_fallback_retries_with_plain_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    fixture.gateway.html_errors.append(telegram_bad_request("Bad Request: can't parse entities: Unsupported start tag"))
    text = "Проверьте <tag> & код"
    html_text = "Проверьте &lt;tag&gt; &amp; <code>код</code>"

    with caplog.at_level(logging.WARNING):
        await fixture.user_handlers.on_message(fixture.context, text, html_text=html_text)

    assert len(fixture.gateway.html_attempts) == 2
    assert "<code>код</code>" in fixture.gateway.html_attempts[0].text
    assert fixture.gateway.html_attempts[1].text == (
        "👤 <b>Пользователь (Тикет #7):</b> Проверьте &lt;tag&gt; &amp; код"
    )
    assert fixture.gateway.html_messages[-1].text == fixture.gateway.html_attempts[1].text
    assert (SESSION_ID, "user", text, "escalation:7") in fixture.message_core.calls
    warning = next(record for record in caplog.records if record.levelno == logging.WARNING)
    assert warning.getMessage() == "failed to send formatted html message, retrying with plain escaped text"
    assert text not in caplog.text


async def test_html_fallback_not_retried_without_html_text() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None
    fixture.gateway.html_errors.append(telegram_bad_request("Bad Request: can't parse entities"))

    with pytest.raises(TelegramBadRequest):
        await fixture.operator_handlers.on_operator_message(topic_id, "Я на связи")

    assert len(fixture.gateway.html_attempts) == 1
    assert fixture.gateway.html_messages == []


async def test_html_fallback_not_retried_on_fatal_bad_request() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None
    fixture.gateway.html_errors.append(telegram_bad_request("Bad Request: bot was blocked by the user"))

    with pytest.raises(TelegramBadRequest):
        await fixture.operator_handlers.on_operator_message(
            topic_id,
            "Я на связи",
            html_text="<code>Я на связи</code>",
        )

    assert len(fixture.gateway.html_attempts) == 1
    assert fixture.gateway.html_messages == []


async def test_html_fallback_not_retried_on_timeout() -> None:
    fixture = make_fixture()
    await open_session(fixture)
    await fixture.operator_handlers.handle_escalation(make_event(7))
    topic_id = fixture.gateway.cards[0].thread_id
    assert topic_id is not None
    fixture.gateway.html_errors.append(TimeoutError("telegram timeout"))

    with pytest.raises(TimeoutError):
        await fixture.operator_handlers.on_operator_message(
            topic_id,
            "Я на связи",
            html_text="<code>Я на связи</code>",
        )

    assert len(fixture.gateway.html_attempts) == 1
    assert fixture.gateway.html_messages == []
