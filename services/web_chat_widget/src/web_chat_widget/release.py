"""Сборка идемпотентного сценария освобождения сессии для веб-виджета."""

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
from web_chat_widget.bridges.base import OperatorBridge
from web_chat_widget.connection_manager import ConnectionManager
from web_chat_widget.payloads import escalation_state_payload, message_payload
from web_chat_widget.ports import AgentRunner, ConfigProvider, SessionMessages
from web_chat_widget.repository import ChatRepository
from web_chat_widget.widget_config import WebWidgetConfig, effective_timeout_minutes

logger = logging.getLogger(__name__)


class SessionReleaser(Protocol):
    """Порт юзкейса освобождения сессии (реализация — ``EscalationReleaseUseCase``)."""

    async def release(self, session_id: str, reason: ReleaseReason) -> EscalationReleaseOutcome: ...


class WidgetSessionNotifier:
    """Сохраняет уведомление в историю и пушит его в открытые сокеты сессии."""

    def __init__(self, *, repository: ChatRepository, connections: ConnectionManager) -> None:
        self._repository = repository
        self._connections = connections

    async def notify(self, session_id: str, notice: str) -> None:
        try:
            saved = await self._repository.add_message(session_id, role="system", content=notice)
        except LookupError:
            logger.warning("release notice for unknown session dropped", extra={"session_id": session_id})
            return
        await self._connections.send(session_id, message_payload(saved))
        await self._connections.send(session_id, escalation_state_payload(False))


def make_notice_resolver(config: ConfigProvider[WebWidgetConfig]) -> NoticeResolver:
    """Резолвер текста уведомления по причине завершения ожидания оператора."""

    def resolve(reason: ReleaseReason) -> str:
        current = config.current_config or WebWidgetConfig()
        return {
            "operator": current.release_user_notice,
            "user_cancel": current.user_cancel_notice,
            "timeout": current.timeout_release_notice,
        }[reason]

    return resolve


def make_timeout_notice_resolver(config: ConfigProvider[WebWidgetConfig]) -> TimeoutNoticeResolver:
    """Резолвер уведомления при автозакрытии по таймауту (с учётом ответа оператора)."""

    def resolve(operator_replied: bool) -> str:
        current = config.current_config or WebWidgetConfig()
        if operator_replied:
            return current.timeout_release_notice_after_reply
        return current.timeout_release_notice

    return resolve


def create_release_use_case(
    *,
    config: ConfigProvider[WebWidgetConfig],
    repository: ChatRepository,
    ai_runner: AgentRunner,
    bridge: OperatorBridge,
    connections: ConnectionManager,
    service_code: str,
    messages: SessionMessages | None = None,
) -> EscalationReleaseUseCase:
    """Собирает юзкейс освобождения сессии для виджета."""
    return EscalationReleaseUseCase(
        store=repository,
        core=ai_runner,
        closer=bridge,
        notifier=WidgetSessionNotifier(repository=repository, connections=connections),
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
        repository: ChatRepository,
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
        now = self._clock()
        session: TimeoutSessionState | None = await self._repository.get_timeout_state(message.session_id)
        action = decide_timeout_action(session=session, message=message, now=now)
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
    "EscalationTimeoutHandler",
    "SessionReleaser",
    "WidgetSessionNotifier",
    "create_release_use_case",
    "make_notice_resolver",
    "make_timeout_notice_resolver",
]
