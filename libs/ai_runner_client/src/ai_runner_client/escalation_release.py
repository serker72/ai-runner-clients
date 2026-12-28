"""Единый идемпотентный сценарий освобождения эскалированной сессии.

Один и тот же юзкейс используется обоими клиентскими сервисами для трёх причин
завершения ожидания оператора:

* ``operator`` — диалог вернул оператор;
* ``user_cancel`` — пользователь сам отменил вызов оператора;
* ``timeout`` — автовозврат по таймауту неактивности.

Идемпотентность обеспечивается атомарным ``UPDATE ... WHERE is_escalated``
в репозитории сервиса: если сессию уже освободил параллельный вызов, второй
получает ``None`` и не дублирует уведомления и закрытие тикета.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx

from ai_runner_client.session_messages import escalation_correlation_id, release_event_text

logger = logging.getLogger(__name__)

#: Причина завершения ожидания оператора.
ReleaseReason = Literal["operator", "user_cancel", "timeout"]

#: Статус попытки освобождения сессии.
ReleaseStatus = Literal["released", "already_released", "core_failed"]


@dataclass(frozen=True, slots=True)
class EscalationReleaseOutcome:
    """Результат освобождения сессии (не зависит от ORM-модели сервиса)."""

    status: ReleaseStatus
    session_id: str
    #: Идентификатор треда операторского моста (``None`` — доставки не было).
    external_thread_id: str | None = None
    #: Сохранённый ``last_escalation_id`` — нужен для текста карточки закрытия.
    escalation_id: int | None = None

    @property
    def released(self) -> bool:
        """``True``, если именно этот вызов перевёл сессию в AI-режим."""
        return self.status == "released"


class EscalatedSessionStore(Protocol):
    """Атомарный перевод сессии из эскалации в AI-режим."""

    async def release_if_escalated(self, session_id: str) -> EscalationReleaseOutcome | None:
        """Освобождает сессию, только если она всё ещё эскалирована.

        Возвращает снимок с ``external_thread_id``/``escalation_id`` либо ``None``,
        если сессию уже освободил параллельный вызов (или её нет).
        """
        ...


class CoreSessionReleaser(Protocol):
    """Синхронизация статуса с ядром ``ai-runner``."""

    async def release_session(self, session_id: str) -> object: ...


class TicketCloser(Protocol):
    """Закрытие тикета в операторском мосте по инициативе системы."""

    async def close_ticket_by_system(self, thread_id: str, reason: ReleaseReason) -> None: ...


class UserNotifier(Protocol):
    """Доставка уведомления пользователю (WebSocket виджета или сообщение бота)."""

    async def notify(self, session_id: str, notice: str) -> None: ...


class SystemEventWriter(Protocol):
    """Запись служебных событий в историю сессии (реализация — ``SessionMessageRecorder``)."""

    async def save_system(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool: ...


#: Резолвер текста уведомления по причине завершения (читает актуальный конфиг).
NoticeResolver = Callable[[ReleaseReason], str]


class EscalationReleaseUseCase:
    """Идемпотентно возвращает диалог ассистенту и синхронизирует все стороны.

    Порядок шагов:

    1. ``release_session`` в ядре — ошибка HTTP прерывает сценарий, эскалация
       в БД сохраняется (оператор/таймер смогут повторить попытку);
    2. атомарное освобождение в БД — проигравший гонку вызов выходит без побочных
       эффектов;
    3. запись system-события в историю сессии ``ai-runner`` (best-effort);
    4. закрытие тикета в мосте и уведомление пользователя.
    """

    def __init__(
        self,
        *,
        store: EscalatedSessionStore,
        core: CoreSessionReleaser,
        closer: TicketCloser,
        notifier: UserNotifier,
        notice_resolver: NoticeResolver,
        service_code: str | None = None,
        messages: SystemEventWriter | None = None,
    ) -> None:
        self._store = store
        self._core = core
        self._closer = closer
        self._notifier = notifier
        self._notice_resolver = notice_resolver
        self._service_code = service_code
        self._messages = messages

    async def release(self, session_id: str, reason: ReleaseReason) -> EscalationReleaseOutcome:
        """Освобождает сессию по указанной причине (идемпотентно)."""
        try:
            await self._core.release_session(session_id)
        except httpx.HTTPError:
            logger.exception(
                "ai-runner session release failed",
                extra={"service_code": self._service_code, "session_id": session_id, "reason": reason},
            )
            return EscalationReleaseOutcome(status="core_failed", session_id=session_id)

        released = await self._store.release_if_escalated(session_id)
        if released is None:
            logger.info(
                "escalation already released, duplicate release ignored",
                extra={"service_code": self._service_code, "session_id": session_id, "reason": reason},
            )
            return EscalationReleaseOutcome(status="already_released", session_id=session_id)

        # Служебное событие в истории ядра: best-effort, ошибки уже поглощены рекордером.
        if self._messages is not None:
            await self._messages.save_system(
                session_id,
                release_event_text(reason),
                correlation_id=escalation_correlation_id(released.escalation_id),
            )

        if released.external_thread_id is not None:
            try:
                await self._closer.close_ticket_by_system(released.external_thread_id, reason)
            except Exception:
                # Тикет уже неактуален для оператора: ошибка Telegram не должна
                # откатывать возврат диалога ассистенту.
                logger.exception(
                    "operator ticket close failed",
                    extra={
                        "service_code": self._service_code,
                        "session_id": session_id,
                        "reason": reason,
                        "external_thread_id": released.external_thread_id,
                    },
                )
        else:
            logger.debug(
                "no operator thread to close, ticket close skipped",
                extra={
                    "service_code": self._service_code,
                    "session_id": session_id,
                    "reason": reason,
                    "escalation_id": released.escalation_id,
                },
            )

        await self._notifier.notify(session_id, self._notice_resolver(reason))
        logger.info(
            "session released back to ai",
            extra={
                "service_code": self._service_code,
                "session_id": session_id,
                "reason": reason,
                "escalation_id": released.escalation_id,
            },
        )
        return released


__all__ = [
    "CoreSessionReleaser",
    "EscalatedSessionStore",
    "EscalationReleaseOutcome",
    "EscalationReleaseUseCase",
    "NoticeResolver",
    "ReleaseReason",
    "ReleaseStatus",
    "SystemEventWriter",
    "TicketCloser",
    "UserNotifier",
]
