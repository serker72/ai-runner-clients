"""Обработчики стороны оператора: тикеты, ответы в топик и возврат диалога боту."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ai_runner_client.schemas import EscalationEvent
from tg_universal_bot.bot_config import TelegramBotConfig
from tg_universal_bot.formatting import (
    format_escalation_card,
    format_operator_message,
    format_release_card,
    format_topic_name,
)
from tg_universal_bot.ports import AgentRunner, ConfigProvider, TelegramGateway
from tg_universal_bot.repository import SessionRepository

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
    ) -> None:
        self._config_manager = config_manager
        self._repository = repository
        self._ai_runner = ai_runner
        self._gateway = gateway
        self._service_code = service_code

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
            )
            return

        topic_id = await self._resolve_topic(config, event, session.is_escalated, session.topic_id, user_name)
        await self._gateway.send_card(
            config.operator_chat_id,
            format_escalation_card(event, user_name=user_name, username=username),
            thread_id=topic_id,
            callback_text=RELEASE_BUTTON_TEXT,
            callback_data=release_callback_data(event.session_id),
        )
        await self._repository.mark_escalated(
            event.session_id,
            topic_id=topic_id,
            escalation_id=event.escalation_id,
        )
        logger.info(
            "escalation ticket created",
            extra={
                "session_id": event.session_id,
                "escalation_id": event.escalation_id,
                "service_code": self._service_code,
            },
        )

    async def on_operator_message(self, topic_id: int, text: str) -> bool:
        """Пересылает ответ оператора пользователю; чужие топики игнорируются."""
        session = await self._repository.get_session_by_topic_id(topic_id)
        if session is None:
            logger.debug("operator message in foreign topic ignored", extra={"escalation_id": None})
            return False
        await self._gateway.send_html(session.chat_id, format_operator_message(text))
        return True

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

        config = self.config
        try:
            await self._ai_runner.release_session(session.session_id)
        except httpx.HTTPError:
            logger.exception("ai-runner session release failed", extra={"session_id": session.session_id})
            if callback_query_id is not None:
                await self._gateway.answer_callback(callback_query_id, "Не удалось вернуть диалог. Попробуйте ещё раз.")
            return False

        await self._repository.clear_escalation(session.session_id)

        if config.operator_chat_id is not None and session.topic_id is not None:
            await self._gateway.close_topic(config.operator_chat_id, session.topic_id)
            if message_id is not None:
                await self._gateway.edit_card(
                    config.operator_chat_id,
                    message_id,
                    format_release_card(session.last_escalation_id),
                )
        await self._gateway.send_text(session.chat_id, config.release_user_notice)
        if callback_query_id is not None:
            await self._gateway.answer_callback(callback_query_id, "Диалог возвращён боту")
        logger.info(
            "session released back to ai",
            extra={
                "session_id": session.session_id,
                "escalation_id": session.last_escalation_id,
                "service_code": self._service_code,
            },
        )
        return True

    async def _resolve_topic(
        self,
        config: TelegramBotConfig,
        event: EscalationEvent,
        is_escalated: bool,
        existing_topic_id: int | None,
        user_name: str,
    ) -> int | None:
        if existing_topic_id is not None and is_escalated:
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
