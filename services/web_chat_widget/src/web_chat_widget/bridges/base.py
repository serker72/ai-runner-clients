"""Контракт моста к операторам (паттерн Strategy)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from ai_runner_client.escalation_release import ReleaseReason
from ai_runner_client.schemas import EscalationEvent
from web_chat_widget.repository import SessionSnapshot

#: Колбэк ответа оператора: ``on_operator_reply(session_id, text)``.
OperatorReplyCallback = Callable[[str, str], Awaitable[None]]
#: Колбэк возврата диалога ассистенту: ``on_operator_release(session_id) -> bool``.
#: ``True`` — диалог вернул именно этот вызов (``False`` — сессия уже освобождена).
OperatorReleaseCallback = Callable[[str], Awaitable[bool]]


class SessionLookup(Protocol):
    """Поиск сессии по идентификатору треда конкретного моста."""

    async def get_session_by_external_thread_id(
        self,
        thread_id: str,
        *,
        bridge_type: str = "telegram",
    ) -> SessionSnapshot | None: ...


class OperatorBridge(Protocol):
    """Транспорт доставки тикетов операторам, отвязанный от конкретной CRM/мессенджера."""

    #: Значение, сохраняемое в ``web_widget.chat_sessions.bridge_type``.
    bridge_type: str

    async def start(self) -> None:
        """Запускает фоновые задачи моста (long-polling, подписки и т.п.)."""
        ...

    async def stop(self) -> None:
        """Останавливает фоновые задачи и освобождает ресурсы."""
        ...

    async def open_ticket(self, event: EscalationEvent) -> str | None:
        """Создаёт тикет/тред и возвращает ``external_thread_id`` (``None`` — доставки нет)."""
        ...

    async def forward_user_message(self, thread_id: str, text: str, sender_name: str) -> None:
        """Пересылает сообщение посетителя сайта в открытый тред."""
        ...

    async def close_ticket(self, thread_id: str) -> None:
        """Закрывает тред/тикет после возврата диалога ассистенту."""
        ...

    async def close_ticket_by_system(
        self,
        thread_id: str,
        reason: ReleaseReason,
        *,
        escalation_id: int | None = None,
    ) -> None:
        """Закрывает тикет по инициативе системы (отмена клиентом или таймаут).

        Оператор не должен начать обрабатывать уже неактуальное обращение,
        поэтому карточка помечается как закрытая, а inline-кнопка снимается.
        """
        ...
