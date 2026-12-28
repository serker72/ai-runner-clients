"""Форматирование тем, карточек тикетов и сообщений веб-виджета для Telegram."""

from __future__ import annotations

from html import escape
from typing import Any

from ai_runner_client.schemas import EscalationEvent

MAX_MESSAGE_LENGTH = 4096
MAX_TOPIC_NAME_LENGTH = 128


def escape_html(text: str) -> str:
    """Экранирует пользовательский текст для ``parse_mode=HTML``."""
    return escape(text, quote=False)


def split_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Разбивает текст на части не длиннее ``limit`` символов.

    Сначала режем по переводам строк, затем по пробелам; слишком длинные
    «слова» (URL без пробелов) режутся жёстко.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    remaining = text.strip()
    if not remaining:
        return []
    parts: list[str] = []
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut <= 0:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        parts.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        parts.append(remaining)
    return [part for part in parts if part]


def visitor_identity(event: EscalationEvent) -> tuple[str, str | None]:
    """Возвращает отображаемое имя посетителя и ``username`` (если передан)."""
    context: dict[str, Any] = event.client_context or {}
    full_name = str(context.get("full_name") or context.get("visitor_name") or "").strip()
    username = context.get("username")
    name = full_name or (f"@{username}" if username else f"user {event.session_id}")
    return name, str(username) if username else None


def page_url(event: EscalationEvent) -> str | None:
    """URL страницы сайта, с которой пришла эскалация."""
    context: dict[str, Any] = event.client_context or {}
    url = str(context.get("page_url") or "").strip()
    return url or None


def format_topic_name(event: EscalationEvent, *, visitor_name: str) -> str:
    """Имя Forum Topic: ``🌐 [Web] 🔴 #<id> [<urgency>] <имя>``."""
    title = f"🌐 [Web] 🔴 #{event.escalation_id} [{event.urgency}] {visitor_name}".strip()
    return title[:MAX_TOPIC_NAME_LENGTH]


def format_ticket_card(event: EscalationEvent, *, visitor_name: str, page_url: str | None = None) -> str:
    """Карточка тикета для супергруппы операторов."""
    lines = [f"<b>Тикет #{event.escalation_id}</b>"]
    if page_url:
        lines.append(f"Страница: {escape_html(page_url)}")
    lines.extend(
        [
            f"Агент: {escape_html(event.agent_name)}",
            f"Срочность: {escape_html(event.urgency)}",
            f"Причина: {escape_html(event.reason)}",
        ]
    )
    if event.summary:
        lines.append(f"Кратко: {escape_html(event.summary)}")
    lines.append(f"Посетитель: {escape_html(visitor_name)}")
    lines.append(f"Сессия: <code>{escape_html(event.session_id)}</code>")
    return "\n".join(lines)


def format_release_card(escalation_id: int | None) -> str:
    """Обновлённая карточка после возврата диалога ассистенту."""
    marker = f"#{escalation_id}" if escalation_id is not None else ""
    return f"🟢 <b>Тикет {marker} закрыт</b>\nДиалог возвращён виртуальному ассистенту.".strip()


#: Заголовок карточки при закрытии тикета по инициативе системы.
SYSTEM_CLOSE_HEADLINES: dict[str, str] = {
    "user_cancel": "⚪ <b>Тикет закрыт (отменён клиентом)</b>",
    "timeout": "⏱ <b>Тикет закрыт по таймауту</b>",
    "operator": "🟢 <b>Тикет закрыт</b>",
}

#: Пояснение под заголовком закрытой системой карточки.
SYSTEM_CLOSE_DETAILS: dict[str, str] = {
    "user_cancel": "Клиент отменил вызов оператора и вернулся к ассистенту.",
    "timeout": "Обращение закрыто по таймауту неактивности.",
    "operator": "Диалог возвращён виртуальному ассистенту.",
}

#: Сервисное сообщение в Forum Topic при закрытии тикета системой.
SYSTEM_TOPIC_NOTICES: dict[str, str] = {
    "user_cancel": "⚪ Клиент отменил вызов оператора и вернулся к ассистенту",
    "timeout": "⏱ Обращение закрыто по таймауту неактивности",
    "operator": "🟢 Диалог возвращён виртуальному ассистенту",
}


def format_system_closed_card(reason: str, escalation_id: int | None = None) -> str:
    """Карточка тикета, закрытого системой (отмена клиентом или таймаут)."""
    if reason == "timeout" and escalation_id is not None:
        return (
            f"⏱ <b>Тикет #{escalation_id} закрыт по таймауту</b>\n"
            f"Тикет #{escalation_id} автоматически закрыт по таймауту; диалог возвращён боту."
        )
    headline = SYSTEM_CLOSE_HEADLINES.get(reason, SYSTEM_CLOSE_HEADLINES["operator"])
    detail = SYSTEM_CLOSE_DETAILS.get(reason, SYSTEM_CLOSE_DETAILS["operator"])
    return f"{headline}\n{detail}"


def format_system_close_notice(reason: str, escalation_id: int | None = None) -> str:
    """Сервисное сообщение в топик операторов о закрытии обращения системой."""
    if reason == "timeout" and escalation_id is not None:
        return f"⏱ Тикет #{escalation_id} автоматически закрыт по таймауту; диалог возвращён боту."
    return SYSTEM_TOPIC_NOTICES.get(reason, SYSTEM_TOPIC_NOTICES["operator"])


def format_visitor_message(text: str, *, sender_name: str) -> str:
    """Сообщение посетителя сайта, пересылаемое оператору в тред."""
    return f"👤 <b>{escape_html(sender_name)}:</b> {escape_html(text)}"


def format_operator_message(text: str) -> str:
    """Префикс ответа оператора, пересылаемого посетителю сайта."""
    return f"👩‍💼 <b>Оператор:</b> {escape_html(text)}"
