"""Идемпотентный обработчик ``EscalationEvent`` из RabbitMQ."""

from __future__ import annotations

import logging

from ai_runner_client.schemas import EscalationEvent
from web_chat_widget.bridges.base import OperatorBridge
from web_chat_widget.repository import ChatSessionStore

logger = logging.getLogger(__name__)


class EscalationHandler:
    """Доставляет тикет в мост операторов, не создавая дублей при повторной доставке.

    Гарантии *at-least-once*:
      * событие с ``escalation_id <= last_escalation_id`` подтверждается без вызова моста;
      * при уже открытой эскалации с ``external_thread_id`` тред переиспользуется;
      * снимок тикета (``bridge_type``, ``external_thread_id``, ``last_escalation_id``)
        сохраняется одной транзакцией репозитория.
    """

    def __init__(
        self,
        *,
        repository: ChatSessionStore,
        bridge: OperatorBridge,
        service_code: str | None = None,
    ) -> None:
        self._repository = repository
        self._bridge = bridge
        self._service_code = service_code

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
            await self._repository.mark_escalated(
                event.session_id,
                bridge_type=session.bridge_type or self._bridge.bridge_type,
                external_thread_id=session.external_thread_id,
                escalation_id=event.escalation_id,
            )
            return

        thread_id = await self._bridge.open_ticket(event)
        await self._repository.mark_escalated(
            event.session_id,
            bridge_type=self._bridge.bridge_type,
            external_thread_id=thread_id,
            escalation_id=event.escalation_id,
        )
        logger.info(
            "escalation ticket created",
            extra={
                "service_code": self._service_code,
                "session_id": event.session_id,
                "escalation_id": event.escalation_id,
                "external_thread_id": thread_id,
            },
        )
