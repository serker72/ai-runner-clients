"""Форматирование сообщений и карточек тикетов для Telegram."""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from ai_runner_client.schemas import EscalationEvent
from tg_universal_bot.bot_config import AgentOption

MAX_MESSAGE_LENGTH = 4096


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


def _display_name(name: str) -> str:
    return escape_html(name) if name else "пользователь"


def format_topic_name(event: EscalationEvent, *, user_name: str) -> str:
    """Имя Forum Topic: ``✈️ [TG] 🔴 #<id> [<urgency>] <имя>``."""
    title = f"✈️ [TG] 🔴 #{event.escalation_id} [{event.urgency}] {user_name}".strip()
    return title[:128]


def format_escalation_card(event: EscalationEvent, *, user_name: str, username: str | None = None) -> str:
    """Карточка тикета для супергруппы операторов."""
    lines = [
        f"<b>Тикет #{event.escalation_id}</b>",
        f"Агент: {escape_html(event.agent_name)}",
        f"Срочность: {escape_html(event.urgency)}",
        f"Причина: {escape_html(event.reason)}",
    ]
    if event.summary:
        lines.append(f"Кратко: {_display_name(event.summary)}")
    contact = f"Пользователь: {_display_name(user_name)}"
    if username:
        contact += f" (@{escape_html(username)})"
    lines.append(contact)
    lines.append(f"Сессия: <code>{escape_html(event.session_id)}</code>")
    return "\n".join(lines)


def format_release_card(escalation_id: int | None) -> str:
    """Обновлённая карточка после возврата диалога боту."""
    marker = f"#{escalation_id}" if escalation_id is not None else ""
    return f"🟢 <b>Тикет {marker} закрыт</b>\nДиалог возвращён виртуальному ассистенту.".strip()


#: Сервисное сообщение в Forum Topic при закрытии тикета системой.
SYSTEM_TOPIC_NOTICES: dict[str, str] = {
    "user_cancel": "⚪ Клиент отменил вызов оператора и вернулся к ассистенту",
    "timeout": "⏱ Обращение закрыто по таймауту неактивности",
    "operator": "🟢 Диалог возвращён виртуальному ассистенту",
}

#: Заголовок карточки тикета, закрытого системой (единый чат, без топиков).
SYSTEM_CLOSE_HEADLINES: dict[str, str] = {
    "user_cancel": "⚪ <b>Тикет закрыт: клиент отменил вызов</b>",
    "timeout": "⏱ <b>Тикет закрыт по таймауту</b>",
    "operator": "🟢 <b>Тикет закрыт</b>",
}

#: Пояснение под заголовком закрытой системой карточки.
SYSTEM_CLOSE_DETAILS: dict[str, str] = {
    "user_cancel": "Клиент отменил вызов оператора и вернулся к ассистенту.",
    "timeout": "Обращение закрыто по таймауту неактивности.",
    "operator": "Диалог возвращён виртуальному ассистенту.",
}


def format_system_closed_card(reason: str) -> str:
    """Карточка тикета, закрытого системой (отмена клиентом или таймаут)."""
    headline = SYSTEM_CLOSE_HEADLINES.get(reason, SYSTEM_CLOSE_HEADLINES["operator"])
    detail = SYSTEM_CLOSE_DETAILS.get(reason, SYSTEM_CLOSE_DETAILS["operator"])
    return f"{headline}\n{detail}"


def format_system_close_notice(reason: str) -> str:
    """Сервисное сообщение в топик операторов о закрытии обращения системой."""
    return SYSTEM_TOPIC_NOTICES.get(reason, SYSTEM_TOPIC_NOTICES["operator"])


def format_operator_message(text: str) -> str:
    """Префикс ответа оператора, пересылаемого пользователю."""
    return f"👩‍💼 <b>Оператор:</b> {escape_html(text)}"


def format_user_message(text: str) -> str:
    """Префикс сообщения пользователя, пересылаемого в группу операторов."""
    return f"👤 <b>Пользователь:</b> {escape_html(text)}"


def format_agent_menu_text(*, welcome_message: str, agents: Sequence[AgentOption], selected: str) -> str:
    """HTML-текст меню выбора агента в режиме ``multi``.

    Если хотя бы у одного агента заполнено описание, добавляет список
    ``• <b>title</b> — description`` (все части экранируются под HTML).
    """
    lines: list[str] = [escape_html(welcome_message), ""]
    described = [agent for agent in agents if agent.description and agent.description.strip()]
    if described:
        for agent in described:
            description = escape_html(agent.description.strip())
            lines.append(f"• <b>{escape_html(agent.title)}</b> — {description}")
        lines.append("")
    lines.append(f"Текущий агент: {escape_html(selected)}. Выберите другого:")
    return "\n".join(lines)
