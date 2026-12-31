"""Общие хелперы хендлеров: отправка HTML с безопасным fallback на текст."""

from __future__ import annotations

import logging

from aiogram.exceptions import TelegramBadRequest

from tg_universal_bot.ports import TelegramGateway

logger = logging.getLogger(__name__)

#: Признаки ошибки разметки/валидации HTML, при которых есть смысл повторить отправку текстом.
_HTML_FALLBACK_MARKERS: tuple[str, ...] = (
    "can't parse entities",
    "can't parse",
    "unsupported start tag",
    "unexpected end tag",
    "entity",
    "message is too long",
)


def _is_html_fallback_error(exc: Exception) -> bool:
    """Ошибка связана именно с разметкой HTML, а не с доставкой/правами/сетью."""
    if not isinstance(exc, TelegramBadRequest):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _HTML_FALLBACK_MARKERS)


async def send_html_with_fallback(
    gateway: TelegramGateway,
    chat_id: int,
    *,
    html_message: str,
    plain_message: str,
    thread_id: int | None = None,
    log_context: dict[str, object] | None = None,
) -> int:
    """Отправляет HTML-сообщение; при ошибке разметки повторяет отправку экранированным текстом.

    Повтор не выполняется, если сообщения совпадают (``html_text`` не передавался)
    или ошибка не относится к разметке (сеть, таймаут, права, блокировка бота):
    в этих случаях исключение пробрасывается вызывающему коду.
    """
    try:
        return await gateway.send_html(chat_id, html_message, thread_id=thread_id)
    except Exception as exc:
        if html_message == plain_message or not _is_html_fallback_error(exc):
            raise
        logger.warning(
            "failed to send formatted html message, retrying with plain escaped text",
            extra={**(log_context or {}), "error": str(exc)},
        )
        return await gateway.send_html(chat_id, plain_message, thread_id=thread_id)
