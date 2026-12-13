"""Мост к операторам через супергруппу Telegram с Forum Topics."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from aiogram import Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import SecretStr

from ai_runner_client.schemas import EscalationEvent
from ai_runner_client.settings import secret_value
from ai_runner_client.telegram import create_telegram_bot
from web_chat_widget.bridges.base import OperatorReleaseCallback, OperatorReplyCallback, SessionLookup
from web_chat_widget.formatting import (
    format_release_card,
    format_ticket_card,
    format_topic_name,
    format_visitor_message,
    page_url,
    split_text,
    visitor_identity,
)
from web_chat_widget.ports import ConfigProvider
from web_chat_widget.widget_config import WebWidgetConfig

logger = logging.getLogger(__name__)

RELEASE_CALLBACK_DATA = "web:release"
RELEASE_BUTTON_TEXT = "✅ Вернуть диалог боту"


class TelegramForumBridge:
    """Служебный бот-мост (``OPERATOR_TG_BOT_TOKEN``), отдельный от ``tg_universal_bot``.

    Читает ``operator_chat_id`` и ``use_forum_topics`` из актуального конфига,
    создаёт топик и карточку тикета, пересылает сообщения в обе стороны
    и игнорирует топики, не принадлежащие ``web_chat_widget``.
    """

    bridge_type = "telegram"

    def __init__(
        self,
        *,
        token: SecretStr | str,
        config_provider: ConfigProvider[WebWidgetConfig],
        repository: SessionLookup,
        on_operator_reply: OperatorReplyCallback,
        on_operator_release: OperatorReleaseCallback,
        proxy_url: SecretStr | str | None = None,
        service_code: str | None = None,
    ) -> None:
        self._bot = create_telegram_bot(secret_value(token), proxy_url=proxy_url)
        self._config_provider = config_provider
        self._repository = repository
        self._on_operator_reply = on_operator_reply
        self._on_operator_release = on_operator_release
        self._service_code = service_code

        self._router = Router(name="web_widget_operator_bridge")
        self._register_handlers()
        self._dispatcher = Dispatcher()
        self._dispatcher.include_router(self._router)
        self._polling_task: asyncio.Task[None] | None = None

    # --- жизненный цикл ---------------------------------------------------

    async def start(self) -> None:
        """Запускает long-polling служебного бота-моста в фоновой задаче."""
        if self._polling_task is not None:
            return
        self._polling_task = asyncio.create_task(self._poll(), name="web-widget-operator-bridge")
        logger.info("telegram operator bridge started", extra={"service_code": self._service_code})

    async def stop(self) -> None:
        """Останавливает polling и закрывает HTTP-сессию бота."""
        if self._polling_task is not None:
            with contextlib.suppress(RuntimeError):
                await self._dispatcher.stop_polling()
            with contextlib.suppress(asyncio.CancelledError):
                await self._polling_task
            self._polling_task = None
        with contextlib.suppress(Exception):
            await self._bot.session.close()
        logger.info("telegram operator bridge stopped", extra={"service_code": self._service_code})

    async def _poll(self) -> None:
        try:
            await self._dispatcher.start_polling(self._bot, handle_signals=False)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "telegram operator bridge polling stopped unexpectedly",
                extra={"service_code": self._service_code},
            )

    # --- OperatorBridge ---------------------------------------------------

    async def open_ticket(self, event: EscalationEvent) -> str | None:
        """Создаёт топик и карточку тикета; возвращает ``str(message_thread_id)``."""
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        if config is None or chat_id is None:
            logger.warning(
                "operator_chat_id is not configured, ticket is not delivered",
                extra={
                    "service_code": self._service_code,
                    "session_id": event.session_id,
                    "escalation_id": event.escalation_id,
                },
            )
            return None

        visitor_name, _ = visitor_identity(event)
        thread_id: int | None = None
        if config.telegram_bridge.use_forum_topics:
            created = await self._bot.create_forum_topic(
                chat_id=chat_id,
                name=format_topic_name(event, visitor_name=visitor_name),
            )
            thread_id = created.message_thread_id

        keyboard: InlineKeyboardMarkup | None = None
        if thread_id is not None:
            # callback_data — константа: сессия определяется по message_thread_id карточки,
            # поэтому длинный session_id не упирается в лимит Telegram в 64 байта.
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=RELEASE_BUTTON_TEXT, callback_data=RELEASE_CALLBACK_DATA)]]
            )
        await self._bot.send_message(
            chat_id=chat_id,
            text=format_ticket_card(event, visitor_name=visitor_name, page_url=page_url(event)),
            message_thread_id=thread_id,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return str(thread_id) if thread_id is not None else None

    async def forward_user_message(self, thread_id: str, text: str, sender_name: str) -> None:
        """Пересылает сообщение посетителя сайта в тред оператора."""
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        numeric_thread = _as_thread_id(thread_id)
        if chat_id is None or numeric_thread is None:
            logger.warning(
                "cannot forward visitor message: bridge is not configured",
                extra={"service_code": self._service_code},
            )
            return
        body = format_visitor_message(text, sender_name=sender_name)
        for part in split_text(body):
            await self._bot.send_message(
                chat_id=chat_id,
                text=part,
                message_thread_id=numeric_thread,
                parse_mode=ParseMode.HTML,
            )

    async def close_ticket(self, thread_id: str) -> None:
        """Закрывает Forum Topic; повторное закрытие не считается ошибкой."""
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        numeric_thread = _as_thread_id(thread_id)
        if chat_id is None or numeric_thread is None:
            return
        try:
            await self._bot.close_forum_topic(
                chat_id=chat_id,
                message_thread_id=numeric_thread,
            )
        except TelegramAPIError:
            logger.warning(
                "cannot close forum topic",
                extra={"service_code": self._service_code, "topic_id": numeric_thread},
            )

    # --- обработчики супергруппы ------------------------------------------

    def _register_handlers(self) -> None:
        @self._router.message(F.text)
        async def handle_operator_message(message: Message) -> None:
            await self._on_message(message)

        @self._router.callback_query(F.data == RELEASE_CALLBACK_DATA)
        async def handle_release(callback: CallbackQuery) -> None:
            await self._on_release(callback)

    async def _on_message(self, message: Message) -> None:
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        if chat_id is None or message.chat.id != chat_id or message.message_thread_id is None:
            return  # чужой чат или сообщение вне топика
        if not message.text:
            return
        session = await self._repository.get_session_by_external_thread_id(
            str(message.message_thread_id),
            bridge_type=self.bridge_type,
        )
        if session is None:
            logger.debug(
                "operator message in foreign topic ignored",
                extra={"service_code": self._service_code},
            )
            return
        await self._on_operator_reply(session.session_id, message.text)

    async def _on_release(self, callback: CallbackQuery) -> None:
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        if (
            chat_id is None
            or not isinstance(callback.message, Message)
            or callback.message.chat.id != chat_id
            or callback.message.message_thread_id is None
        ):
            await callback.answer()
            return

        # Тред карточки однозначно определяет сессию: чужие топики и подделка payload невозможны.
        session = await self._repository.get_session_by_external_thread_id(
            str(callback.message.message_thread_id),
            bridge_type=self.bridge_type,
        )
        if session is None:
            logger.debug(
                "release callback in foreign topic ignored",
                extra={"service_code": self._service_code},
            )
            await callback.answer()
            return

        await self._on_operator_release(session.session_id)
        await self.close_ticket(str(callback.message.message_thread_id))
        with contextlib.suppress(TelegramAPIError):
            await self._bot.edit_message_text(
                chat_id=chat_id,
                message_id=callback.message.message_id,
                text=format_release_card(session.last_escalation_id),
                parse_mode=ParseMode.HTML,
            )
        await callback.answer("Диалог возвращён ассистенту")

    @property
    def _config(self) -> WebWidgetConfig | None:
        return self._config_provider.current_config


def _as_thread_id(thread_id: str) -> int | None:
    try:
        return int(thread_id)
    except ValueError:
        return None
