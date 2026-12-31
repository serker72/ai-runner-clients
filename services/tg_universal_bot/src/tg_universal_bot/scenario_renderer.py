"""Рендерер шагов ``ScenarioEngine`` в Telegram (без импорта aiogram).

Модуль принимает транспортно-нейтральные шаги SDK и превращает их в вызовы
``TelegramGateway``: inline/reply-клавиатуры, кнопка контакта, снятие
reply-клавиатуры. Короткий ``callback_data`` ``sc:<step_seq>:<btn_index>``
гарантированно укладывается в лимит 64 байт и отсекает клики по устаревшим меню.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from ai_runner_client.scenario_engine import (
    AskInputStep,
    EscalateAction,
    InputErrorStep,
    ScenarioStepResult,
    ShowMenuStep,
    ShowMessageStep,
    StartAiChatAction,
)
from tg_universal_bot.formatting import escape_html
from tg_universal_bot.ports import InlineButtonSpec, ReplyButtonSpec, TelegramGateway

logger = logging.getLogger(__name__)

#: Префиксы ``callback_data`` сценарных кнопок и отмены ввода.
SCENARIO_CALLBACK_PREFIX = "sc:"
SCENARIO_CANCEL_PREFIX = "sc_cancel:"

#: Текст inline-кнопки отмены ввода.
INPUT_CANCEL_TEXT = "Отмена"
#: Текст кнопки запроса телефона по умолчанию.
DEFAULT_CONTACT_BUTTON_TEXT = "Отправить номер телефона"
#: Приглашение в AI-чат при переходе без сообщения.
AI_CHAT_INVITATION = "Задайте ваш вопрос, я постараюсь помочь."


def scenario_button_callback_data(step_seq: int, btn_index: int) -> str:
    """Короткий ``callback_data`` кнопки меню (``sc:<step_seq>:<btn_index>``)."""
    return f"{SCENARIO_CALLBACK_PREFIX}{step_seq}:{btn_index}"


def scenario_cancel_callback_data(step_seq: int) -> str:
    """``callback_data`` inline-кнопки отмены ввода."""
    return f"{SCENARIO_CANCEL_PREFIX}{step_seq}"


def parse_scenario_callback(data: str) -> tuple[int, int] | None:
    """Разбирает ``sc:<step_seq>:<btn_index>``; ``None`` — некорректный формат."""
    if not data.startswith(SCENARIO_CALLBACK_PREFIX):
        return None
    parts = data[len(SCENARIO_CALLBACK_PREFIX) :].split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1])


def parse_scenario_cancel(data: str) -> int | None:
    """Разбирает ``sc_cancel:<step_seq>``; ``None`` — некорректный формат."""
    if not data.startswith(SCENARIO_CANCEL_PREFIX):
        return None
    tail = data[len(SCENARIO_CANCEL_PREFIX) :]
    return int(tail) if tail.isdigit() else None


def _chunk_rows[T](items: Sequence[T], columns: int) -> list[list[T]]:
    size = max(1, min(8, columns))
    return [list(items[index : index + size]) for index in range(0, len(items), size)]


def _effective_menu_layout(step: ShowMenuStep) -> str:
    """Фактический layout меню: ``reply`` с ``open_url`` переключается на ``inline``."""
    layout = step.channels.telegram.layout
    if layout == "reply" and any(button.kind == "open_url" for button in step.buttons):
        logger.warning(
            "reply menu contains open_url buttons, switching to inline layout",
            extra={"node_id": step.node_id},
        )
        return "inline"
    return layout


def _step_uses_reply_keyboard(step: object) -> bool:
    if isinstance(step, ShowMenuStep):
        return _effective_menu_layout(step) == "reply"
    if isinstance(step, AskInputStep):
        return step.input_type == "phone" and step.channels.telegram.offer_contact_button
    return False


class TelegramScenarioRenderer:
    """Рендерит ``ScenarioStepResult`` в сообщения Telegram и помнит активные reply-клавиатуры."""

    def __init__(self, gateway: TelegramGateway) -> None:
        self._gateway = gateway
        self._reply_keyboard_chats: set[int] = set()

    def has_reply_keyboard(self, chat_id: int) -> bool:
        """``True``, если у чата сейчас показана reply-клавиатура."""
        return chat_id in self._reply_keyboard_chats

    async def clear_reply_keyboard(self, chat_id: int, *, text: str) -> bool:
        """Снимает активную reply-клавиатуру, отправляя ``text`` с ``ReplyKeyboardRemove``."""
        if chat_id not in self._reply_keyboard_chats:
            return False
        await self._gateway.send_html_with_keyboard(
            chat_id,
            escape_html(text),
            remove_reply_keyboard=True,
        )
        self._reply_keyboard_chats.discard(chat_id)
        return True

    async def render(self, chat_id: int, result: ScenarioStepResult) -> None:
        """Отправляет все шаги результата движка в чат."""
        steps = result.steps
        terminal = result.terminal_action
        for index, step in enumerate(steps):
            is_last = index == len(steps) - 1
            if isinstance(step, ShowMessageStep):
                next_uses_reply = index + 1 < len(steps) and _step_uses_reply_keyboard(steps[index + 1])
                remove = chat_id in self._reply_keyboard_chats and not next_uses_reply
                if not remove and is_last and isinstance(terminal, (StartAiChatAction, EscalateAction)):
                    remove = chat_id in self._reply_keyboard_chats
                if remove:
                    await self._gateway.send_html_with_keyboard(
                        chat_id,
                        escape_html(step.text),
                        remove_reply_keyboard=True,
                    )
                    self._reply_keyboard_chats.discard(chat_id)
                else:
                    await self._gateway.send_html(chat_id, escape_html(step.text))
            elif isinstance(step, ShowMenuStep):
                await self._render_menu(chat_id, step)
            elif isinstance(step, AskInputStep):
                await self._render_input(chat_id, step)
            elif isinstance(step, InputErrorStep):
                await self._gateway.send_html(chat_id, escape_html(step.text))

        if isinstance(terminal, StartAiChatAction):
            if not steps:
                if chat_id in self._reply_keyboard_chats:
                    await self._gateway.send_html_with_keyboard(
                        chat_id,
                        escape_html(AI_CHAT_INVITATION),
                        remove_reply_keyboard=True,
                    )
                    self._reply_keyboard_chats.discard(chat_id)
                else:
                    await self._gateway.send_html(chat_id, escape_html(AI_CHAT_INVITATION))
            elif chat_id in self._reply_keyboard_chats:
                await self._gateway.send_html_with_keyboard(
                    chat_id,
                    escape_html(AI_CHAT_INVITATION),
                    remove_reply_keyboard=True,
                )
                self._reply_keyboard_chats.discard(chat_id)

    async def _render_menu(self, chat_id: int, step: ShowMenuStep) -> None:
        layout = _effective_menu_layout(step)
        columns = step.channels.telegram.columns
        if layout == "reply":
            specs = [ReplyButtonSpec(text=button.text) for button in step.buttons]
            await self._gateway.send_html_with_keyboard(
                chat_id,
                escape_html(step.text),
                reply_rows=_chunk_rows(specs, columns),
            )
            self._reply_keyboard_chats.add(chat_id)
            return

        specs_inline: list[InlineButtonSpec] = []
        for index, button in enumerate(step.buttons):
            if button.kind == "open_url" and button.url:
                if button.open_as == "web_app":
                    specs_inline.append(InlineButtonSpec(text=button.text, web_app_url=button.url))
                else:
                    specs_inline.append(InlineButtonSpec(text=button.text, url=button.url))
            else:
                specs_inline.append(
                    InlineButtonSpec(
                        text=button.text,
                        callback_data=scenario_button_callback_data(step.step_seq, index),
                    )
                )
        await self._gateway.send_html_with_keyboard(
            chat_id,
            escape_html(step.text),
            inline_rows=_chunk_rows(specs_inline, columns),
        )

    async def _render_input(self, chat_id: int, step: AskInputStep) -> None:
        telegram = step.channels.telegram
        if step.input_type == "phone" and telegram.offer_contact_button:
            contact_text = telegram.contact_button_text or DEFAULT_CONTACT_BUTTON_TEXT
            rows: list[list[ReplyButtonSpec]] = [[ReplyButtonSpec(text=contact_text, request_contact=True)]]
            if step.can_cancel:
                rows.append([ReplyButtonSpec(text=INPUT_CANCEL_TEXT)])
            await self._gateway.send_html_with_keyboard(
                chat_id,
                escape_html(step.text),
                reply_rows=rows,
            )
            self._reply_keyboard_chats.add(chat_id)
            return
        if step.can_cancel:
            await self._gateway.send_html_with_keyboard(
                chat_id,
                escape_html(step.text),
                inline_rows=[
                    [
                        InlineButtonSpec(
                            text=INPUT_CANCEL_TEXT,
                            callback_data=scenario_cancel_callback_data(step.step_seq),
                        )
                    ]
                ],
            )
            return
        if chat_id in self._reply_keyboard_chats:
            await self._gateway.send_html_with_keyboard(
                chat_id,
                escape_html(step.text),
                remove_reply_keyboard=True,
            )
            self._reply_keyboard_chats.discard(chat_id)
            return
        await self._gateway.send_html(chat_id, escape_html(step.text))


__all__ = [
    "AI_CHAT_INVITATION",
    "DEFAULT_CONTACT_BUTTON_TEXT",
    "INPUT_CANCEL_TEXT",
    "SCENARIO_CALLBACK_PREFIX",
    "SCENARIO_CANCEL_PREFIX",
    "TelegramScenarioRenderer",
    "parse_scenario_callback",
    "parse_scenario_cancel",
    "scenario_button_callback_data",
    "scenario_cancel_callback_data",
]
