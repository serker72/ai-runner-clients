"""Реализация ``TelegramGateway`` поверх aiogram Bot API."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from aiogram import Bot
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)

from tg_universal_bot.bot_config import AgentOption
from tg_universal_bot.formatting import escape_html, split_text
from tg_universal_bot.ports import InlineButtonSpec, ReplyButtonSpec

logger = logging.getLogger(__name__)

#: Текст inline-кнопки отмены вызова оператора в личном чате с ботом.
CANCEL_BUTTON_TEXT = "↩️ Вернуться к ассистенту"


def build_agent_keyboard(
    agents: Sequence[AgentOption],
    active_agent: str | None = None,
) -> InlineKeyboardMarkup:
    """Inline-клавиатура выбора агента с отметкой ``✅ `` у активного."""
    rows: list[list[InlineKeyboardButton]] = []
    for option in agents:
        title = f"✅ {option.title}" if option.agent_name == active_agent else option.title
        rows.append([InlineKeyboardButton(text=title, callback_data=f"agent:{option.agent_name}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class AiogramGateway:
    """Тонкая обёртка над ``aiogram.Bot``: без бизнес-логики и без БД."""

    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def send_text(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        message_id = 0
        for part in split_text(text):
            message = await self._bot.send_message(
                chat_id=chat_id,
                text=escape_html(part),
                message_thread_id=thread_id,
                parse_mode=ParseMode.HTML,
            )
            message_id = message.message_id
        return message_id

    async def send_html(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        """Отправляет заранее отформатированный HTML без повторного экранирования."""
        message_id = 0
        for part in split_text(text):
            message = await self._bot.send_message(
                chat_id=chat_id,
                text=part,
                message_thread_id=thread_id,
                parse_mode=ParseMode.HTML,
            )
            message_id = message.message_id
        return message_id

    async def send_html_with_keyboard(
        self,
        chat_id: int,
        text: str,
        *,
        inline_rows: Sequence[Sequence[InlineButtonSpec]] | None = None,
        reply_rows: Sequence[Sequence[ReplyButtonSpec]] | None = None,
        remove_reply_keyboard: bool = False,
        thread_id: int | None = None,
    ) -> int:
        """Отправляет HTML с inline/reply-клавиатурой или снимает reply-клавиатуру."""
        markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | ReplyKeyboardRemove | None = None
        if inline_rows is not None:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[[self._inline_button(spec) for spec in row] for row in inline_rows]
            )
        elif reply_rows is not None:
            markup = ReplyKeyboardMarkup(
                keyboard=[
                    [KeyboardButton(text=spec.text, request_contact=spec.request_contact) for spec in row]
                    for row in reply_rows
                ],
                resize_keyboard=True,
                one_time_keyboard=True,
            )
        elif remove_reply_keyboard:
            markup = ReplyKeyboardRemove()
        message = await self._bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return message.message_id

    @staticmethod
    def _inline_button(spec: InlineButtonSpec) -> InlineKeyboardButton:
        if spec.web_app_url is not None:
            return InlineKeyboardButton(text=spec.text, web_app=WebAppInfo(url=spec.web_app_url))
        if spec.url is not None:
            return InlineKeyboardButton(text=spec.text, url=spec.url)
        return InlineKeyboardButton(text=spec.text, callback_data=(spec.callback_data or "")[:64])

    async def send_typing(self, chat_id: int) -> None:
        await self._bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    async def send_agent_choice(
        self,
        chat_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        thread_id: int | None = None,
        active_agent: str | None = None,
    ) -> int:
        keyboard = build_agent_keyboard(agents, active_agent)
        message = await self._bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return message.message_id

    async def edit_agent_choice(
        self,
        chat_id: int,
        message_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        active_agent: str | None = None,
    ) -> None:
        """Обновляет текст и клавиатуру меню: строка «Текущий агент» соответствует выбору.

        Повторный клик по уже активному агенту даёт идентичное сообщение —
        Telegram отвечает ``message is not modified``; это не ошибка.
        """
        try:
            await self._bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=build_agent_keyboard(agents, active_agent),
            )
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error):
                raise
            logger.debug("agent choice message already up to date", extra={"chat_id": chat_id})

    async def send_cancel_choice(self, chat_id: int, text: str, *, callback_data: str) -> int:
        """Сообщение с кнопкой отмены вызова оператора."""
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=CANCEL_BUTTON_TEXT, callback_data=callback_data[:64])]]
        )
        message = await self._bot.send_message(
            chat_id=chat_id,
            text=escape_html(text),
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return message.message_id

    async def clear_keyboard(self, chat_id: int, message_id: int) -> None:
        """Убирает inline-клавиатуру у сообщения (ошибки игнорируются вызывающим кодом)."""
        await self._bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=None,
        )

    async def create_topic(self, chat_id: int, name: str) -> int | None:
        created = await self._bot.create_forum_topic(chat_id=chat_id, name=name[:128])
        return created.message_thread_id

    async def send_card(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None,
        callback_text: str,
        callback_data: str,
    ) -> int:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=callback_text, callback_data=callback_data[:64])]]
        )
        message = await self._bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return message.message_id

    async def edit_card(self, chat_id: int, message_id: int, text: str) -> None:
        await self._bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode=ParseMode.HTML,
        )

    async def close_card(self, chat_id: int, message_id: int, text: str) -> None:
        """Редактирует карточку закрытого тикета, снимая кнопку возврата диалога."""
        await self._bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )

    async def close_topic(self, chat_id: int, thread_id: int) -> None:
        await self._bot.close_forum_topic(chat_id=chat_id, message_thread_id=thread_id)

    async def answer_callback(self, callback_query_id: str, text: str | None = None) -> None:
        await self._bot.answer_callback_query(callback_query_id=callback_query_id, text=text)
