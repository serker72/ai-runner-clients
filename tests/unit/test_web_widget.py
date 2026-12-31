"""Unit-тесты сервиса ``web_chat_widget`` (без сети, БД, RabbitMQ и Telegram API).

Покрытие:
  * каскад ``.env`` -> ``services/web_chat_widget/.env`` -> окружение ОС и валидация
    ``WebWidgetConfig`` (``telegram_bridge``, ``crm_bridge``, ``allowed_origins``);
  * HTTP-маршруты ``/health``, ``/widget/config``, ``/widget.js``, ``/demo`` и CORS;
  * ``WS /ws/chat``: история, сохранение сообщений, вызов ``ai_runner.run_agent``,
    ``maintenance_message`` при ``is_active = False`` и пересылка оператору при эскалации;
  * ``TelegramForumBridge`` (чужие чаты/топики) и ``create_operator_bridge``;
  * колбэки ``on_operator_reply`` / ``on_operator_release``;
  * идемпотентность ``EscalationHandler.on_escalation``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from aiogram.types import Chat, Message
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from starlette.websockets import WebSocketDisconnect, WebSocketState

from ai_runner_client.escalation_release import EscalationReleaseOutcome
from ai_runner_client.escalation_timeout import EscalationTimeoutMessage, TimeoutSessionState
from ai_runner_client.scenarios import AgentScenarioDefinition, CachedAgentScenario
from ai_runner_client.schemas import EscalateSessionResponse, EscalationEvent, RunResponse, SessionStatusResponse
from ai_runner_client.session_messages import SessionMessageRecorder, release_event_text
from web_chat_widget.bridges import (
    NoOpBridge,
    OperatorBridge,
    TelegramForumBridge,
    create_operator_bridge,
)
from web_chat_widget.bridges.telegram_forum import RELEASE_BUTTON_TEXT, RELEASE_CALLBACK_DATA
from web_chat_widget.connection_manager import ConnectionManager
from web_chat_widget.env_settings import WebWidgetEnvSettings
from web_chat_widget.escalation_handler import EscalationHandler
from web_chat_widget.release import EscalationTimeoutHandler, create_release_use_case
from web_chat_widget.repository import MessageSnapshot, SessionSnapshot, escalation_deadline
from web_chat_widget.routes import (
    WIDGET_SCRIPT,
    OperatorCallbacks,
    WidgetServices,
    _handle_user_message,
    chat,
    router,
)
from web_chat_widget.widget_config import WebWidgetConfig

SERVICE_CODE = "web_test_widget"
SESSION_ID = "web:web_test_widget:11111111-2222-3333-4444-555555555555"
OPERATOR_CHAT_ID = -1001234567890
BOT_TOKEN = "7000000001:AAHfake-token-for-unit-tests-000"
ALLOWED_ORIGIN = "https://shop.example"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
AGENT_ID = 101


# --- Фейки инфраструктуры -------------------------------------------------


class FakeConfigManager:
    """Заменяет ``DynamicConfigManager``: конфиг, ``is_active`` и версия из теста."""

    def __init__(
        self,
        config: WebWidgetConfig | None = None,
        *,
        is_active: bool = True,
        config_version: int = 3,
    ) -> None:
        self.current_config = config if config is not None else WebWidgetConfig()
        self.is_active = is_active
        self.config_version = config_version


class FakeChatRepository:
    """In-memory копия схемы ``web_widget`` с семантикой ``last_escalation_id``."""

    def __init__(self) -> None:
        self.sessions: dict[str, SessionSnapshot] = {}
        self.messages: list[MessageSnapshot] = []
        self.mark_calls: list[tuple[str, str | None, str | None, int]] = []
        self.release_calls: list[str] = []
        self.touch_calls: list[tuple[str, int | None]] = []
        self.activity_calls: list[tuple[str, int | None]] = []
        self.expires_calls: list[tuple[str, datetime | None]] = []
        self._next_id = 100

    def add_session(self, session_id: str = SESSION_ID, **overrides: Any) -> SessionSnapshot:
        payload: dict[str, Any] = {
            "session_id": session_id,
            "service_code": SERVICE_CODE,
            "visitor_name": "Иван Петров",
            "page_url": "https://shop.example/cart",
            "is_escalated": False,
            "bridge_type": None,
            "external_thread_id": None,
            "last_escalation_id": None,
            "escalation_activity_at": None,
            "escalation_expires_at": None,
            "operator_replied_at": None,
            "last_activity_at": None,
            "scenario_state": None,
        }
        payload.update(overrides)
        snapshot = SessionSnapshot(**payload)
        self.sessions[session_id] = snapshot
        return snapshot

    async def get_or_create_session(
        self,
        session_id: str,
        *,
        service_code: str,
        visitor_name: str | None = None,
        page_url: str | None = None,
        agent_id: int | None = None,
    ) -> SessionSnapshot:
        existing = self.sessions.get(session_id)
        if existing is None:
            return self.add_session(
                session_id,
                service_code=service_code,
                visitor_name=visitor_name,
                page_url=page_url,
                agent_id=agent_id,
            )
        updated = replace(
            existing,
            visitor_name=visitor_name or existing.visitor_name,
            page_url=page_url or existing.page_url,
            agent_id=existing.agent_id if existing.agent_id is not None else agent_id,
        )
        self.sessions[session_id] = updated
        return updated

    async def ensure_agent_id(self, session_id: str, agent_id: int) -> SessionSnapshot | None:
        """Ленивое заполнение ``agent_id`` у существующей сессии (``NULL`` -> ``agent_id``)."""
        existing = self.sessions.get(session_id)
        if existing is None:
            return None
        if existing.agent_id is None:
            updated = replace(existing, agent_id=agent_id)
            self.sessions[session_id] = updated
            return updated
        return existing

    async def get_session(self, session_id: str) -> SessionSnapshot | None:
        return self.sessions.get(session_id)

    async def get_session_by_external_thread_id(
        self,
        thread_id: str,
        *,
        bridge_type: str = "telegram",
    ) -> SessionSnapshot | None:
        return next(
            (
                row
                for row in self.sessions.values()
                if row.external_thread_id == thread_id and row.bridge_type == bridge_type
            ),
            None,
        )

    async def add_message(self, session_id: str, *, role: str, content: str) -> MessageSnapshot:
        self._require(session_id)
        self._next_id += 1
        message = MessageSnapshot(
            id=self._next_id,
            session_id=session_id,
            role=role,
            content=content,
            created_at=NOW,
        )
        self.messages.append(message)
        return message

    async def get_history(self, session_id: str, *, limit: int = 50) -> list[MessageSnapshot]:
        rows = [message for message in self.messages if message.session_id == session_id]
        return rows[-limit:]

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None:
        self._replace(session_id, is_escalated=is_escalated)

    async def set_scenario_state(self, session_id: str, state: Any) -> None:
        self._replace(session_id, scenario_state=state)

    async def mark_escalated(
        self,
        session_id: str,
        *,
        bridge_type: str | None,
        external_thread_id: str | None,
        escalation_id: int,
        timeout_minutes: int | None = None,
    ) -> datetime | None:
        self.mark_calls.append((session_id, bridge_type, external_thread_id, escalation_id))
        row = self._require(session_id)
        last = row.last_escalation_id
        expires_at = escalation_deadline(NOW, timeout_minutes)
        self._replace(
            session_id,
            is_escalated=True,
            bridge_type=bridge_type,
            external_thread_id=external_thread_id,
            last_escalation_id=escalation_id if last is None or escalation_id >= last else last,
            escalation_activity_at=NOW,
            escalation_expires_at=expires_at,
            operator_replied_at=None,
            last_activity_at=NOW,
        )
        return expires_at

    async def touch_escalation(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        self.touch_calls.append((session_id, timeout_minutes))
        row = self.sessions.get(session_id)
        if row is None or not row.is_escalated:
            return None
        expires_at = escalation_deadline(NOW, timeout_minutes)
        self._replace(
            session_id,
            operator_replied_at=NOW,
            last_activity_at=NOW,
            escalation_activity_at=NOW,
            escalation_expires_at=expires_at,
        )
        return expires_at

    async def touch_activity(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        self.activity_calls.append((session_id, timeout_minutes))
        row = self.sessions.get(session_id)
        if row is None or not row.is_escalated:
            return None
        expires_at = escalation_deadline(NOW, timeout_minutes)
        self._replace(
            session_id,
            last_activity_at=NOW,
            escalation_activity_at=NOW,
            escalation_expires_at=expires_at,
        )
        return expires_at

    async def set_escalation_expires_at(self, session_id: str, expires_at: datetime | None) -> None:
        self.expires_calls.append((session_id, expires_at))
        self._replace(session_id, escalation_expires_at=expires_at)

    async def get_timeout_state(self, session_id: str) -> TimeoutSessionState | None:
        row = self.sessions.get(session_id)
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
            for row in self.sessions.values()
            if row.is_escalated and (service_code is None or row.service_code == service_code)
        ]

    async def release_if_escalated(self, session_id: str) -> EscalationReleaseOutcome | None:
        row = self.sessions.get(session_id)
        if row is None or not row.is_escalated:
            return None
        self.release_calls.append(session_id)
        self._replace(
            session_id,
            is_escalated=False,
            external_thread_id=None,
            escalation_activity_at=None,
            escalation_expires_at=None,
            operator_replied_at=None,
            last_activity_at=None,
        )
        return EscalationReleaseOutcome(
            status="released",
            session_id=session_id,
            external_thread_id=row.external_thread_id,
            escalation_id=row.last_escalation_id,
            operator_replied=row.operator_replied_at is not None,
        )

    def roles(self, session_id: str = SESSION_ID) -> list[str]:
        return [message.role for message in self.messages if message.session_id == session_id]

    def contents(self, session_id: str = SESSION_ID) -> list[str]:
        return [message.content for message in self.messages if message.session_id == session_id]

    def _require(self, session_id: str) -> SessionSnapshot:
        row = self.sessions.get(session_id)
        if row is None:
            raise LookupError(f"session {session_id!r} is not found")
        return row

    def _replace(self, session_id: str, **changes: Any) -> None:
        self.sessions[session_id] = replace(self._require(session_id), **changes)


class FakeAgentRunner:
    """Фейк ``AiRunnerClient``: пишет вызовы и возвращает заготовленный ответ."""

    def __init__(self, response: RunResponse | None = None) -> None:
        self.response = response or RunResponse(
            agent="Dental Support",
            output="Ответ ассистента",
            session_status="active",
        )
        self.run_calls: list[dict[str, Any]] = []
        self.release_calls: list[str] = []
        self.escalate_calls: list[dict[str, Any]] = []
        self.raise_on_run: httpx.HTTPError | None = None
        self.raise_on_release: httpx.HTTPError | None = None
        self.raise_on_escalate: httpx.HTTPError | None = None
        self.escalate_response: EscalateSessionResponse | None = None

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
            escalation_id=88,
            session_id=session_id,
            agent_id=agent_id,
            status="ESCALATED",
            reason=reason,
            urgency=urgency,
            summary=summary,
            created_at=NOW,
        )


class FakeOperatorBridge:
    """Фейк ``OperatorBridge``: фиксирует открытие тикетов и пересылку сообщений."""

    bridge_type = "telegram"

    def __init__(self, thread_ids: list[str | None] | None = None) -> None:
        self.thread_ids = list(thread_ids or [])
        self.opened: list[EscalationEvent] = []
        self.forwarded: list[tuple[str, str, str]] = []
        self.closed: list[str] = []
        self.system_closed: list[tuple[str, str]] = []
        self.started = 0
        self.stopped = 0

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1

    async def open_ticket(self, event: EscalationEvent) -> str | None:
        self.opened.append(event)
        return self.thread_ids.pop(0) if self.thread_ids else "901"

    async def forward_user_message(self, thread_id: str, text: str, sender_name: str) -> None:
        self.forwarded.append((thread_id, text, sender_name))

    async def close_ticket(self, thread_id: str) -> None:
        self.closed.append(thread_id)

    async def close_ticket_by_system(
        self,
        thread_id: str,
        reason: str,
        *,
        escalation_id: int | None = None,
    ) -> None:
        self.system_closed.append((thread_id, reason))


class FakeWebSocket:
    """Минимальный двойник ``starlette.WebSocket`` для прямого вызова ``chat``."""

    def __init__(
        self,
        *,
        services: WidgetServices,
        headers: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
        incoming: list[Any] | None = None,
    ) -> None:
        self.app = SimpleNamespace(state=SimpleNamespace(services=services))
        self.headers = headers or {}
        self.query_params = query_params or {}
        self.incoming = list(incoming or [])
        self.sent: list[dict[str, Any]] = []
        self.accepted = False
        self.closed: list[int] = []
        self.client_state = WebSocketState.CONNECTING

    async def accept(self) -> None:
        self.accepted = True
        self.client_state = WebSocketState.CONNECTED

    async def receive_json(self) -> Any:
        if not self.incoming:
            raise WebSocketDisconnect(1000)
        frame = self.incoming.pop(0)
        if frame == "invalid-json":
            raise json.JSONDecodeError("Expecting value", "invalid-json", 0)
        return frame

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.client_state is not WebSocketState.CONNECTED:
            raise RuntimeError("websocket is not connected")
        self.sent.append(payload)

    async def close(self, code: int = 1000) -> None:
        self.closed.append(code)
        self.client_state = WebSocketState.DISCONNECTED

    def payloads(self, payload_type: str) -> list[dict[str, Any]]:
        return [item for item in self.sent if item.get("type") == payload_type]


class FakeBot:
    """Двойник ``aiogram.Bot``: вместо сети записывает вызовы Telegram Bot API."""

    def __init__(self) -> None:
        self.topics: list[tuple[int, str]] = []
        self.messages: list[dict[str, Any]] = []
        self.closed_topics: list[tuple[int, int]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.edits: list[dict[str, Any]] = []
        self._next_thread = 900

    async def create_forum_topic(self, *, chat_id: int, name: str) -> Any:
        self.topics.append((chat_id, name))
        self._next_thread += 1
        return SimpleNamespace(message_thread_id=self._next_thread)

    async def send_message(self, **kwargs: Any) -> Any:
        self.messages.append(kwargs)
        return SimpleNamespace(message_id=1000 + len(self.messages))

    async def close_forum_topic(self, *, chat_id: int, message_thread_id: int) -> None:
        self.closed_topics.append((chat_id, message_thread_id))

    async def edit_message_text(self, *, chat_id: int, message_id: int, text: str, **kwargs: Any) -> None:
        self.edited.append((chat_id, message_id, text))
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})


class FakeCallbackQuery:
    """Двойник ``aiogram.types.CallbackQuery`` для кнопки возврата диалога."""

    def __init__(self, message: Any) -> None:
        self.message = message
        self.answers: list[str] = []

    async def answer(self, text: str | None = None, **kwargs: Any) -> None:
        if text is not None:
            self.answers.append(text)


# --- Обвязка тестов -------------------------------------------------------


def make_config(**overrides: Any) -> WebWidgetConfig:
    # Contract-фаза: вызов агента идёт по agent_id, поэтому он задан по умолчанию.
    payload: dict[str, Any] = {"allowed_origins": [ALLOWED_ORIGIN], "default_agent_id": AGENT_ID}
    payload.update(overrides)
    return WebWidgetConfig(**payload)


def make_releaser(
    *,
    config: WebWidgetConfig | None = None,
    repository: FakeChatRepository | None = None,
    ai_runner: FakeAgentRunner | None = None,
    bridge: OperatorBridge | None = None,
    connections: ConnectionManager | None = None,
    messages: SessionMessageRecorder | None = None,
) -> Any:
    """Собирает реальный юзкейс освобождения сессии поверх фейков."""
    return create_release_use_case(
        config=FakeConfigManager(config),  # type: ignore[arg-type]
        repository=repository or FakeChatRepository(),  # type: ignore[arg-type]
        ai_runner=ai_runner or FakeAgentRunner(),
        bridge=bridge or FakeOperatorBridge(),
        connections=connections or ConnectionManager(),
        service_code=SERVICE_CODE,
        messages=messages,
    )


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


def make_messages(error: Exception | None = None) -> tuple[SessionMessageRecorder, FakeMessageCore]:
    """Пара «рекордер SDK + фейковый HTTP-клиент ядра»."""
    core = FakeMessageCore(error=error)
    return SessionMessageRecorder(core=core, service_code=SERVICE_CODE), core


def make_services(
    *,
    config: WebWidgetConfig | None = None,
    is_active: bool = True,
    repository: FakeChatRepository | None = None,
    ai_runner: FakeAgentRunner | None = None,
    bridge: FakeOperatorBridge | None = None,
    connections: ConnectionManager | None = None,
    releaser: Any = None,
    config_version: int = 3,
    messages: SessionMessageRecorder | None = None,
    scenarios: Any = None,
) -> WidgetServices:
    repository = repository or FakeChatRepository()
    ai_runner = ai_runner or FakeAgentRunner()
    bridge = bridge or FakeOperatorBridge()
    connections = connections or ConnectionManager()
    config = config or make_config()
    return WidgetServices(
        config=FakeConfigManager(config, is_active=is_active, config_version=config_version),
        repository=repository,  # type: ignore[arg-type]
        ai_runner=ai_runner,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        connections=connections,
        service_code=SERVICE_CODE,
        scenarios=scenarios,
        releaser=releaser
        or make_releaser(
            config=config,
            repository=repository,
            ai_runner=ai_runner,
            bridge=bridge,
            connections=connections,
        ),
        messages=messages,
    )


def make_app(services: WidgetServices) -> FastAPI:
    """Приложение без ``lifespan``: зависимости подставляются из фейков."""
    application = FastAPI()
    application.include_router(router)
    application.state.services = services
    return application


def make_event(escalation_id: int = 7, session_id: str = SESSION_ID) -> EscalationEvent:
    return EscalationEvent(
        escalation_id=escalation_id,
        session_id=session_id,
        service_code=SERVICE_CODE,
        agent_name="Dental Support",
        urgency="high",
        reason="Нужен живой оператор",
        summary="Посетитель хочет изменить заказ",
        client_context={
            "channel": "web",
            "full_name": "Иван Петров",
            "page_url": "https://shop.example/cart",
        },
        escalated_at=NOW,
    )


def operator_message(
    *,
    chat_id: int = OPERATOR_CHAT_ID,
    thread_id: int | None = 901,
    text: str | None = "Я на связи",
    message_id: int = 501,
    reply_to_message_id: int | None = None,
) -> Message:
    """Настоящий ``aiogram.types.Message`` без сети (``model_construct``)."""
    reply_to = (
        Message.model_construct(
            message_id=reply_to_message_id,
            date=NOW,
            chat=Chat.model_construct(id=chat_id, type="supergroup"),
            text="Карточка тикета",
        )
        if reply_to_message_id is not None
        else None
    )
    return Message.model_construct(
        message_id=message_id,
        date=NOW,
        chat=Chat.model_construct(id=chat_id, type="supergroup"),
        message_thread_id=thread_id,
        text=text,
        reply_to_message=reply_to,
    )


async def noop_reply(session_id: str, text: str) -> None:
    """Колбэк-заглушка ответа оператора для фабрики мостов."""


async def noop_release(session_id: str) -> None:
    """Колбэк-заглушка возврата диалога для фабрики мостов."""


def make_bridge(
    *,
    config: WebWidgetConfig | None = None,
    repository: FakeChatRepository | None = None,
) -> tuple[TelegramForumBridge, FakeBot, list[tuple[str, str]], list[str]]:
    """Собирает мост с подменённым ``Bot`` и записывающими колбэками."""
    replies: list[tuple[str, str]] = []
    releases: list[str] = []
    repository = repository or FakeChatRepository()
    bridge_ref: list[TelegramForumBridge] = []

    async def record_reply(session_id: str, text: str) -> None:
        replies.append((session_id, text))

    async def record_release(session_id: str) -> bool:
        """Повторяет поведение юзкейса: закрывает тикет и подтверждает освобождение."""
        releases.append(session_id)
        session = repository.sessions.get(session_id)
        if session is not None and session.external_thread_id is not None:
            await bridge_ref[0].close_ticket_by_system(session.external_thread_id, "operator")
        return True

    bridge = TelegramForumBridge(
        token=BOT_TOKEN,
        config_provider=FakeConfigManager(
            config or make_config(telegram_bridge={"operator_chat_id": OPERATOR_CHAT_ID})
        ),
        repository=repository,  # type: ignore[arg-type]
        on_operator_reply=record_reply,
        on_operator_release=record_release,
        service_code=SERVICE_CODE,
    )
    bridge_ref.append(bridge)
    bot = FakeBot()
    bridge._bot = bot  # type: ignore[assignment]
    return bridge, bot, replies, releases


# --- Конфигурация и окружение --------------------------------------------

ENV_VARS = (
    "AI_RUNNER_BASE_URL",
    "AI_RUNNER_API_KEY",
    "RABBITMQ_URL",
    "RABBITMQ_ESCALATION_EXCHANGE",
    "DATABASE_URL",
    "LOG_LEVEL",
    "APP_LOG_FORMAT",
    "SERVICE_CODE",
    "DISPLAY_NAME",
    "OPERATOR_TG_BOT_TOKEN",
)


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Рабочий каталог с корневым и сервисным ``.env`` и чистым окружением ОС."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "services" / "web_chat_widget").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    yield tmp_path


def _write_root_env(project_dir: Path, *, log_level: str = "WARNING") -> None:
    (project_dir / ".env").write_text(
        "\n".join(
            [
                "AI_RUNNER_BASE_URL=http://ai-runner:8000",
                "AI_RUNNER_API_KEY=root-api-key",
                "RABBITMQ_URL=amqp://root-user:root-pass@rabbitmq:5672/",
                "RABBITMQ_ESCALATION_EXCHANGE=support.escalations",
                "DATABASE_URL=postgresql+psycopg://root/db",
                f"LOG_LEVEL={log_level}",
                "UNRELATED_INFRA_FLAG=1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def _write_service_env(project_dir: Path, *, token: str | None = "123:service-token") -> None:
    lines = [
        "SERVICE_CODE=web_widget_test",
        "DISPLAY_NAME=Web widget (test)",
        "LOG_LEVEL=DEBUG",
        "WEB_WIDGET_PORT=8080",
    ]
    if token is not None:
        lines.append(f"OPERATOR_TG_BOT_TOKEN={token}")
    (project_dir / "services" / "web_chat_widget" / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_env_cascade_service_env_overrides_root(project_dir: Path) -> None:
    _write_root_env(project_dir)
    _write_service_env(project_dir)

    settings = WebWidgetEnvSettings()

    assert settings.service_code == "web_widget_test"
    assert settings.display_name == "Web widget (test)"
    # Сервисный .env перекрывает корневой.
    assert settings.log_level == "DEBUG"
    assert settings.ai_runner_base_url == "http://ai-runner:8000"
    assert settings.app_log_format == "json"
    # Токен моста — SecretStr и не попадает в repr.
    assert isinstance(settings.operator_tg_bot_token, SecretStr)
    assert settings.operator_tg_bot_token.get_secret_value() == "123:service-token"
    assert "service-token" not in repr(settings)
    # Посторонние ключи обоих файлов игнорируются (extra="ignore").
    assert not hasattr(settings, "UNRELATED_INFRA_FLAG")
    assert not hasattr(settings, "WEB_WIDGET_PORT")


def test_env_cascade_os_variables_have_highest_priority(
    project_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_root_env(project_dir)
    _write_service_env(project_dir)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("OPERATOR_TG_BOT_TOKEN", "999:os-token")

    settings = WebWidgetEnvSettings()

    assert settings.log_level == "ERROR"
    assert settings.operator_tg_bot_token is not None
    assert settings.operator_tg_bot_token.get_secret_value() == "999:os-token"


def test_env_operator_token_is_optional(project_dir: Path) -> None:
    _write_root_env(project_dir)
    _write_service_env(project_dir, token=None)

    settings = WebWidgetEnvSettings()

    assert settings.operator_tg_bot_token is None


def test_env_missing_required_fields_raise(project_dir: Path) -> None:
    _write_root_env(project_dir)

    with pytest.raises(ValidationError):
        WebWidgetEnvSettings()


def test_widget_config_defaults() -> None:
    config = WebWidgetConfig()

    assert config.default_agent == "Dental Support"
    assert config.allowed_origins == ["*"]
    assert config.operator_bridge == "telegram"
    assert config.telegram_bridge.operator_chat_id is None
    assert config.telegram_bridge.use_forum_topics is True
    assert config.crm_bridge.webhook_url is None
    assert config.request_timeout_seconds == 60


def test_widget_config_parses_sections_and_origins() -> None:
    config = WebWidgetConfig(
        allowed_origins=[ALLOWED_ORIGIN, "https://www.shop.example"],
        telegram_bridge={"operator_chat_id": OPERATOR_CHAT_ID, "use_forum_topics": False},
        crm_bridge={"webhook_url": "https://crm.example/hooks", "channel_id": "queue-1"},
        operator_bridge="crm",
        unknown_section={"ignored": True},
    )

    assert config.allowed_origins == [ALLOWED_ORIGIN, "https://www.shop.example"]
    assert config.telegram_bridge.operator_chat_id == OPERATOR_CHAT_ID
    assert config.telegram_bridge.use_forum_topics is False
    assert config.crm_bridge.webhook_url == "https://crm.example/hooks"
    assert config.crm_bridge.channel_id == "queue-1"
    assert config.operator_bridge == "crm"
    assert not hasattr(config, "unknown_section")


def test_widget_config_rejects_unknown_operator_bridge() -> None:
    with pytest.raises(ValidationError):
        WebWidgetConfig(operator_bridge="slack")


# --- HTTP-маршруты и CORS -------------------------------------------------


def test_health_reports_config_and_connections() -> None:
    services = make_services(config=make_config(), config_version=5)
    with TestClient(make_app(services)) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service_code": SERVICE_CODE,
        "is_active": True,
        "config_version": 5,
        "active_sessions": 0,
    }


def test_widget_config_allows_known_origin_and_sets_cors() -> None:
    services = make_services(config=make_config(widget_title="Поддержка", accent_color="#ff0000"))
    with TestClient(make_app(services)) as client:
        response = client.get("/widget/config", headers={"origin": ALLOWED_ORIGIN})

    assert response.status_code == 200
    payload = response.json()
    assert payload["widget_title"] == "Поддержка"
    assert payload["accent_color"] == "#ff0000"
    assert payload["is_active"] is True
    assert payload["maintenance_message"] == WebWidgetConfig().maintenance_message
    assert payload["release_user_notice"] == WebWidgetConfig().release_user_notice
    assert response.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert response.headers["vary"] == "Origin"
    assert response.headers["cache-control"] == "no-store"


def test_widget_config_rejects_disallowed_origin() -> None:
    services = make_services(config=make_config())
    with TestClient(make_app(services)) as client:
        response = client.get("/widget/config", headers={"origin": "https://evil.example"})

    assert response.status_code == 403
    assert response.json() == {"detail": "origin is not allowed"}


def test_widget_config_wildcard_allows_any_origin() -> None:
    services = make_services(config=WebWidgetConfig())
    with TestClient(make_app(services)) as client:
        response = client.get("/widget/config", headers={"origin": "https://any.example"})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://any.example"


def test_widget_script_is_served_with_cache_and_cors_headers() -> None:
    services = make_services(config=make_config())
    with TestClient(make_app(services)) as client:
        response = client.get("/widget.js", headers={"origin": ALLOWED_ORIGIN})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/javascript")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert "attachShadow" in response.text


def test_widget_script_reuses_stored_session_id_before_generating_new_one() -> None:
    """Ключ неймспейснут по ``service_code``, а UUID генерируется только при пустом хранилище."""
    script = WIDGET_SCRIPT.read_text(encoding="utf-8")

    # Ключ зависит от service_code и мигрирует со старого общего ключа.
    assert 'var STORAGE_PREFIX = "ai_runner_widget_session:";' in script
    assert 'var LEGACY_STORAGE_KEY = "ai_runner_widget_session_id";' in script
    assert 'STORAGE_PREFIX + (serviceCode || "default")' in script
    assert "storageRead(LEGACY_STORAGE_KEY)" in script
    assert "storageWrite(storageKey, stored)" in script

    # Кэш вкладки: повторное открытие/переподключение не генерирует новый UUID.
    assert "if (sessionCache) {\n      return sessionCache;" in script
    assert "if (!stored) {\n      stored = newSessionId();" in script
    # Чтение хранилища предшествует генерации.
    assert script.index("sessionCache") < script.index("function newSessionId()")

    # Явный сброс сессии доступен из самого виджета.
    assert 'class="reset"' in script
    assert 'resetButton.addEventListener("click", resetSession)' in script


def test_widget_config_exposes_service_code_for_storage_key() -> None:
    """``service_code`` нужен фронтенду для неймспейсинга ключа localStorage."""
    services = make_services(config=make_config())
    with TestClient(make_app(services)) as client:
        payload = client.get("/widget/config", headers={"origin": ALLOWED_ORIGIN}).json()

    assert payload["service_code"] == SERVICE_CODE


def test_widget_script_rejects_disallowed_origin() -> None:
    services = make_services(config=make_config())
    with TestClient(make_app(services)) as client:
        response = client.get("/widget.js", headers={"origin": "https://evil.example"})

    assert response.status_code == 403


def test_demo_page_is_served() -> None:
    services = make_services(config=make_config())
    with TestClient(make_app(services)) as client:
        response = client.get("/demo")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<html" in response.text.lower()


# --- WebSocket: история, ACTIVE, maintenance, эскалация -------------------


async def test_websocket_sends_history_on_connect() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    repository.messages.append(
        MessageSnapshot(id=1, session_id=SESSION_ID, role="user", content="Здравствуйте", created_at=NOW)
    )
    repository.messages.append(
        MessageSnapshot(id=2, session_id=SESSION_ID, role="assistant", content="Добрый день", created_at=NOW)
    )
    services = make_services(repository=repository)
    socket = FakeWebSocket(services=services, query_params={"session_id": SESSION_ID})

    await chat(socket, session_id=SESSION_ID)

    history = socket.payloads("history")
    assert len(history) == 1
    assert history[0]["session_id"] == SESSION_ID
    assert history[0]["is_escalated"] is False
    assert [message["role"] for message in history[0]["messages"]] == ["user", "assistant"]
    assert [message["content"] for message in history[0]["messages"]] == ["Здравствуйте", "Добрый день"]
    assert history[0]["messages"][0]["created_at"] == NOW.isoformat()
    # Нормальное завершение по WebSocketDisconnect: сокет снят с реестра.
    assert services.connections.has_connections(SESSION_ID) is False
    assert socket.closed == []


async def test_websocket_active_dialog_calls_agent_and_stores_messages() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    ai_runner = FakeAgentRunner(RunResponse(agent="Dental Support", output="Ваш заказ в пути", session_status="active"))
    services = make_services(
        config=make_config(default_agent="Dental Support", default_agent_id=AGENT_ID),
        repository=repository,
        ai_runner=ai_runner,
    )
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID, "visitor_name": "Иван Петров"},
        incoming=[{"type": "message", "text": "  Где мой заказ?  "}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert ai_runner.run_calls == [
        {
            "agent_id": AGENT_ID,
            "prompt": "Где мой заказ?",
            "session_id": SESSION_ID,
            "client_context": {
                "channel": "web",
                "service_code": SERVICE_CODE,
                "page_url": "https://shop.example/cart",
                "full_name": "Иван Петров",
            },
        }
    ]
    assert repository.roles() == ["user", "assistant"]
    assert repository.contents() == ["Где мой заказ?", "Ваш заказ в пути"]
    echoed = socket.payloads("message")
    assert [(item["role"], item["content"]) for item in echoed] == [
        ("user", "Где мой заказ?"),
        ("assistant", "Ваш заказ в пути"),
    ]


async def test_websocket_inactive_config_answers_maintenance_without_agent() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    ai_runner = FakeAgentRunner()
    services = make_services(
        config=make_config(maintenance_message="Чат на профилактике"),
        is_active=False,
        repository=repository,
        ai_runner=ai_runner,
    )
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Есть кто?"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert ai_runner.run_calls == []
    notices = socket.payloads("notice")
    assert [notice["content"] for notice in notices] == ["Чат на профилактике", "Чат на профилактике"]
    assert {notice["level"] for notice in notices} == {"warning"}
    # Сообщение пользователя всё равно сохраняется в истории.
    assert repository.contents() == ["Есть кто?"]


async def test_websocket_escalated_dialog_forwards_to_operator_bridge() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    ai_runner = FakeAgentRunner()
    bridge = FakeOperatorBridge()
    services = make_services(repository=repository, ai_runner=ai_runner, bridge=bridge)
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Оператор, вы здесь?"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert ai_runner.run_calls == []
    assert bridge.forwarded == [("901", "Оператор, вы здесь?", "Иван Петров")]
    assert socket.payloads("history")[0]["is_escalated"] is True
    assert repository.contents() == ["Оператор, вы здесь?"]


async def test_websocket_escalated_dialog_saves_user_message_to_core_history() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge = FakeOperatorBridge()
    messages, core = make_messages()
    services = make_services(repository=repository, bridge=bridge, messages=messages)
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Оператор, вы здесь?"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert core.calls == [(SESSION_ID, "user", "Оператор, вы здесь?", "escalation:7")]


async def test_websocket_escalated_save_failure_does_not_block_forwarding() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge = FakeOperatorBridge()
    messages, _ = make_messages(error=httpx.ConnectError("ai-runner is down"))
    services = make_services(repository=repository, bridge=bridge, messages=messages)
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Оператор, вы здесь?"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert bridge.forwarded == [("901", "Оператор, вы здесь?", "Иван Петров")]


async def test_websocket_escalated_without_thread_notifies_visitor() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, last_escalation_id=7)
    bridge = FakeOperatorBridge()
    services = make_services(
        config=make_config(escalation_user_notice="Оператор скоро ответит"),
        repository=repository,
        bridge=bridge,
    )
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Ау"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert bridge.forwarded == []
    assert [notice["content"] for notice in socket.payloads("notice")] == ["Оператор скоро ответит"]


async def test_websocket_agent_failure_sends_error_fallback() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    ai_runner = FakeAgentRunner()
    ai_runner.raise_on_run = httpx.ConnectError("ai-runner is down")
    services = make_services(
        config=make_config(error_fallback_message="Попробуйте ещё раз"),
        repository=repository,
        ai_runner=ai_runner,
    )
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Привет"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert repository.roles() == ["user"]
    notices = socket.payloads("notice")
    assert [(notice["content"], notice["level"]) for notice in notices] == [("Попробуйте ещё раз", "error")]


async def test_websocket_agent_escalation_marks_session_and_notifies() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    ai_runner = FakeAgentRunner(
        RunResponse(agent="Dental Support", output="Подключаю оператора", session_status="escalated", escalated=True)
    )
    messages, core = make_messages()
    services = make_services(
        config=make_config(escalation_user_notice="Подключаю оператора"),
        repository=repository,
        ai_runner=ai_runner,
        messages=messages,
    )
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Хочу к человеку"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert repository.sessions[SESSION_ID].is_escalated is True
    assert repository.roles() == ["user", "assistant"]
    assert [notice["content"] for notice in socket.payloads("notice")] == ["Подключаю оператора"]
    # Системное сообщение об эскалации пишет ai-runner, виджет его не дублирует.
    assert not any(call[1] == "system" for call in core.calls)


async def test_websocket_rejects_disallowed_origin() -> None:
    services = make_services(config=make_config())
    socket = FakeWebSocket(
        services=services,
        headers={"origin": "https://evil.example"},
        query_params={"session_id": SESSION_ID},
    )

    await chat(socket, session_id=SESSION_ID)

    assert socket.accepted is False
    assert socket.closed == [4403]
    assert socket.sent == []


async def test_websocket_invalid_json_does_not_break_connection() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    ai_runner = FakeAgentRunner()
    services = make_services(repository=repository, ai_runner=ai_runner)
    socket = FakeWebSocket(
        services=services,
        query_params={"session_id": SESSION_ID},
        incoming=["invalid-json", {"type": "message", "text": "После ошибки"}],
    )

    await chat(socket, session_id=SESSION_ID)

    notices = socket.payloads("notice")
    assert [(notice["content"], notice["level"]) for notice in notices] == [("Некорректный формат сообщения.", "error")]
    assert repository.contents() == ["После ошибки", "Ответ ассистента"]
    assert len(ai_runner.run_calls) == 1


# --- TelegramForumBridge --------------------------------------------------


async def test_bridge_open_ticket_creates_topic_card_and_release_button() -> None:
    bridge, bot, _, _ = make_bridge()

    thread_id = await bridge.open_ticket(make_event(7))

    assert thread_id == "901"
    topic_chat_id, topic_name = bot.topics[0]
    assert topic_chat_id == OPERATOR_CHAT_ID
    assert topic_name == "🌐 [Web] 🔴 #7 [high] Иван Петров"

    card = bot.messages[0]
    assert card["chat_id"] == OPERATOR_CHAT_ID
    assert card["message_thread_id"] == 901
    assert "#7" in card["text"]
    assert "Dental Support" in card["text"]
    assert "https://shop.example/cart" in card["text"]
    assert "Иван Петров" in card["text"]
    button = card["reply_markup"].inline_keyboard[0][0]
    assert button.text == RELEASE_BUTTON_TEXT
    assert button.callback_data == RELEASE_CALLBACK_DATA


def make_single_chat_config() -> WebWidgetConfig:
    """Конфиг единого чата: ``use_forum_topics=False``."""
    return make_config(telegram_bridge={"operator_chat_id": OPERATOR_CHAT_ID, "use_forum_topics": False})


async def test_bridge_without_forum_topics_sends_card_with_release_button_and_msg_id() -> None:
    bridge, bot, _, _ = make_bridge(config=make_single_chat_config())

    external_id = await bridge.open_ticket(make_event(7))

    assert external_id == "msg:1001"
    assert bot.topics == []
    card = bot.messages[0]
    assert card["chat_id"] == OPERATOR_CHAT_ID
    assert card["message_thread_id"] is None
    assert "#7" in card["text"]
    button = card["reply_markup"].inline_keyboard[0][0]
    assert button.text == RELEASE_BUTTON_TEXT
    assert button.callback_data == RELEASE_CALLBACK_DATA
    # Карточка привязана к активному тикету единого чата.
    assert bridge._message_to_ticket[1001] == "msg:1001"
    assert list(bridge._active_single_chat_tickets) == ["msg:1001"]


async def test_bridge_single_chat_forward_user_message_replies_to_card() -> None:
    bridge, bot, _, _ = make_bridge(config=make_single_chat_config())
    await bridge.open_ticket(make_event(7))

    await bridge.forward_user_message("msg:1001", "Где мой заказ?", "Иван")

    assert len(bot.messages) == 2
    forwarded = bot.messages[1]
    assert forwarded["chat_id"] == OPERATOR_CHAT_ID
    assert forwarded["reply_to_message_id"] == 1001
    assert "message_thread_id" not in forwarded
    assert "Иван" in forwarded["text"]
    assert "Где мой заказ?" in forwarded["text"]
    # Пересланная реплика клиента тоже привязывается к тикету.
    assert bridge._message_to_ticket[1002] == "msg:1001"


async def test_bridge_single_chat_operator_reply_to_card_reaches_session() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:1001",
        last_escalation_id=7,
    )
    bridge, _, replies, _ = make_bridge(config=make_single_chat_config(), repository=repository)
    await bridge.open_ticket(make_event(7))

    await bridge._on_message(operator_message(thread_id=None, reply_to_message_id=1001))

    assert replies == [(SESSION_ID, "Я на связи")]


async def test_bridge_single_chat_operator_reply_to_visitor_message_reaches_session() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:1001",
        last_escalation_id=7,
    )
    bridge, _, replies, _ = make_bridge(config=make_single_chat_config(), repository=repository)
    await bridge.open_ticket(make_event(7))
    await bridge.forward_user_message("msg:1001", "Где мой заказ?", "Иван")

    # Reply на пересланную реплику клиента (message_id = 1002).
    await bridge._on_message(operator_message(thread_id=None, reply_to_message_id=1002))

    assert replies == [(SESSION_ID, "Я на связи")]


async def test_bridge_single_chat_operator_reply_without_reply_single_ticket() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:1001",
        last_escalation_id=7,
    )
    bridge, _, replies, _ = make_bridge(config=make_single_chat_config(), repository=repository)
    await bridge.open_ticket(make_event(7))

    await bridge._on_message(operator_message(thread_id=None))

    assert replies == [(SESSION_ID, "Я на связи")]


async def test_bridge_single_chat_operator_reply_without_reply_multiple_tickets_sends_hint() -> None:
    second_session_id = "web:web_test_widget:99999999-2222-3333-4444-555555555555"
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:1001",
        last_escalation_id=7,
    )
    repository.add_session(
        second_session_id,
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:1002",
        last_escalation_id=8,
    )
    bridge, bot, replies, _ = make_bridge(config=make_single_chat_config(), repository=repository)
    await bridge.open_ticket(make_event(7))
    await bridge.open_ticket(make_event(8, session_id=second_session_id))
    bot.messages.clear()

    await bridge._on_message(operator_message(thread_id=None, message_id=777))

    assert replies == []
    assert len(bot.messages) == 1
    hint = bot.messages[0]
    assert hint["chat_id"] == OPERATOR_CHAT_ID
    assert hint["reply_to_message_id"] == 777
    assert "Ответить" in hint["text"]
    assert "Reply" in hint["text"]


async def test_bridge_single_chat_operator_reply_without_active_ticket_is_ignored() -> None:
    bridge, bot, replies, _ = make_bridge(config=make_single_chat_config())

    await bridge._on_message(operator_message(thread_id=None))

    assert replies == []
    assert bot.messages == []


async def test_bridge_single_chat_operator_release_closes_without_forum_topic() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:1001",
        last_escalation_id=7,
    )
    bridge, bot, _, releases = make_bridge(config=make_single_chat_config(), repository=repository)
    await bridge.open_ticket(make_event(7))
    callback = FakeCallbackQuery(operator_message(thread_id=None, message_id=1001))

    await bridge._on_release(callback)

    assert releases == [SESSION_ID]
    # Единый чат: топик не закрывается.
    assert bot.closed_topics == []
    assert len(bot.edited) == 1
    edited_chat_id, edited_message_id, edited_text = bot.edited[0]
    assert (edited_chat_id, edited_message_id) == (OPERATOR_CHAT_ID, 1001)
    assert "закрыт" in edited_text
    # Привязка карточки и активный тикет очищены.
    assert "msg:1001" not in bridge._active_single_chat_tickets
    assert 1001 not in bridge._message_to_ticket
    assert callback.answers == ["Диалог возвращён ассистенту"]


async def test_bridge_without_operator_chat_does_not_deliver() -> None:
    bridge, bot, _, _ = make_bridge(config=make_config())

    thread_id = await bridge.open_ticket(make_event(7))

    assert thread_id is None
    assert bot.topics == []
    assert bot.messages == []


async def test_bridge_answers_only_own_topic_messages() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge, _, replies, _ = make_bridge(repository=repository)

    # Свой чат и свой топик: ответ уходит в сессию.
    await bridge._on_message(operator_message())
    # Чужой чат супергруппы игнорируется.
    await bridge._on_message(operator_message(chat_id=-1009999999999))
    # Топик tg_universal_bot (нет сессии с bridge_type="telegram") игнорируется.
    await bridge._on_message(operator_message(thread_id=555))
    # Сообщение вне топика игнорируется.
    await bridge._on_message(operator_message(thread_id=None))
    # Не-текстовое сообщение игнорируется.
    await bridge._on_message(operator_message(text=None))

    assert replies == [(SESSION_ID, "Я на связи")]


async def test_bridge_ignores_topic_of_another_bridge_type() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="crm", external_thread_id="777", last_escalation_id=7)
    bridge, _, replies, _ = make_bridge(repository=repository)

    await bridge._on_message(operator_message(thread_id=777))

    assert replies == []


async def test_bridge_release_from_own_topic_closes_and_edits_card() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge, bot, _, releases = make_bridge(repository=repository)
    callback = FakeCallbackQuery(operator_message(message_id=501))

    await bridge._on_release(callback)

    assert releases == [SESSION_ID]
    assert bot.closed_topics == [(OPERATOR_CHAT_ID, 901)]
    assert len(bot.edited) == 1
    edited_chat_id, edited_message_id, edited_text = bot.edited[0]
    assert (edited_chat_id, edited_message_id) == (OPERATOR_CHAT_ID, 501)
    assert "закрыт" in edited_text
    assert callback.answers == ["Диалог возвращён ассистенту"]


async def test_bridge_release_from_foreign_topic_is_ignored() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge, bot, _, releases = make_bridge(repository=repository)
    callback = FakeCallbackQuery(operator_message(thread_id=555))

    await bridge._on_release(callback)

    assert releases == []
    assert bot.closed_topics == []
    assert bot.edited == []
    assert callback.answers == []


async def test_bridge_forward_user_message_formats_and_escapes_text() -> None:
    bridge, bot, _, _ = make_bridge()

    await bridge.forward_user_message("901", "<script>alert(1)</script>", "Иван")

    forwarded = bot.messages[0]
    assert forwarded["chat_id"] == OPERATOR_CHAT_ID
    assert forwarded["message_thread_id"] == 901
    assert "Иван" in forwarded["text"]
    assert "&lt;script&gt;" in forwarded["text"]
    assert "<script>" not in forwarded["text"]


async def test_bridge_forward_user_message_without_config_is_noop() -> None:
    bridge, bot, _, _ = make_bridge(config=make_config())

    await bridge.forward_user_message("901", "текст", "Иван")

    assert bot.messages == []


# --- create_operator_bridge ----------------------------------------------


async def test_create_operator_bridge_returns_telegram_bridge_with_token() -> None:
    bridge = create_operator_bridge(
        config_provider=FakeConfigManager(make_config()),
        repository=FakeChatRepository(),  # type: ignore[arg-type]
        token=SecretStr(BOT_TOKEN),
        on_operator_reply=noop_reply,
        on_operator_release=noop_release,
        service_code=SERVICE_CODE,
    )

    assert isinstance(bridge, TelegramForumBridge)
    assert bridge.bridge_type == "telegram"


async def test_create_operator_bridge_falls_back_without_token() -> None:
    bridge = create_operator_bridge(
        config_provider=FakeConfigManager(make_config()),
        repository=FakeChatRepository(),  # type: ignore[arg-type]
        token=None,
        on_operator_reply=noop_reply,
        on_operator_release=noop_release,
        service_code=SERVICE_CODE,
    )

    assert isinstance(bridge, NoOpBridge)
    assert bridge.bridge_type == "none"
    assert await bridge.open_ticket(make_event(7)) is None


@pytest.mark.parametrize("operator_bridge", ["crm", "none"])
async def test_create_operator_bridge_uses_noop_for_crm_and_none(operator_bridge: str) -> None:
    bridge = create_operator_bridge(
        config_provider=FakeConfigManager(make_config(operator_bridge=operator_bridge)),
        repository=FakeChatRepository(),  # type: ignore[arg-type]
        token=SecretStr(BOT_TOKEN),
        on_operator_reply=noop_reply,
        on_operator_release=noop_release,
        service_code=SERVICE_CODE,
    )

    assert isinstance(bridge, NoOpBridge)
    # CRM и none не доставляют тикеты, но сервис продолжает работать.
    assert await bridge.open_ticket(make_event(7)) is None


# --- Колбэки оператора ----------------------------------------------------


def make_callbacks(
    *,
    config: WebWidgetConfig | None = None,
    repository: FakeChatRepository | None = None,
    ai_runner: FakeAgentRunner | None = None,
    bridge: FakeOperatorBridge | None = None,
    connections: ConnectionManager | None = None,
    releaser: Any = None,
    timer: Any = None,
    timeout_minutes: Any = None,
    messages: SessionMessageRecorder | None = None,
) -> tuple[OperatorCallbacks, FakeChatRepository, FakeAgentRunner, ConnectionManager]:
    repository = repository or FakeChatRepository()
    ai_runner = ai_runner or FakeAgentRunner()
    bridge = bridge or FakeOperatorBridge()
    connections = connections or ConnectionManager()
    callbacks = OperatorCallbacks(
        repository=repository,  # type: ignore[arg-type]
        connections=connections,
        releaser=releaser
        or make_releaser(
            config=config,
            repository=repository,
            ai_runner=ai_runner,
            bridge=bridge,
            connections=connections,
        ),
        timer=timer,
        timeout_minutes=timeout_minutes,
        service_code=SERVICE_CODE,
        messages=messages,
    )
    return callbacks, repository, ai_runner, connections


async def test_on_operator_reply_is_stored_and_pushed_to_socket() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901")
    connections = ConnectionManager()
    callbacks, repository, _, _ = make_callbacks(repository=repository, connections=connections)
    socket = FakeWebSocket(services=make_services(repository=repository, connections=connections))
    await socket.accept()
    await connections.connect(SESSION_ID, socket)  # type: ignore[arg-type]

    await callbacks.on_operator_reply(SESSION_ID, "Я на связи")

    assert repository.roles() == ["operator"]
    assert repository.contents() == ["Я на связи"]
    delivered = socket.payloads("message")
    assert [(item["role"], item["content"]) for item in delivered] == [("operator", "Я на связи")]


async def test_on_operator_reply_without_open_socket_keeps_history() -> None:
    """Пользователь закрыл вкладку: активных сокетов нет, ответ всё равно сохранён."""
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901")
    connections = ConnectionManager()
    callbacks, repository, _, _ = make_callbacks(repository=repository, connections=connections)

    await callbacks.on_operator_reply(SESSION_ID, "Ответ без вкладки")

    assert connections.has_connections(SESSION_ID) is False
    assert repository.contents() == ["Ответ без вкладки"]
    history = await repository.get_history(SESSION_ID)
    assert [(message.role, message.content) for message in history] == [("operator", "Ответ без вкладки")]


async def test_on_operator_reply_drops_stale_socket() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901")
    connections = ConnectionManager()
    callbacks, repository, _, _ = make_callbacks(repository=repository, connections=connections)
    socket = FakeWebSocket(services=make_services(repository=repository, connections=connections))
    # Сокет числится в реестре, но соединение уже закрыто на транспортном уровне.
    await connections.connect(SESSION_ID, socket)  # type: ignore[arg-type]

    await callbacks.on_operator_reply(SESSION_ID, "Поздний ответ")

    assert socket.sent == []
    assert connections.has_connections(SESSION_ID) is False
    assert repository.contents() == ["Поздний ответ"]


async def test_on_operator_reply_for_unknown_session_is_ignored() -> None:
    callbacks, repository, _, _ = make_callbacks()

    await callbacks.on_operator_reply("web:unknown", "Кому это?")

    assert repository.messages == []


async def test_on_operator_release_resets_escalation_and_notifies() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    connections = ConnectionManager()
    callbacks, repository, ai_runner, _ = make_callbacks(
        config=make_config(release_user_notice="Оператор завершил диалог"),
        repository=repository,
        connections=connections,
    )
    socket = FakeWebSocket(services=make_services(repository=repository, connections=connections))
    await socket.accept()
    await connections.connect(SESSION_ID, socket)  # type: ignore[arg-type]

    await callbacks.on_operator_release(SESSION_ID)

    assert ai_runner.release_calls == [SESSION_ID]
    session = repository.sessions[SESSION_ID]
    assert session.is_escalated is False
    assert session.external_thread_id is None
    # last_escalation_id сохраняется: повторный EscalationEvent будет отброшен.
    assert session.last_escalation_id == 7
    assert repository.roles() == ["system"]
    delivered = socket.payloads("message")
    assert [(item["role"], item["content"]) for item in delivered] == [("system", "Оператор завершил диалог")]


async def test_on_operator_release_tolerates_ai_runner_failure() -> None:
    """Сбой ядра не снимает эскалацию: оператор или таймер повторят попытку."""
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    ai_runner = FakeAgentRunner()
    ai_runner.raise_on_release = httpx.ConnectError("ai-runner is down")
    callbacks, repository, _, _ = make_callbacks(repository=repository, ai_runner=ai_runner)

    released = await callbacks.on_operator_release(SESSION_ID)

    assert released is False
    session = repository.sessions[SESSION_ID]
    assert session.is_escalated is True
    assert session.external_thread_id == "901"
    assert session.last_escalation_id == 7
    assert repository.roles() == []


async def test_on_operator_release_for_unknown_session_is_ignored() -> None:
    callbacks, repository, ai_runner, _ = make_callbacks()

    await callbacks.on_operator_release("web:unknown")

    assert ai_runner.release_calls == ["web:unknown"]
    assert repository.messages == []


async def test_operator_reply_is_saved_to_core_history() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    messages, core = make_messages()
    callbacks, _, _, _ = make_callbacks(repository=repository, messages=messages)

    await callbacks.on_operator_reply(SESSION_ID, "Я на связи")

    assert core.calls == [(SESSION_ID, "operator", "Я на связи", "escalation:7")]


async def test_core_message_failure_does_not_block_operator_reply() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901")
    connections = ConnectionManager()
    messages, core = make_messages(error=httpx.ConnectError("ai-runner is down"))
    callbacks, _, _, _ = make_callbacks(repository=repository, connections=connections, messages=messages)
    socket = FakeWebSocket(services=make_services(repository=repository, connections=connections))
    await socket.accept()
    await connections.connect(SESSION_ID, socket)  # type: ignore[arg-type]

    await callbacks.on_operator_reply(SESSION_ID, "Я на связи")

    assert core.calls == []
    delivered = socket.payloads("message")
    assert [(item["role"], item["content"]) for item in delivered] == [("operator", "Я на связи")]


async def test_escalation_does_not_save_system_event_to_core_history() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    bridge = FakeOperatorBridge(thread_ids=["901"])
    messages, core = make_messages()
    handler = EscalationHandler(
        repository=repository,
        bridge=bridge,
        service_code=SERVICE_CODE,
        messages=messages,
    )

    await handler.on_escalation(make_event(7))

    # Системное сообщение «Диалог переведён на оператора.» пишет сам ai-runner.
    assert core.calls == []


async def test_escalation_duplicate_does_not_repeat_system_event() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge = FakeOperatorBridge()
    messages, core = make_messages()
    handler = EscalationHandler(
        repository=repository,
        bridge=bridge,
        service_code=SERVICE_CODE,
        messages=messages,
    )

    await handler.on_escalation(make_event(7))

    assert core.calls == []


async def test_operator_release_records_system_event() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    messages, core = make_messages()
    releaser = make_releaser(repository=repository, messages=messages)
    callbacks, _, _, _ = make_callbacks(repository=repository, releaser=releaser)

    released = await callbacks.on_operator_release(SESSION_ID)

    assert released is True
    assert (SESSION_ID, "system", release_event_text("operator"), "escalation:7") in core.calls


# --- Идемпотентность EscalationHandler -----------------------------------


async def test_escalation_opens_ticket_and_stores_thread() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    bridge = FakeOperatorBridge(thread_ids=["901"])
    handler = EscalationHandler(repository=repository, bridge=bridge, service_code=SERVICE_CODE)

    await handler.on_escalation(make_event(7))

    assert [event.escalation_id for event in bridge.opened] == [7]
    session = repository.sessions[SESSION_ID]
    assert session.is_escalated is True
    assert session.bridge_type == "telegram"
    assert session.external_thread_id == "901"
    assert session.last_escalation_id == 7
    assert repository.mark_calls == [(SESSION_ID, "telegram", "901", 7)]


async def test_escalation_duplicate_id_does_not_open_ticket_twice() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge = FakeOperatorBridge()
    handler = EscalationHandler(repository=repository, bridge=bridge, service_code=SERVICE_CODE)

    await handler.on_escalation(make_event(7))
    await handler.on_escalation(make_event(5))

    assert bridge.opened == []
    assert repository.mark_calls == []
    assert repository.messages == []
    assert repository.sessions[SESSION_ID].last_escalation_id == 7


async def test_escalation_reuses_existing_thread() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=3)
    bridge = FakeOperatorBridge(thread_ids=["999"])
    handler = EscalationHandler(repository=repository, bridge=bridge, service_code=SERVICE_CODE)

    await handler.on_escalation(make_event(8))

    assert bridge.opened == []
    assert repository.mark_calls == [(SESSION_ID, "telegram", "901", 8)]
    session = repository.sessions[SESSION_ID]
    assert session.external_thread_id == "901"
    assert session.last_escalation_id == 8


async def test_escalation_for_unknown_session_is_ignored() -> None:
    repository = FakeChatRepository()
    bridge = FakeOperatorBridge()
    handler = EscalationHandler(repository=repository, bridge=bridge, service_code=SERVICE_CODE)

    await handler.on_escalation(make_event(7))

    assert bridge.opened == []
    assert repository.mark_calls == []


# --- Отмена пользователем и автовозврат по таймауту ----------------------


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


def make_timeout_handler(
    *,
    repository: FakeChatRepository,
    releaser: Any,
    timer: FakeTimer,
    ai_runner: FakeAgentRunner | None = None,
    bridge: FakeOperatorBridge | None = None,
    connections: ConnectionManager | None = None,
    config: WebWidgetConfig | None = None,
) -> EscalationTimeoutHandler:
    return EscalationTimeoutHandler(
        repository=repository,  # type: ignore[arg-type]
        timer=timer,
        releaser=releaser,
        clock=lambda: NOW,
        service_code=SERVICE_CODE,
    )


def make_timeout_message(*, escalation_id: int = 7, expected_expires_at: datetime = NOW) -> EscalationTimeoutMessage:
    return EscalationTimeoutMessage(
        session_id=SESSION_ID,
        service_code=SERVICE_CODE,
        escalation_id=escalation_id,
        expected_expires_at=expected_expires_at,
    )


def test_widget_config_exposes_user_cancel_settings() -> None:
    config = make_config(allow_user_cancel_escalation=False, user_cancel_notice="Отменено")
    services = make_services(config=config)
    with TestClient(make_app(services)) as client:
        payload = client.get("/widget/config", headers={"origin": ALLOWED_ORIGIN}).json()

    assert payload["allow_user_cancel_escalation"] is False
    assert payload["user_cancel_notice"] == "Отменено"
    assert payload["timeout_release_notice"] == WebWidgetConfig().timeout_release_notice


async def test_websocket_cancel_escalation_releases_session() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge = FakeOperatorBridge()
    connections = ConnectionManager()
    services = make_services(
        config=make_config(user_cancel_notice="Вы отменили вызов"),
        repository=repository,
        bridge=bridge,
        connections=connections,
    )
    socket = FakeWebSocket(services=services, incoming=[{"type": "cancel_escalation"}])

    await chat(socket, SESSION_ID)  # type: ignore[arg-type]

    session = repository.sessions[SESSION_ID]
    assert session.is_escalated is False
    assert session.external_thread_id is None
    assert session.last_escalation_id == 7
    assert bridge.system_closed == [("901", "user_cancel")]
    assert [item["content"] for item in socket.payloads("message")] == ["Вы отменили вызов"]
    assert socket.payloads("escalation_state")[-1]["is_escalated"] is False


async def test_websocket_cancel_is_ignored_when_disabled() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    services = make_services(
        config=make_config(allow_user_cancel_escalation=False),
        repository=repository,
    )
    socket = FakeWebSocket(services=services, incoming=[{"type": "cancel_escalation"}])

    await chat(socket, SESSION_ID)  # type: ignore[arg-type]

    assert repository.sessions[SESSION_ID].is_escalated is True
    assert socket.payloads("notice")[0]["level"] == "warning"


def test_cancel_escalation_endpoint_releases_session() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge = FakeOperatorBridge()
    services = make_services(
        config=make_config(user_cancel_notice="Отмена принята"),
        repository=repository,
        bridge=bridge,
    )
    with TestClient(make_app(services)) as client:
        response = client.post(
            f"/api/sessions/{SESSION_ID}/cancel-escalation",
            headers={"origin": ALLOWED_ORIGIN},
        )

    assert response.status_code == 200
    assert response.json() == {"session_id": SESSION_ID, "status": "released"}
    assert response.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert repository.sessions[SESSION_ID].is_escalated is False
    assert bridge.system_closed == [("901", "user_cancel")]


def test_cancel_escalation_endpoint_rejects_foreign_origin() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    services = make_services(config=make_config(), repository=repository)
    with TestClient(make_app(services)) as client:
        response = client.post(
            f"/api/sessions/{SESSION_ID}/cancel-escalation",
            headers={"origin": "https://evil.example"},
        )

    assert response.status_code == 403
    assert repository.sessions[SESSION_ID].is_escalated is True


def test_cancel_escalation_endpoint_respects_config_flag() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    services = make_services(
        config=make_config(allow_user_cancel_escalation=False),
        repository=repository,
    )
    with TestClient(make_app(services)) as client:
        response = client.post(
            f"/api/sessions/{SESSION_ID}/cancel-escalation",
            headers={"origin": ALLOWED_ORIGIN},
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "user cancel is disabled"}
    assert repository.sessions[SESSION_ID].is_escalated is True


async def test_expired_escalation_is_released_on_incoming_message() -> None:
    """Ленивая страховка: просроченный срок возвращает диалог ассистенту до вызова агента."""
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_activity_at=NOW - timedelta(minutes=40),
        escalation_expires_at=NOW - timedelta(minutes=10),
    )
    bridge = FakeOperatorBridge()
    ai_runner = FakeAgentRunner()
    services = make_services(
        config=make_config(timeout_release_notice="Оператор не подключился"),
        repository=repository,
        ai_runner=ai_runner,
        bridge=bridge,
    )
    socket = FakeWebSocket(services=services, incoming=[{"type": "message", "text": "Ау?"}])

    await chat(socket, SESSION_ID)  # type: ignore[arg-type]

    assert repository.sessions[SESSION_ID].is_escalated is False
    assert bridge.system_closed == [("901", "timeout")]
    assert bridge.forwarded == []
    assert [call["prompt"] for call in ai_runner.run_calls] == ["Ау?"]
    assert "Оператор не подключился" in repository.contents()


async def test_active_escalation_still_forwards_message_to_operator() -> None:
    now = datetime.now(UTC)
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_activity_at=now,
        escalation_expires_at=now + timedelta(minutes=30),
    )
    bridge = FakeOperatorBridge()
    ai_runner = FakeAgentRunner()
    services = make_services(repository=repository, ai_runner=ai_runner, bridge=bridge)
    socket = FakeWebSocket(services=services, incoming=[{"type": "message", "text": "Оператор, вы здесь?"}])

    await chat(socket, SESSION_ID)  # type: ignore[arg-type]

    assert bridge.forwarded == [("901", "Оператор, вы здесь?", "Иван Петров")]
    assert ai_runner.run_calls == []


async def test_timeout_handler_releases_when_deadline_passed() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_expires_at=NOW,
    )
    bridge = FakeOperatorBridge()
    timer = FakeTimer()
    services = make_services(
        config=make_config(timeout_release_notice="Время вышло"),
        repository=repository,
        bridge=bridge,
    )
    handler = make_timeout_handler(repository=repository, releaser=services.releaser, timer=timer)

    await handler.on_timeout(make_timeout_message())

    assert repository.sessions[SESSION_ID].is_escalated is False
    assert bridge.system_closed == [("901", "timeout")]
    assert timer.scheduled == []


async def test_timeout_handler_reschedules_newer_deadline() -> None:
    future = NOW + timedelta(minutes=5)
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_expires_at=future,
    )
    timer = FakeTimer()
    services = make_services(repository=repository)
    handler = make_timeout_handler(repository=repository, releaser=services.releaser, timer=timer)

    await handler.on_timeout(make_timeout_message(expected_expires_at=future))

    assert repository.sessions[SESSION_ID].is_escalated is True
    assert timer.scheduled == [(SESSION_ID, 7, future)]


async def test_timeout_after_operator_reply_uses_inactivity_notice_and_system_event() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_activity_at=NOW - timedelta(minutes=10),
        escalation_expires_at=NOW + timedelta(minutes=20),
    )
    timer = FakeTimer()
    callbacks, repository, _, _ = make_callbacks(
        repository=repository,
        timer=timer,
        timeout_minutes=lambda: 30,
    )
    await callbacks.on_operator_reply(SESSION_ID, "Я на связи")
    session = repository.sessions[SESSION_ID]
    assert session.operator_replied_at == NOW
    assert session.last_activity_at == NOW

    messages, core = make_messages()
    bridge = FakeOperatorBridge()
    releaser = make_releaser(
        config=make_config(),
        repository=repository,
        bridge=bridge,
        messages=messages,
    )
    handler = make_timeout_handler(repository=repository, releaser=releaser, timer=timer)
    await repository.set_escalation_expires_at(SESSION_ID, NOW)

    await handler.on_timeout(make_timeout_message())

    session = repository.sessions[SESSION_ID]
    assert session.is_escalated is False
    assert session.operator_replied_at is None
    assert session.last_activity_at is None
    assert WebWidgetConfig().timeout_release_notice_after_reply in repository.contents()
    assert (
        SESSION_ID,
        "system",
        release_event_text("timeout", operator_replied=True),
        "escalation:7",
    ) in core.calls


async def test_timeout_save_system_failure_still_releases_and_notifies() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_expires_at=NOW,
    )
    bridge = FakeOperatorBridge()
    messages, _ = make_messages(error=httpx.ConnectError("ai-runner is down"))
    releaser = make_releaser(
        config=make_config(timeout_release_notice="Оператор не подключился"),
        repository=repository,
        bridge=bridge,
        messages=messages,
    )
    handler = make_timeout_handler(repository=repository, releaser=releaser, timer=FakeTimer())

    await handler.on_timeout(make_timeout_message())

    assert repository.sessions[SESSION_ID].is_escalated is False
    assert "Оператор не подключился" in repository.contents()


async def test_timeout_handler_ignores_released_session() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=False, last_escalation_id=7)
    timer = FakeTimer()
    services = make_services(repository=repository)
    handler = make_timeout_handler(repository=repository, releaser=services.releaser, timer=timer)

    await handler.on_timeout(make_timeout_message())

    assert repository.release_calls == []
    assert timer.scheduled == []


async def test_apply_timeout_config_disables_autoreturn() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_activity_at=NOW,
        escalation_expires_at=NOW + timedelta(minutes=30),
    )
    timer = FakeTimer()
    services = make_services(repository=repository)
    handler = make_timeout_handler(repository=repository, releaser=services.releaser, timer=timer)

    await handler.apply_timeout_config(None)

    assert repository.expires_calls == [(SESSION_ID, None)]
    assert repository.sessions[SESSION_ID].escalation_expires_at is None
    assert timer.scheduled == []


async def test_apply_timeout_config_reschedules_open_escalations() -> None:
    now = datetime.now(UTC)
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_activity_at=now,
        escalation_expires_at=now + timedelta(minutes=60),
    )
    timer = FakeTimer()
    services = make_services(repository=repository)
    handler = make_timeout_handler(repository=repository, releaser=services.releaser, timer=timer)

    await handler.apply_timeout_config(15)

    expected = now + timedelta(minutes=15)
    assert repository.sessions[SESSION_ID].escalation_expires_at == expected
    assert timer.scheduled == [(SESSION_ID, 7, expected)]


async def test_apply_timeout_config_releases_expired_escalations() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_activity_at=NOW - timedelta(hours=2),
        escalation_expires_at=NOW + timedelta(hours=1),
    )
    bridge = FakeOperatorBridge()
    timer = FakeTimer()
    services = make_services(
        config=make_config(timeout_release_notice="Время вышло"),
        repository=repository,
        bridge=bridge,
    )
    handler = make_timeout_handler(repository=repository, releaser=services.releaser, timer=timer)

    await handler.apply_timeout_config(30)

    assert repository.sessions[SESSION_ID].is_escalated is False
    assert bridge.system_closed == [("901", "timeout")]
    assert timer.scheduled == []


async def test_escalation_schedules_timeout_timer() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    bridge = FakeOperatorBridge(thread_ids=["901"])
    timer = FakeTimer()
    handler = EscalationHandler(
        repository=repository,
        bridge=bridge,
        timer=timer,
        timeout_minutes=lambda: 30,
        service_code=SERVICE_CODE,
    )

    await handler.on_escalation(make_event(7))

    assert timer.scheduled == [(SESSION_ID, 7, NOW + timedelta(minutes=30))]


async def test_escalation_without_timeout_does_not_schedule() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    bridge = FakeOperatorBridge(thread_ids=["901"])
    timer = FakeTimer()
    handler = EscalationHandler(
        repository=repository,
        bridge=bridge,
        timer=timer,
        timeout_minutes=lambda: None,
        service_code=SERVICE_CODE,
    )

    await handler.on_escalation(make_event(7))

    assert timer.scheduled == []
    assert repository.sessions[SESSION_ID].escalation_expires_at is None


async def test_operator_reply_extends_escalation_deadline() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="901",
        last_escalation_id=7,
        escalation_activity_at=NOW - timedelta(minutes=10),
        escalation_expires_at=NOW + timedelta(minutes=20),
    )
    timer = FakeTimer()
    callbacks, repository, _, _ = make_callbacks(
        repository=repository,
        timer=timer,
        timeout_minutes=lambda: 30,
    )

    await callbacks.on_operator_reply(SESSION_ID, "Я на связи")

    assert repository.touch_calls == [(SESSION_ID, 30)]
    assert repository.sessions[SESSION_ID].escalation_expires_at == NOW + timedelta(minutes=30)
    assert timer.scheduled == [(SESSION_ID, 7, NOW + timedelta(minutes=30))]


async def test_bridge_close_ticket_by_system_edits_single_chat_card() -> None:
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:1001",
        last_escalation_id=7,
    )
    bridge, bot, _, _ = make_bridge(config=make_single_chat_config(), repository=repository)
    await bridge.open_ticket(make_event(7))

    await bridge.close_ticket_by_system("msg:1001", "timeout")

    assert bot.closed_topics == []
    assert len(bot.edited) == 1
    _, message_id, text = bot.edited[0]
    assert message_id == 1001
    assert "закрыт по таймауту" in text
    assert "msg:1001" not in bridge._active_single_chat_tickets


async def test_bridge_close_ticket_by_system_posts_notice_and_closes_topic() -> None:
    repository = FakeChatRepository()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    bridge, bot, _, _ = make_bridge(repository=repository)

    await bridge.close_ticket_by_system("901", "user_cancel")

    assert bot.closed_topics == [(OPERATOR_CHAT_ID, 901)]
    assert bot.messages[-1]["message_thread_id"] == 901
    assert "отменил вызов оператора" in bot.messages[-1]["text"]


async def test_use_case_release_user_cancel_edits_card_and_removes_release_button() -> None:
    """Регрессия: ``user_cancel`` через реальный юзкейс снимает кнопку с карточки ``msg:<id>``."""
    repository = FakeChatRepository()
    repository.add_session(
        is_escalated=True,
        bridge_type="telegram",
        external_thread_id="msg:28",
        last_escalation_id=8,
    )
    bridge, bot, _, _ = make_bridge(config=make_single_chat_config(), repository=repository)
    releaser = make_releaser(config=make_single_chat_config(), repository=repository, bridge=bridge)

    outcome = await releaser.release(SESSION_ID, "user_cancel")

    assert outcome.status == "released"
    # Тред из БД обязан дойти до моста до обнуления колонки.
    assert outcome.external_thread_id == "msg:28"
    assert repository.sessions[SESSION_ID].external_thread_id is None
    assert len(bot.edits) == 1
    edit = bot.edits[0]
    assert (edit["chat_id"], edit["message_id"]) == (OPERATOR_CHAT_ID, 28)
    assert edit["reply_markup"].inline_keyboard == []
    assert "Клиент отменил вызов оператора" in edit["text"]
    assert "msg:28" not in bridge._active_single_chat_tickets


# --- Привязка к agent_id (Contract-фаза) ----------------------------------


def test_widget_config_agent_id_is_optional() -> None:
    """Старый конфиг (без ``agent_id``) и новый валидируются одинаково успешно."""
    legacy = WebWidgetConfig.model_validate({"default_agent": "Dental Support"})
    current = WebWidgetConfig.model_validate({"default_agent": "Dental Support", "default_agent_id": AGENT_ID})

    assert legacy.default_agent_id is None
    assert current.default_agent_id == AGENT_ID


async def test_agent_id_is_passed_to_run_agent_and_saved_in_session() -> None:
    repository = FakeChatRepository()
    ai_runner = FakeAgentRunner()
    services = make_services(
        config=make_config(default_agent_id=AGENT_ID),
        repository=repository,
        ai_runner=ai_runner,
    )
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID, "visitor_name": "Иван Петров"},
        incoming=[{"type": "message", "text": "Здравствуйте"}],
    )

    await chat(socket, session_id=SESSION_ID)

    # Привязка строго по agent_id: имя агента не передаётся, agent_id не в client_context.
    assert ai_runner.run_calls[0]["agent_id"] == AGENT_ID
    assert "agent_id" not in (ai_runner.run_calls[0]["client_context"] or {})
    session = await repository.get_session(SESSION_ID)
    assert session is not None
    assert session.agent_id == AGENT_ID


async def test_agent_id_is_backfilled_for_session_created_before_expand_phase() -> None:
    """Ленивое заполнение: сессия без ``agent_id`` получает его при обработке сообщения."""
    repository = FakeChatRepository()
    repository.add_session(agent_id=None)
    ai_runner = FakeAgentRunner()
    services = make_services(
        config=make_config(default_agent_id=AGENT_ID),
        repository=repository,
        ai_runner=ai_runner,
    )

    await _handle_user_message(services, SESSION_ID, "Здравствуйте ещё раз")

    session = await repository.get_session(SESSION_ID)
    assert session is not None
    assert session.agent_id == AGENT_ID
    assert ai_runner.run_calls[0]["agent_id"] == AGENT_ID


async def test_missing_agent_id_does_not_call_ai_runner_and_notifies_user() -> None:
    """Fallback по имени убран: без ``agent_id`` вызова нет, пользователь получает notice."""
    repository = FakeChatRepository()
    repository.add_session(agent_id=None)
    ai_runner = FakeAgentRunner()
    services = make_services(
        config=make_config(default_agent_id=None, error_fallback_message="Агент не настроен"),
        repository=repository,
        ai_runner=ai_runner,
    )
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Здравствуйте"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert ai_runner.run_calls == []
    notices = socket.payloads("notice")
    assert [(notice["content"], notice["level"]) for notice in notices] == [("Агент не настроен", "error")]
    assert "Ответ ассистента" not in repository.contents()


async def test_reconnect_with_same_session_id_reuses_existing_session() -> None:
    """Повторное открытие виджета: ``session_id`` из браузера переиспользуется, история сохраняется."""
    repository = FakeChatRepository()
    ai_runner = FakeAgentRunner()
    services = make_services(repository=repository, ai_runner=ai_runner)
    first = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Первое сообщение"}],
    )
    second = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "message", "text": "Второе сообщение"}],
    )

    await chat(first, session_id=SESSION_ID)
    await chat(second, session_id=SESSION_ID)

    # Новый session_id не создавался: сессия одна, история общая для обоих подключений.
    assert list(repository.sessions) == [SESSION_ID]
    assert repository.roles() == ["user", "assistant", "user", "assistant"]
    assert [call["session_id"] for call in ai_runner.run_calls] == [SESSION_ID, SESSION_ID]
    # Сессия подхвачена из query-параметра клиента, а не сгенерирована сервером.
    assert second.payloads("history")[0]["session_id"] == SESSION_ID


# --- YAML-сценарии: жизненный цикл в WebSocket ------------------------------


class FakeScenarioProvider:
    """In-memory провайдер сценариев: ``get(agent_id)`` без сетевых запросов."""

    def __init__(self, mapping: dict[int, CachedAgentScenario]) -> None:
        self.mapping = mapping
        self.calls: list[int] = []

    def get(self, agent_id: int) -> CachedAgentScenario | None:
        self.calls.append(agent_id)
        return self.mapping.get(agent_id)


def make_cached_scenario(definition: dict[str, Any], *, agent_id: int = AGENT_ID) -> CachedAgentScenario:
    return CachedAgentScenario(
        agent_id=agent_id,
        schema_version=1,
        content_hash="hash-web",
        updated_at=NOW,
        scenario=AgentScenarioDefinition.model_validate(definition),
    )


def web_menu_scenario() -> dict[str, Any]:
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
            },
            "confirm": {
                "type": "message",
                "text": "Спасибо, {client_phone}!",
                "action": "start_ai_chat",
            },
        },
    }


def make_scenario_services(
    scenario: dict[str, Any] | None = None,
    *,
    repository: FakeChatRepository | None = None,
    ai_runner: FakeAgentRunner | None = None,
    messages: SessionMessageRecorder | None = None,
) -> tuple[WidgetServices, FakeChatRepository, FakeAgentRunner]:
    repository = repository or FakeChatRepository()
    ai_runner = ai_runner or FakeAgentRunner()
    provider = FakeScenarioProvider(
        {AGENT_ID: make_cached_scenario(scenario if scenario is not None else web_menu_scenario())}
    )
    services = make_services(
        repository=repository,
        ai_runner=ai_runner,
        scenarios=provider,
        messages=messages,
    )
    return services, repository, ai_runner


async def test_websocket_starts_scenario_on_connect() -> None:
    services, repository, ai_runner = make_scenario_services()
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
    )

    await chat(socket, session_id=SESSION_ID)

    frames = socket.payloads("scenario")
    assert len(frames) == 1
    frame = frames[0]
    assert frame["mode"] == "scenario"
    assert frame["has_scenario"] is True
    assert frame["messages"] == [{"role": "assistant", "text": "Главное меню"}]
    assert frame["menu"]["step_seq"] == 1
    assert frame["menu"]["layout"] == "chips"
    assert [button["id"] for button in frame["menu"]["buttons"]] == ["book", "ask", "site"]
    assert frame["menu"]["buttons"][2]["url"] == "https://example.com/"
    assert frame["input"] is None
    assert ai_runner.run_calls == []
    state = repository.sessions[SESSION_ID].scenario_state
    assert state is not None
    assert state.current_node_id == "root"


async def test_websocket_without_scenario_sends_no_scenario_frame() -> None:
    repository = FakeChatRepository()
    repository.add_session()
    services = make_services(repository=repository)
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "scenario_menu"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert socket.payloads("scenario") == []
    notices = socket.payloads("notice")
    assert [notice["content"] for notice in notices] == ["У ассистента нет меню. Задайте вопрос в чате."]


async def test_scenario_button_input_error_and_success() -> None:
    services, repository, ai_runner = make_scenario_services()
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[
            {"type": "scenario_button", "step_seq": 1, "button_id": "book"},
            {"type": "scenario_input", "text": "123"},
            {"type": "scenario_input", "text": "+79991234567"},
        ],
    )

    await chat(socket, session_id=SESSION_ID)

    frames = socket.payloads("scenario")
    # start -> input -> input error -> success
    assert len(frames) == 4
    input_frame = frames[1]
    assert input_frame["mode"] == "scenario"
    assert input_frame["input"]["input_type"] == "phone"
    assert input_frame["input"]["can_cancel"] is True
    assert input_frame["menu"] is None

    error_frame = frames[2]
    assert error_frame["mode"] == "scenario"
    assert error_frame["input"]["step_seq"] == input_frame["input"]["step_seq"]
    assert error_frame["messages"][-1]["text"] == "Введите корректный номер телефона."

    success_frame = frames[3]
    assert success_frame["mode"] == "ai_chat"
    assert success_frame["menu"] is None
    assert success_frame["input"] is None
    assert success_frame["messages"] == [{"role": "assistant", "text": "Спасибо, +79991234567!"}]
    assert repository.sessions[SESSION_ID].scenario_state is None
    assert ai_runner.run_calls == []


async def test_scenario_cancel_returns_to_menu() -> None:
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
    services, repository, _ = make_scenario_services(definition)
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "scenario_cancel"}],
    )

    await chat(socket, session_id=SESSION_ID)

    frames = socket.payloads("scenario")
    assert len(frames) == 2
    assert frames[1]["menu"]["buttons"][0]["id"] == "a"
    state = repository.sessions[SESSION_ID].scenario_state
    assert state is not None
    assert state.current_node_id == "root"


async def test_scenario_start_ai_chat_clears_state_and_next_message_calls_agent() -> None:
    services, repository, ai_runner = make_scenario_services()
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[
            {"type": "scenario_button", "step_seq": 1, "button_id": "ask"},
            {"type": "message", "text": "Вопрос ассистенту"},
        ],
    )

    await chat(socket, session_id=SESSION_ID)

    frames = socket.payloads("scenario")
    assert len(frames) == 2
    assert frames[1]["mode"] == "ai_chat"
    assert frames[1]["messages"] == [{"role": "assistant", "text": "Задайте ваш вопрос, я постараюсь помочь."}]
    assert repository.sessions[SESSION_ID].scenario_state is None
    assert [call["prompt"] for call in ai_runner.run_calls] == ["Вопрос ассистенту"]


async def test_scenario_menu_frame_restarts_menu() -> None:
    services, repository, _ = make_scenario_services()
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[
            {"type": "scenario_button", "step_seq": 1, "button_id": "book"},
            {"type": "scenario_menu"},
        ],
    )

    await chat(socket, session_id=SESSION_ID)

    frames = socket.payloads("scenario")
    assert len(frames) == 3
    assert frames[2]["menu"]["step_seq"] == 1
    assert [button["id"] for button in frames[2]["menu"]["buttons"]] == ["book", "ask", "site"]
    state = repository.sessions[SESSION_ID].scenario_state
    assert state is not None
    assert state.current_node_id == "root"


async def test_scenario_stale_step_seq_and_unknown_button_send_notice() -> None:
    services, repository, _ = make_scenario_services()
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[
            {"type": "scenario_button", "step_seq": 99, "button_id": "book"},
            {"type": "scenario_button", "step_seq": 1, "button_id": "unknown"},
        ],
    )

    await chat(socket, session_id=SESSION_ID)

    notices = socket.payloads("notice")
    assert [notice["content"] for notice in notices] == [
        "Меню обновилось, выберите актуальный вариант.",
        "Меню обновилось, выберите актуальный вариант.",
    ]
    state = repository.sessions[SESSION_ID].scenario_state
    assert state is not None
    assert state.current_node_id == "root"
    assert state.step_seq == 1


async def test_scenario_ignored_when_escalated() -> None:
    services, repository, ai_runner = make_scenario_services()
    repository.add_session(is_escalated=True, bridge_type="telegram", external_thread_id="901", last_escalation_id=7)
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[
            {"type": "scenario_button", "step_seq": 1, "button_id": "book"},
            {"type": "scenario_menu"},
        ],
    )

    await chat(socket, session_id=SESSION_ID)

    assert socket.payloads("scenario") == []
    notices = socket.payloads("notice")
    assert [notice["content"] for notice in notices] == ["Диалог ведёт оператор.", "Диалог ведёт оператор."]
    assert ai_runner.run_calls == []


async def test_scenario_plain_message_routed_to_active_input() -> None:
    services, repository, ai_runner = make_scenario_services()
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[
            {"type": "scenario_button", "step_seq": 1, "button_id": "book"},
            {"type": "message", "text": "+79991234567"},
        ],
    )

    await chat(socket, session_id=SESSION_ID)

    frames = socket.payloads("scenario")
    assert frames[-1]["mode"] == "ai_chat"
    assert frames[-1]["messages"] == [{"role": "assistant", "text": "Спасибо, +79991234567!"}]
    assert ai_runner.run_calls == []
    # Сообщение пользователя сохранено в истории и отражено кадром message.
    assert repository.contents() == ["+79991234567"]


async def test_scenario_escalate_action_calls_escalate_session_and_escalates() -> None:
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
    messages, core = make_messages()
    services, repository, ai_runner = make_scenario_services(definition, messages=messages)
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "scenario_button", "step_seq": 1, "button_id": "op"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert ai_runner.run_calls == []
    assert ai_runner.escalate_calls == [
        {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "reason": "Нужна помощь",
            "urgency": "high",
            "summary": "",
        }
    ]
    # Системное сообщение об эскалации пишет ai-runner, виджет его не дублирует.
    assert core.calls == []
    session = repository.sessions[SESSION_ID]
    assert session.scenario_state is None
    assert session.is_escalated is True
    assert session.last_escalation_id == 88
    assert len(services.bridge.opened) == 1  # type: ignore[attr-defined]
    escalation_states = socket.payloads("escalation_state")
    assert escalation_states[-1]["is_escalated"] is True
    notices = socket.payloads("notice")
    assert notices[-1]["content"] == make_config().escalation_user_notice


async def test_scenario_escalate_action_passes_summary() -> None:
    definition = {
        "version": 1,
        "entry": "ask_phone",
        "nodes": {
            "ask_phone": {
                "type": "input",
                "text": "Введите телефон",
                "input_type": "phone",
                "save_as": "client_phone",
                "next": "confirm",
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
    services, repository, ai_runner = make_scenario_services(definition)
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "scenario_input", "text": "+79991234567"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert ai_runner.run_calls == []
    assert ai_runner.escalate_calls == [
        {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "reason": "Клиент +79991234567 просит оператора",
            "urgency": "critical",
            "summary": "client_phone: +79991234567",
        }
    ]
    assert repository.sessions[SESSION_ID].is_escalated is True


async def test_scenario_escalate_action_error_is_safe() -> None:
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
    ai_runner = FakeAgentRunner()
    ai_runner.raise_on_escalate = httpx.ConnectError("ai-runner is down")
    services, repository, ai_runner = make_scenario_services(definition, ai_runner=ai_runner)
    repository.add_session()
    socket = FakeWebSocket(
        services=services,
        headers={"origin": ALLOWED_ORIGIN},
        query_params={"session_id": SESSION_ID},
        incoming=[{"type": "scenario_button", "step_seq": 1, "button_id": "op"}],
    )

    await chat(socket, session_id=SESSION_ID)

    assert ai_runner.run_calls == []
    assert ai_runner.escalate_calls == []
    session = repository.sessions[SESSION_ID]
    assert session.is_escalated is False
    assert session.scenario_state is None
    notices = socket.payloads("notice")
    assert [(notice["content"], notice["level"]) for notice in notices] == [
        (make_config().error_fallback_message, "error")
    ]
    assert socket.payloads("escalation_state") == []
