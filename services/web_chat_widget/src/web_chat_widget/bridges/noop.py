"""Мост-заглушка: используется для ``operator_bridge == "none"`` и до реализации CRM."""

from __future__ import annotations

import logging

from ai_runner_client.escalation_release import ReleaseReason
from ai_runner_client.schemas import EscalationEvent

logger = logging.getLogger(__name__)


class NoOpBridge:
    """Ничего не отправляет, но сохраняет работоспособность сервиса и журналирует события."""

    bridge_type = "none"

    def __init__(self, *, service_code: str | None = None) -> None:
        self._service_code = service_code

    async def start(self) -> None:
        logger.warning(
            "operator bridge is disabled, escalations are not delivered",
            extra={"service_code": self._service_code},
        )

    async def stop(self) -> None:
        """Фоновых задач нет."""

    async def open_ticket(self, event: EscalationEvent) -> str | None:
        logger.warning(
            "no-op bridge: escalation ticket is not delivered",
            extra={
                "service_code": self._service_code,
                "session_id": event.session_id,
                "escalation_id": event.escalation_id,
            },
        )
        return None

    async def forward_user_message(self, thread_id: str, text: str, sender_name: str) -> None:
        logger.debug(
            "no-op bridge: visitor message is dropped",
            extra={"service_code": self._service_code},
        )

    async def close_ticket(self, thread_id: str) -> None:
        """Закрывать нечего."""

    async def close_ticket_by_system(
        self,
        thread_id: str,
        reason: ReleaseReason,
        *,
        escalation_id: int | None = None,
    ) -> None:
        """Закрывать нечего: доставки тикетов нет."""
