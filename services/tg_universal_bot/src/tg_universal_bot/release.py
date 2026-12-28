"""Сборка идемпотентного сценария освобождения сессии для Telegram-бота."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ai_runner_client.escalation_release import (
    EscalationReleaseOutcome,
    EscalationReleaseUseCase,
    NoticeResolver,
    ReleaseReason,
    TimeoutNoticeResolver,
)
from ai_runner_client.escalation_timeout import (
    EscalationTimeoutMessage,
    EscalationTimer,
    TimeoutSessionState,
    decide_timeout_action,
)
from tg_universal_bot.bot_config import TelegramBotConfig, effective_timeout_minutes
from tg_universal_bot.formatting import format_system_close_notice, format_system_closed_card
from tg_universal_bot.ports import AgentRunner, ConfigProvider, SessionMessages, TelegramGateway
from tg_universal_bot.repository import SessionRepository, TgSessionRepository

logger = logging.getLogger(__name__)


class SessionReleaser(Protocol):
    """Порт юзкейса освобождения сессии (реализация — ``EscalationReleaseUseCase``)."""

    async def release(self, session_id: str, reason: ReleaseReason) -> EscalationReleaseOutcome: ...


class TelegramTicketCloser:
    """Закрывает тикет в супергруппе операторов.

    * ``use_forum_topics=True`` — сервисное сообщение в ветку + ``close_forum_topic``
      (``thread_id`` — ``message_thread_id``);
    * ``use_forum_topics=False`` — редактирование исходной карточки тикета
      (``thread_id`` — ``message_id`` карточки) с пустой inline-клавиатурой, чтобы
      снять кнопку «✅ Вернуть диалог боту».
    """

    def __init__(
        self,
        *,
        config: ConfigProvider[TelegramBotConfig],
        gateway: TelegramGateway,
        service_code: str | None = None,
    ) -> None:
        self._config = config
        self._gateway = gateway
        self._service_code = service_code

    async def close_ticket_by_system(
        self,
        thread_id: str,
        reason: ReleaseReason,
        *,
        escalation_id: int | None = None,
    ) -> None:
        """Закрывает тикет по инициативе системы (отмена пользователем или таймаут)."""
        config = self._config.current_config or TelegramBotConfig()
        chat_id = config.operator_chat_id
        if chat_id is None:
            logger.warning(
                "cannot close operator ticket: operator_chat_id is not configured",
                extra={
                    "service_code": self._service_code,
                    "external_thread_id": thread_id,
                    "reason": reason,
                },
            )
            return
        try:
            numeric_id = int(thread_id)
        except ValueError:
            logger.warning(
                "cannot close operator ticket: invalid thread id",
                extra={
                    "service_code": self._service_code,
                    "external_thread_id": thread_id,
                    "reason": reason,
                },
            )
            return

        if not config.use_forum_topics:
            if reason == "operator":
                # Карточку при возврате оператором редактирует обработчик кнопки.
                logger.debug(
                    "closed ticket card is edited by operator handler, system edit skipped",
                    extra={"service_code": self._service_code, "message_id": numeric_id, "reason": reason},
                )
                return
            await self._gateway.close_card(
                chat_id,
                numeric_id,
                format_system_closed_card(reason, escalation_id),
            )
            logger.info(
                "closed ticket card by system, release button removed",
                extra={"service_code": self._service_code, "message_id": numeric_id, "reason": reason},
            )
            return

        await self._gateway.send_html(
            chat_id,
            format_system_close_notice(reason, escalation_id),
            thread_id=numeric_id,
        )
        await self._gateway.close_topic(chat_id, numeric_id)
        logger.info(
            "closed operator topic by system",
            extra={
                "service_code": self._service_code,
                "topic_id": numeric_id,
                "reason": reason,
            },
        )


class BotUserNotifier:
    """Уведомляет пользователя и снимает кнопку отмены ожидания оператора."""

    def __init__(self, *, repository: SessionRepository, gateway: TelegramGateway) -> None:
        self._repository = repository
        self._gateway = gateway

    async def notify(self, session_id: str, notice: str) -> None:
        session = await self._repository.get_session_by_session_id(session_id)
        if session is None:
            logger.warning("release notice for unknown session dropped", extra={"session_id": session_id})
            return
        if session.cancel_message_id is not None:
            await self._clear_cancel_keyboard(session.chat_id, session.cancel_message_id)
            await self._repository.set_cancel_message_id(session_id, None)
        await self._gateway.send_text(session.chat_id, notice)

    async def _clear_cancel_keyboard(self, chat_id: int, message_id: int) -> None:
        try:
            await self._gateway.clear_keyboard(chat_id, message_id)
        except Exception:
            # Кнопка могла быть уже удалена или сообщение устарело — не блокируем release.
            logger.warning("failed to clear escalation keyboard", extra={"chat_id": chat_id})


def make_notice_resolver(config: ConfigProvider[TelegramBotConfig]) -> NoticeResolver:
    """Резолвер текста уведомления по причине завершения ожидания оператора."""

    def resolve(reason: ReleaseReason) -> str:
        current = config.current_config or TelegramBotConfig()
        return {
            "operator": current.release_user_notice,
            "user_cancel": current.user_cancel_notice,
            "timeout": current.timeout_release_notice,
        }[reason]

    return resolve


def make_timeout_notice_resolver(config: ConfigProvider[TelegramBotConfig]) -> TimeoutNoticeResolver:
    """Резолвер уведомления при автозакрытии по таймауту (с учётом ответа оператора)."""

    def resolve(operator_replied: bool) -> str:
        current = config.current_config or TelegramBotConfig()
        if operator_replied:
            return current.timeout_release_notice_after_reply
        return current.timeout_release_notice

    return resolve


def create_release_use_case(
    *,
    config: ConfigProvider[TelegramBotConfig],
    repository: TgSessionRepository,
    ai_runner: AgentRunner,
    gateway: TelegramGateway,
    service_code: str,
    messages: SessionMessages | None = None,
) -> EscalationReleaseUseCase:
    """Собирает юзкейс освобождения сессии для бота."""
    return EscalationReleaseUseCase(
        store=repository,
        core=ai_runner,
        closer=TelegramTicketCloser(config=config, gateway=gateway, service_code=service_code),
        notifier=BotUserNotifier(repository=repository, gateway=gateway),
        notice_resolver=make_notice_resolver(config),
        timeout_notice_resolver=make_timeout_notice_resolver(config),
        service_code=service_code,
        messages=messages,
    )


class EscalationTimeoutHandler:
    """Реакция на таймеры RabbitMQ и на изменение таймаута в SQLAdmin."""

    def __init__(
        self,
        *,
        repository: TgSessionRepository,
        timer: EscalationTimer,
        releaser: SessionReleaser,
        clock: Callable[[], datetime] | None = None,
        service_code: str | None = None,
    ) -> None:
        self._repository = repository
        self._timer = timer
        self._releaser = releaser
        self._clock = clock or (lambda: datetime.now(UTC))
        self._service_code = service_code

    async def on_timeout(self, message: EscalationTimeoutMessage) -> None:
        """Обрабатывает «созревший» таймер: освобождает, переставляет или игнорирует."""
        session: TimeoutSessionState | None = await self._repository.get_timeout_state(message.session_id)
        action = decide_timeout_action(session=session, message=message, now=self._clock())
        if action.kind == "ignore":
            logger.info(
                "stale escalation timeout ignored",
                extra={
                    "service_code": self._service_code,
                    "session_id": message.session_id,
                    "escalation_id": message.escalation_id,
                },
            )
            return
        if action.kind == "reschedule" and action.expires_at is not None:
            await self._timer.schedule(
                session_id=message.session_id,
                escalation_id=message.escalation_id,
                expected_expires_at=action.expires_at,
            )
            return
        await self._releaser.release(message.session_id, "timeout")

    async def apply_timeout_config(self, timeout_minutes: int | None) -> None:
        """Пересчитывает сроки открытых тикетов после hot-reload конфига."""
        effective = effective_timeout_minutes(timeout_minutes)
        now = datetime.now(UTC)
        sessions = await self._repository.get_escalated_sessions(service_code=self._service_code)
        for session in sessions:
            last_activity = session.last_activity_at or session.escalation_activity_at
            new_expires = (
                None if effective is None or last_activity is None else last_activity + timedelta(minutes=effective)
            )
            if new_expires is None:
                await self._repository.set_escalation_expires_at(session.session_id, None)
                continue
            await self._repository.set_escalation_expires_at(session.session_id, new_expires)
            if new_expires <= now:
                logger.info(
                    "escalation timeout reduced below activity, releasing immediately",
                    extra={
                        "service_code": self._service_code,
                        "session_id": session.session_id,
                        "escalation_id": session.last_escalation_id,
                    },
                )
                await self._releaser.release(session.session_id, "timeout")
                continue
            await self._timer.schedule(
                session_id=session.session_id,
                escalation_id=session.last_escalation_id,
                expected_expires_at=new_expires,
            )


__all__ = [
    "BotUserNotifier",
    "EscalationTimeoutHandler",
    "SessionReleaser",
    "TelegramTicketCloser",
    "create_release_use_case",
    "make_notice_resolver",
    "make_timeout_notice_resolver",
]
