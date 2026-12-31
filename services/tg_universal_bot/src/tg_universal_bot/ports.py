"""Порты (Protocol) сервиса: транспорт в Telegram и клиент агентов ``ai-runner``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from ai_runner_client.scenarios import CachedAgentScenario
from ai_runner_client.schemas import EscalateSessionResponse, RunResponse, SessionStatusResponse
from tg_universal_bot.bot_config import AgentOption

T_co = TypeVar("T_co", covariant=True)


@dataclass(frozen=True, slots=True)
class InlineButtonSpec:
    """Транспортно-нейтральная inline-кнопка (без aiogram в портах)."""

    text: str
    callback_data: str | None = None
    url: str | None = None
    web_app_url: str | None = None


@dataclass(frozen=True, slots=True)
class ReplyButtonSpec:
    """Транспортно-нейтральная кнопка reply-клавиатуры."""

    text: str
    request_contact: bool = False


class ScenarioProvider(Protocol):
    """Синхронный доступ к закэшированному сценарию агента (без сетевых запросов)."""

    def get(self, agent_id: int) -> CachedAgentScenario | None: ...


class ConfigProvider(Protocol[T_co]):
    """Актуальный конфиг + признак ``is_active`` (реализация — ``DynamicConfigManager``)."""

    @property
    def current_config(self) -> T_co | None: ...

    @property
    def is_active(self) -> bool: ...


class AgentRunner(Protocol):
    """Подмножество публичного API ``ai-runner``, используемое ботом."""

    async def run_agent(
        self,
        agent_id: int,
        prompt: str,
        session_id: str,
        client_context: dict[str, Any] | None = None,
    ) -> RunResponse: ...

    async def release_session(self, session_id: str) -> SessionStatusResponse: ...

    async def escalate_session(
        self,
        session_id: str,
        *,
        agent_id: int,
        reason: str,
        urgency: str = "normal",
        summary: str = "",
    ) -> EscalateSessionResponse: ...


class SessionMessages(Protocol):
    """Best-effort запись ``user``/``operator``/``system`` сообщений в историю ``ai-runner``."""

    async def save_user(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool: ...

    async def save_operator(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool: ...

    async def save_system(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool: ...


class TelegramGateway(Protocol):
    """Транспорт в Telegram, отвязанный от aiogram для unit-тестов."""

    async def send_text(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        """Отправляет текст (с разбивкой > 4096 символов) и возвращает ``message_id``."""
        ...

    async def send_html(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        """Отправляет уже отформатированный HTML (без повторного экранирования)."""
        ...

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
        """Отправляет HTML с inline/reply-клавиатурой либо снимает reply-клавиатуру."""
        ...

    async def send_typing(self, chat_id: int) -> None:
        """Показывает пользователю статус «печатает…»."""
        ...

    async def send_agent_choice(
        self,
        chat_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        thread_id: int | None = None,
        active_agent: str | None = None,
    ) -> int:
        """Отправляет inline-клавиатуру выбора агента (``text`` — готовый HTML)."""
        ...

    async def edit_agent_choice(
        self,
        chat_id: int,
        message_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        active_agent: str | None = None,
    ) -> None:
        """Обновляет текст и inline-клавиатуру ранее отправленного меню выбора агента."""
        ...

    async def send_cancel_choice(self, chat_id: int, text: str, *, callback_data: str) -> int:
        """Отправляет сообщение с inline-кнопкой «Вернуться к ассистенту»."""
        ...

    async def clear_keyboard(self, chat_id: int, message_id: int) -> None:
        """Убирает inline-клавиатуру у ранее отправленного сообщения."""
        ...

    async def create_topic(self, chat_id: int, name: str) -> int | None:
        """Создаёт Forum Topic и возвращает его ``message_thread_id``."""
        ...

    async def send_card(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None,
        callback_text: str,
        callback_data: str,
    ) -> int:
        """Отправляет HTML-карточку с inline-кнопкой и возвращает ``message_id``."""
        ...

    async def edit_card(self, chat_id: int, message_id: int, text: str) -> None:
        """Редактирует ранее отправленную карточку."""
        ...

    async def close_card(self, chat_id: int, message_id: int, text: str) -> None:
        """Редактирует карточку и снимает с неё inline-клавиатуру."""
        ...

    async def close_topic(self, chat_id: int, thread_id: int) -> None:
        """Закрывает Forum Topic."""
        ...

    async def answer_callback(self, callback_query_id: str, text: str | None = None) -> None:
        """Отвечает на нажатие inline-кнопки (``None`` — без всплывающего текста)."""
        ...
