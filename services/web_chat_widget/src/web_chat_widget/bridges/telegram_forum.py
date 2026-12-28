"""Мост к операторам через Telegram (Forum Topics или единый чат)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict

from aiogram import Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import SecretStr

from ai_runner_client.escalation_release import ReleaseReason
from ai_runner_client.schemas import EscalationEvent
from ai_runner_client.settings import secret_value
from ai_runner_client.telegram import create_telegram_bot
from web_chat_widget.bridges.base import OperatorReleaseCallback, OperatorReplyCallback, SessionLookup
from web_chat_widget.formatting import (
    format_release_card,
    format_system_close_notice,
    format_system_closed_card,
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
MSG_TARGET_PREFIX = "msg:"
_AMBIGUOUS_TICKETS = "__ambiguous__"


class TelegramForumBridge:
    """Служебный бот-мост (``OPERATOR_TG_BOT_TOKEN``), отдельный от ``tg_universal_bot``.

    Поддерживает два режима работы в ``operator_chat_id``:
    - ``use_forum_topics=True``: отдельный Forum Topic на каждое обращение;
    - ``use_forum_topics=False``: единая лента сообщений с привязкой к карточке тикета.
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

        # Маппинг message_id (карточки и пересланных реплик клиента) -> "msg:<card_id>"
        self._message_to_ticket: dict[int, str] = {}
        # Активные тикеты режима одного чата в порядке открытия
        self._active_single_chat_tickets: OrderedDict[str, None] = OrderedDict()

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
        """Создаёт топик (если включено) и карточку тикета; возвращает внешний ID треда."""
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

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=RELEASE_BUTTON_TEXT, callback_data=RELEASE_CALLBACK_DATA)]]
        )
        sent = await self._bot.send_message(
            chat_id=chat_id,
            text=format_ticket_card(event, visitor_name=visitor_name, page_url=page_url(event)),
            message_thread_id=thread_id,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        if thread_id is not None:
            return str(thread_id)

        external_id = f"{MSG_TARGET_PREFIX}{sent.message_id}"
        self._track_single_chat_message(sent.message_id, external_id, active=True)
        return external_id

    async def forward_user_message(self, thread_id: str, text: str, sender_name: str) -> None:
        """Пересылает сообщение посетителя сайта в тред или ветку карточки тикета."""
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        target_kind, numeric_id = _parse_external_target(thread_id)
        if chat_id is None or numeric_id is None:
            logger.warning(
                "cannot forward visitor message: bridge is not configured",
                extra={"service_code": self._service_code},
            )
            return

        body = format_visitor_message(text, sender_name=sender_name)
        for part in split_text(body):
            if target_kind == "topic":
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=part,
                    message_thread_id=numeric_id,
                    parse_mode=ParseMode.HTML,
                )
            else:
                sent = await self._bot.send_message(
                    chat_id=chat_id,
                    text=part,
                    reply_to_message_id=numeric_id,
                    parse_mode=ParseMode.HTML,
                )
                self._track_single_chat_message(sent.message_id, thread_id, active=True)

    async def close_ticket(self, thread_id: str) -> None:
        """Закрывает Forum Topic или очищает привязку тикета в едином чате."""
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        target_kind, numeric_id = _parse_external_target(thread_id)
        if chat_id is None or numeric_id is None:
            logger.warning(
                "cannot close ticket: bridge is not configured or thread id is invalid",
                extra={
                    "service_code": self._service_code,
                    "external_thread_id": thread_id,
                    "operator_chat_id": chat_id,
                },
            )
            return
        if target_kind == "message":
            self._forget_single_chat_ticket(thread_id)
            return
        try:
            await self._bot.close_forum_topic(
                chat_id=chat_id,
                message_thread_id=numeric_id,
            )
        except TelegramAPIError:
            logger.warning(
                "cannot close forum topic",
                extra={"service_code": self._service_code, "topic_id": numeric_id},
            )

    async def close_ticket_by_system(
        self,
        thread_id: str,
        reason: ReleaseReason,
        *,
        escalation_id: int | None = None,
    ) -> None:
        """Помечает тикет закрытым по инициативе системы и убирает кнопку возврата.

        * единый чат (``msg:<id>``) — карточка редактируется, кнопка снимается,
          внутренние маппинги тикета очищаются;
        * Forum Topic — в ветку отправляется сервисное сообщение, затем ветка
          закрывается штатным ``close_forum_topic``.
        """
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        target_kind, numeric_id = _parse_external_target(thread_id)
        if chat_id is None or numeric_id is None:
            logger.warning(
                "cannot close ticket: bridge is not configured or thread id is invalid",
                extra={
                    "service_code": self._service_code,
                    "external_thread_id": thread_id,
                    "reason": reason,
                    "operator_chat_id": chat_id,
                },
            )
            return

        if target_kind == "message":
            self._forget_single_chat_ticket(thread_id)
            if reason == "operator":
                # Карточку при возврате оператором редактирует обработчик кнопки.
                logger.debug(
                    "closed ticket card is edited by operator handler, system edit skipped",
                    extra={
                        "service_code": self._service_code,
                        "message_id": numeric_id,
                        "reason": reason,
                    },
                )
                return
            try:
                await self._bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=numeric_id,
                    text=format_system_closed_card(reason, escalation_id),
                    parse_mode=ParseMode.HTML,
                    # Пустая клавиатура снимает кнопку возврата диалога.
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
                )
            except TelegramAPIError:
                logger.warning(
                    "cannot edit closed ticket card",
                    extra={"service_code": self._service_code, "message_id": numeric_id},
                )
            else:
                logger.info(
                    "closed ticket card edited, release button removed",
                    extra={
                        "service_code": self._service_code,
                        "message_id": numeric_id,
                        "reason": reason,
                    },
                )
            return

        try:
            await self._bot.send_message(
                chat_id=chat_id,
                text=format_system_close_notice(reason, escalation_id),
                message_thread_id=numeric_id,
                parse_mode=ParseMode.HTML,
            )
        except TelegramAPIError:
            logger.warning(
                "cannot send system close notice",
                extra={"service_code": self._service_code, "topic_id": numeric_id},
            )
        await self.close_ticket(thread_id)
        logger.info(
            "closed forum topic by system",
            extra={
                "service_code": self._service_code,
                "topic_id": numeric_id,
                "reason": reason,
            },
        )

    # --- обработчики группы -----------------------------------------------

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
        if chat_id is None or message.chat.id != chat_id or not message.text:
            return

        # 1. Режим Forum Topics: ищем сессию по message_thread_id
        if message.message_thread_id is not None:
            session = await self._repository.get_session_by_external_thread_id(
                str(message.message_thread_id),
                bridge_type=self.bridge_type,
            )
            if session is not None:
                await self._on_operator_reply(session.session_id, message.text)
                return

        # 2. Режим единого чата: по Reply на карточку/сообщение или в единственный активный тикет
        external_id = self._resolve_single_chat_external_id(message)
        if external_id == _AMBIGUOUS_TICKETS:
            with contextlib.suppress(TelegramAPIError):
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "⚠️ Открыто несколько активных обращений. "
                        "Ответьте через «Ответить» (Reply) на карточку нужного тикета."
                    ),
                    reply_to_message_id=message.message_id,
                )
            return
        if external_id is None:
            logger.debug(
                "operator message without active single-chat ticket ignored",
                extra={"service_code": self._service_code},
            )
            return

        session = await self._repository.get_session_by_external_thread_id(
            external_id,
            bridge_type=self.bridge_type,
        )
        if session is None:
            self._forget_single_chat_ticket(external_id)
            return
        await self._on_operator_reply(session.session_id, message.text)

    async def _on_release(self, callback: CallbackQuery) -> None:
        config = self._config
        chat_id = config.telegram_bridge.operator_chat_id if config is not None else None
        if chat_id is None or not isinstance(callback.message, Message) or callback.message.chat.id != chat_id:
            await callback.answer()
            return

        session = None
        external_id: str | None = None
        if callback.message.message_thread_id is not None:
            candidate = str(callback.message.message_thread_id)
            session = await self._repository.get_session_by_external_thread_id(
                candidate,
                bridge_type=self.bridge_type,
            )
            if session is not None:
                external_id = candidate

        if session is None:
            candidate = f"{MSG_TARGET_PREFIX}{callback.message.message_id}"
            session = await self._repository.get_session_by_external_thread_id(
                candidate,
                bridge_type=self.bridge_type,
            )
            if session is not None:
                external_id = candidate

        if session is None or external_id is None:
            logger.debug(
                "release callback in foreign topic or message ignored",
                extra={"service_code": self._service_code},
            )
            await callback.answer()
            return

        released = await self._on_operator_release(session.session_id)
        if not released:
            # Сессию уже освободили отмена клиента или таймаут — карточку не перезаписываем.
            await callback.answer("Диалог уже возвращён ассистенту")
            return
        with contextlib.suppress(TelegramAPIError):
            await self._bot.edit_message_text(
                chat_id=chat_id,
                message_id=callback.message.message_id,
                text=format_release_card(session.last_escalation_id),
                parse_mode=ParseMode.HTML,
            )
        await callback.answer("Диалог возвращён ассистенту")

    def _resolve_single_chat_external_id(self, message: Message) -> str | None:
        reply_to = message.reply_to_message
        if reply_to is not None and getattr(reply_to, "forum_topic_created", None) is None:
            mapped = self._message_to_ticket.get(reply_to.message_id)
            if mapped is not None:
                return mapped
            return f"{MSG_TARGET_PREFIX}{reply_to.message_id}"

        if len(self._active_single_chat_tickets) == 1:
            return next(iter(self._active_single_chat_tickets))
        if len(self._active_single_chat_tickets) > 1:
            return _AMBIGUOUS_TICKETS
        return None

    def _track_single_chat_message(self, message_id: int, external_id: str, *, active: bool) -> None:
        self._message_to_ticket[message_id] = external_id
        if active:
            self._active_single_chat_tickets[external_id] = None

    def _forget_single_chat_ticket(self, external_id: str) -> None:
        self._active_single_chat_tickets.pop(external_id, None)
        stale_ids = [mid for mid, target in self._message_to_ticket.items() if target == external_id]
        for mid in stale_ids:
            self._message_to_ticket.pop(mid, None)

    @property
    def _config(self) -> WebWidgetConfig | None:
        return self._config_provider.current_config


def _parse_external_target(external_id: str) -> tuple[str | None, int | None]:
    if external_id.startswith(MSG_TARGET_PREFIX):
        raw_id = external_id.removeprefix(MSG_TARGET_PREFIX)
        try:
            return "message", int(raw_id)
        except ValueError:
            return None, None
    try:
        return "topic", int(external_id)
    except ValueError:
        return None, None
