"""Обработчики стороны оператора: тикеты, ответы в топик и возврат диалога боту."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ai_runner_client.escalation_timeout import EscalationTimer
from ai_runner_client.schemas import EscalationEvent
from ai_runner_client.session_messages import ESCALATION_EVENT_TEXT, escalation_correlation_id
from tg_universal_bot.bot_config import TelegramBotConfig
from tg_universal_bot.formatting import (
    format_escalation_card,
    format_operator_message,
    format_release_card,
    format_topic_name,
)
from tg_universal_bot.handlers._common import send_html_with_fallback
from tg_universal_bot.ports import AgentRunner, ConfigProvider, SessionMessages, TelegramGateway
from tg_universal_bot.repository import SessionRepository, SessionSnapshot

if TYPE_CHECKING:
    from tg_universal_bot.release import SessionReleaser

logger = logging.getLogger(__name__)

RELEASE_CALLBACK_PREFIX = "release:"
RELEASE_BUTTON_TEXT = "✅ Вернуть диалог боту"


def release_callback_data(session_id: str) -> str:
    """``callback_data`` кнопки возврата диалога боту."""
    return f"{RELEASE_CALLBACK_PREFIX}{session_id}"


class OperatorHandlers:
    """Эскалации из RabbitMQ, ответы оператора и release сессии."""

    def __init__(
        self,
        *,
        config_manager: ConfigProvider[TelegramBotConfig],
        repository: SessionRepository,
        ai_runner: AgentRunner,
        gateway: TelegramGateway,
        service_code: str,
        releaser: SessionReleaser | None = None,
        timer: EscalationTimer | None = None,
        timeout_minutes: Callable[[], int | None] | None = None,
        messages: SessionMessages | None = None,
    ) -> None:
        self._config_manager = config_manager
        self._repository = repository
        self._ai_runner = ai_runner
        self._gateway = gateway
        self._service_code = service_code
        self._releaser = releaser
        self._timer = timer
        self._timeout_minutes = timeout_minutes or (lambda: None)
        self._messages = messages

    @property
    def config(self) -> TelegramBotConfig:
        return self._config_manager.current_config or TelegramBotConfig()

    async def handle_escalation(self, event: EscalationEvent) -> None:
        """Идемпотентно открывает топик и публикует карточку тикета."""
        session = await self._repository.get_session_by_session_id(event.session_id)
        if session is None:
            logger.warning(
                "escalation for unknown session ignored",
                extra={"session_id": event.session_id, "escalation_id": event.escalation_id},
            )
            return

        if session.last_escalation_id is not None and session.last_escalation_id >= event.escalation_id:
            logger.info(
                "duplicate escalation_id ignored",
                extra={"session_id": event.session_id, "escalation_id": event.escalation_id},
            )
            return

        config = self.config
        user_name, username = _user_identity(event)
        if config.operator_chat_id is None:
            logger.warning(
                "operator_chat_id is not configured, ticket is not delivered",
                extra={"session_id": event.session_id, "escalation_id": event.escalation_id},
            )
            await self._repository.mark_escalated(
                event.session_id,
                topic_id=None,
                escalation_id=event.escalation_id,
                timeout_minutes=self._timeout_minutes(),
            )
            await self._save_escalation_event(event.session_id, event.escalation_id)
            return

        thread_id = await self._resolve_topic(config, event, session.is_escalated, session.topic_id, user_name)
        card_message_id = await self._gateway.send_card(
            config.operator_chat_id,
            format_escalation_card(event, user_name=user_name, username=username),
            thread_id=thread_id,
            callback_text=RELEASE_BUTTON_TEXT,
            callback_data=release_callback_data(event.session_id),
        )
        # В режиме единого чата роль ``topic_id`` играет ``message_id`` карточки:
        # именно её редактирует closer при закрытии тикета системой.
        topic_id = thread_id if config.use_forum_topics else card_message_id
        expires_at = await self._repository.mark_escalated(
            event.session_id,
            topic_id=topic_id,
            escalation_id=event.escalation_id,
            timeout_minutes=self._timeout_minutes(),
        )
        if expires_at is not None and self._timer is not None:
            await self._timer.schedule(
                session_id=event.session_id,
                escalation_id=event.escalation_id,
                expected_expires_at=expires_at,
            )
        await self._save_escalation_event(event.session_id, event.escalation_id)
        logger.info(
            "escalation ticket created",
            extra={
                "session_id": event.session_id,
                "escalation_id": event.escalation_id,
                "service_code": self._service_code,
            },
        )

    async def on_operator_message(self, topic_id: int, text: str, *, html_text: str | None = None) -> bool:
        """Пересылает ответ оператора пользователю; чужие топики игнорируются."""
        session = await self._repository.get_session_by_topic_id(topic_id)
        if session is None:
            logger.debug("operator message in foreign topic ignored", extra={"escalation_id": None})
            return False
        await self._deliver_operator_reply(session, text, html_text=html_text)
        return True

    async def on_operator_ticket_reply(
        self,
        escalation_id: int,
        text: str,
        *,
        html_text: str | None = None,
    ) -> bool:
        """Ответ оператора реплаем по номеру тикета (режим единого чата).

        Доставляется только в активную (не закрытую) сессию, эскалированную
        именно этим тикетом: реплай на старый закрытый тикет игнорируется.
        """
        session = await self._repository.get_escalated_session_by_escalation_id(escalation_id)
        if session is None:
            logger.info(
                "operator reply for closed or unknown ticket ignored",
                extra={"escalation_id": escalation_id, "service_code": self._service_code},
            )
            return False
        await self._deliver_operator_reply(session, text, html_text=html_text)
        return True

    async def _deliver_operator_reply(
        self,
        session: SessionSnapshot,
        text: str,
        *,
        html_text: str | None = None,
    ) -> None:
        await send_html_with_fallback(
            self._gateway,
            session.chat_id,
            html_message=format_operator_message(text, html_text=html_text),
            plain_message=format_operator_message(text),
            log_context={
                "service_code": self._service_code,
                "session_id": session.session_id,
                "escalation_id": session.last_escalation_id,
                "direction": "operator_to_user",
            },
        )
        # Реплика оператора остаётся в истории диалога ai-runner (best-effort).
        if self._messages is not None:
            await self._messages.save_operator(
                session.session_id,
                text,
                correlation_id=escalation_correlation_id(session.last_escalation_id),
            )
        # Ответ оператора — признак активности: продлеваем ожидание и переставляем таймер.
        expires_at = await self._repository.touch_escalation(
            session.session_id,
            timeout_minutes=self._timeout_minutes(),
        )
        if expires_at is not None and self._timer is not None:
            await self._timer.schedule(
                session_id=session.session_id,
                escalation_id=session.last_escalation_id,
                expected_expires_at=expires_at,
            )

    async def on_release(
        self,
        session_id: str,
        *,
        message_id: int | None = None,
        callback_query_id: str | None = None,
    ) -> bool:
        """Возвращает диалог боту: release в ``ai-runner``, закрытие топика, уведомление."""
        session = await self._repository.get_session_by_session_id(session_id)
        if session is None:
            logger.warning("release for unknown session ignored", extra={"session_id": session_id})
            return False
        if self._releaser is None:  # pragma: no cover - зависит от wiring в main.py
            logger.warning("releaser is not configured", extra={"service_code": self._service_code})
            return False

        config = self.config
        outcome = await self._releaser.release(session.session_id, "operator")
        if outcome.status == "core_failed":
            if callback_query_id is not None:
                await self._gateway.answer_callback(callback_query_id, "Не удалось вернуть диалог. Попробуйте ещё раз.")
            return False
        if not outcome.released:
            # Сессию уже освободили отмена пользователя или таймаут — карточку не перезаписываем.
            if callback_query_id is not None:
                await self._gateway.answer_callback(callback_query_id, "Диалог уже возвращён ассистенту")
            return False

        if config.operator_chat_id is not None and message_id is not None:
            await self._gateway.edit_card(
                config.operator_chat_id,
                message_id,
                format_release_card(outcome.escalation_id),
            )
        if callback_query_id is not None:
            await self._gateway.answer_callback(callback_query_id, "Диалог возвращён боту")
        return True

    async def _save_escalation_event(self, session_id: str, escalation_id: int) -> None:
        """Служебное событие «диалог переведён на оператора» в историю ``ai-runner``."""
        if self._messages is None:
            return
        await self._messages.save_system(
            session_id,
            ESCALATION_EVENT_TEXT,
            correlation_id=escalation_correlation_id(escalation_id),
        )

    async def _resolve_topic(
        self,
        config: TelegramBotConfig,
        event: EscalationEvent,
        is_escalated: bool,
        existing_topic_id: int | None,
        user_name: str,
    ) -> int | None:
        if existing_topic_id is not None and is_escalated and config.use_forum_topics:
            return existing_topic_id
        if not config.use_forum_topics:
            return None
        assert config.operator_chat_id is not None  # проверено вызывающим кодом
        return await self._gateway.create_topic(
            config.operator_chat_id,
            format_topic_name(event, user_name=user_name),
        )


def _user_identity(event: EscalationEvent) -> tuple[str, str | None]:
    context: dict[str, Any] = event.client_context or {}
    full_name = str(context.get("full_name") or "").strip()
    username = context.get("username")
    user_name = full_name or (f"@{username}" if username else f"user {event.session_id}")
    return user_name, str(username) if username else None
