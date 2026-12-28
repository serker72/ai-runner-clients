"""Идемпотентный обработчик ``EscalationEvent`` из RabbitMQ."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime

from ai_runner_client.escalation_timeout import EscalationTimer
from ai_runner_client.schemas import EscalationEvent
from ai_runner_client.session_messages import ESCALATION_EVENT_TEXT, escalation_correlation_id
from web_chat_widget.bridges.base import OperatorBridge
from web_chat_widget.ports import SessionMessages
from web_chat_widget.repository import ChatSessionStore

logger = logging.getLogger(__name__)


class EscalationHandler:
    """Доставляет тикет в мост операторов, не создавая дублей при повторной доставке.

    Гарантии *at-least-once*:
      * событие с ``escalation_id <= last_escalation_id`` подтверждается без вызова моста;
      * при уже открытой эскалации с ``external_thread_id`` тред переиспользуется;
      * снимок тикета (``bridge_type``, ``external_thread_id``, ``last_escalation_id``)
        сохраняется одной транзакцией репозитория;
      * при включённом автовозврате ставится отложенный таймер RabbitMQ.
    """

    def __init__(
        self,
        *,
        repository: ChatSessionStore,
        bridge: OperatorBridge,
        timer: EscalationTimer | None = None,
        timeout_minutes: Callable[[], int | None] | None = None,
        service_code: str | None = None,
        messages: SessionMessages | None = None,
    ) -> None:
        self._repository = repository
        self._bridge = bridge
        self._timer = timer
        self._timeout_minutes = timeout_minutes or (lambda: None)
        self._service_code = service_code
        self._messages = messages

    async def on_escalation(self, event: EscalationEvent) -> None:
        """Открывает тикет для события или подтверждает дубликат."""
        session = await self._repository.get_session(event.session_id)
        if session is None:
            logger.warning(
                "escalation for unknown session ignored",
                extra={"session_id": event.session_id, "escalation_id": event.escalation_id},
            )
            return

        if session.last_escalation_id is not None and session.last_escalation_id >= event.escalation_id:
            logger.info(
                "duplicate escalation_id ignored",
                extra={
                    "service_code": self._service_code,
                    "session_id": event.session_id,
                    "escalation_id": event.escalation_id,
                },
            )
            return

        if session.is_escalated and session.external_thread_id is not None:
            logger.info(
                "existing operator thread reused",
                extra={
                    "service_code": self._service_code,
                    "session_id": event.session_id,
                    "escalation_id": event.escalation_id,
                },
            )
            expires_at = await self._repository.mark_escalated(
                event.session_id,
                bridge_type=session.bridge_type or self._bridge.bridge_type,
                external_thread_id=session.external_thread_id,
                escalation_id=event.escalation_id,
                timeout_minutes=self._timeout_minutes(),
            )
            await self._schedule_timeout(event.session_id, event.escalation_id, expires_at)
            await self._save_escalation_event(event.session_id, event.escalation_id)
            return

        thread_id = await self._bridge.open_ticket(event)
        expires_at = await self._repository.mark_escalated(
            event.session_id,
            bridge_type=self._bridge.bridge_type,
            external_thread_id=thread_id,
            escalation_id=event.escalation_id,
            timeout_minutes=self._timeout_minutes(),
        )
        await self._schedule_timeout(event.session_id, event.escalation_id, expires_at)
        await self._save_escalation_event(event.session_id, event.escalation_id)
        logger.info(
            "escalation ticket created",
            extra={
                "service_code": self._service_code,
                "session_id": event.session_id,
                "escalation_id": event.escalation_id,
                "external_thread_id": thread_id,
            },
        )

    async def _save_escalation_event(self, session_id: str, escalation_id: int) -> None:
        """Служебное событие «диалог переведён на оператора» в историю ``ai-runner``."""
        if self._messages is None:
            return
        await self._messages.save_system(
            session_id,
            ESCALATION_EVENT_TEXT,
            correlation_id=escalation_correlation_id(escalation_id),
        )

    async def _schedule_timeout(
        self,
        session_id: str,
        escalation_id: int,
        expires_at: datetime | None,
    ) -> None:
        if self._timer is None or expires_at is None:
            return
        await self._timer.schedule(
            session_id=session_id,
            escalation_id=escalation_id,
            expected_expires_at=expires_at,
        )
