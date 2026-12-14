"""Реализация ``TelegramGateway`` поверх aiogram Bot API."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from aiogram import Bot
from aiogram.enums import ChatAction, ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from tg_universal_bot.bot_config import AgentOption
from tg_universal_bot.formatting import escape_html, split_text

logger = logging.getLogger(__name__)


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

    async def send_typing(self, chat_id: int) -> None:
        await self._bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    async def send_agent_choice(
        self,
        chat_id: int,
        agents: Sequence[AgentOption],
        *,
        text: str,
        thread_id: int | None = None,
    ) -> int:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=option.title, callback_data=f"agent:{option.agent_name}")]
                for option in agents
            ]
        )
        message = await self._bot.send_message(
            chat_id=chat_id,
            text=escape_html(text),
            message_thread_id=thread_id,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return message.message_id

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

    async def close_topic(self, chat_id: int, thread_id: int) -> None:
        await self._bot.close_forum_topic(chat_id=chat_id, message_thread_id=thread_id)

    async def answer_callback(self, callback_query_id: str, text: str) -> None:
        await self._bot.answer_callback_query(callback_query_id=callback_query_id, text=text)
