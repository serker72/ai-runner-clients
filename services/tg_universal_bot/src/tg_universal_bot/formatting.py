"""Форматирование сообщений и карточек тикетов для Telegram."""

from __future__ import annotations

import re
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


def format_operator_message(text: str, *, html_text: str | None = None) -> str:
    """Префикс ответа оператора, пересылаемого пользователю.

    ``html_text`` — уже размеченный HTML из ``Message.html_text`` (сущности
    Telegram); без него текст экранируется как обычный.
    """
    body = html_text if html_text else escape_html(text)
    return f"👩‍💼 <b>Оператор:</b> {body}"


def format_user_message(
    text: str,
    *,
    escalation_id: int | None = None,
    html_text: str | None = None,
) -> str:
    """Префикс сообщения пользователя, пересылаемого в группу операторов.

    При наличии активного тикета в префикс добавляется ``Тикет #<id>``, чтобы
    оператор мог ответить реплаем на любое пересланное сообщение в режиме
    единого чата (без Forum Topics). ``html_text`` — уже размеченный HTML из
    ``Message.html_text``; без него текст экранируется как обычный.
    """
    body = html_text if html_text else escape_html(text)
    if escalation_id is None:
        return f"👤 <b>Пользователь:</b> {body}"
    return f"👤 <b>Пользователь (Тикет #{escalation_id}):</b> {body}"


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
    lines.append(f"Текущий агент: <b>{escape_html(selected)}</b>.")
    lines.append("При необходимости выберите другого агента из списка.")
    return "\n".join(lines)


#: Базовый Markdown из ответа агента -> теги, поддерживаемые Telegram (``parse_mode=HTML``).
_FENCED_CODE_RE = re.compile(r"```[ \t]*(?P<info>[^\n]*?)\n(?P<code>[\s\S]*?)```")
_FENCED_INLINE_RE = re.compile(r"```(?P<code>[^`\n]+)```")
_INLINE_CODE_RE = re.compile(r"`(?P<code>[^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(?P<text>[\s\S]+?)\*\*")
_ITALIC_RE = re.compile(r"\*(?P<text>[^*\n]+)\*")
#: Заглушки для участков, уже сконвертированных в HTML (внутрь них Markdown не применяем).
_PLACEHOLDER_RE = re.compile("\x00(?P<index>\\d+)\x00")


def markdown_to_telegram_html(text: str) -> str:
    """Конвертирует базовый Markdown в теги Telegram HTML.

    Ожидаем уже экранированный текст (``escape_html``): экранирование не
    затрагивает символы Markdown, но исключает попадание HTML из базы знаний
    в чат. Поддерживаются ``**жирный**``, ``*курсив*``, `` `код` `` и
    fenced-блоки ```` ```...``` ````.
    """
    fragments: list[str] = []

    def _stash(fragment: str) -> str:
        fragments.append(fragment)
        return f"\x00{len(fragments) - 1}\x00"

    def _fenced(match: re.Match[str]) -> str:
        return _stash(f"<pre>{match.group('code').strip(chr(10))}</pre>")

    result = _FENCED_CODE_RE.sub(_fenced, text)
    result = _FENCED_INLINE_RE.sub(_fenced, result)
    result = _INLINE_CODE_RE.sub(lambda m: _stash(f"<code>{m.group('code')}</code>"), result)
    result = _BOLD_RE.sub(lambda m: f"<b>{m.group('text')}</b>", result)
    result = _ITALIC_RE.sub(lambda m: f"<i>{m.group('text')}</i>", result)
    return _PLACEHOLDER_RE.sub(lambda m: fragments[int(m.group("index"))], result)


def format_assistant_message(
    *,
    output: str,
    agent_name: str | None = None,
    limit: int = MAX_MESSAGE_LENGTH,
) -> list[str]:
    """Готовит HTML-сообщения ответа ассистента (по одному на сообщение Telegram).

    ``agent_name is None`` — режим ``single``: заголовок не добавляется.
    Иначе имя агента выносится в заголовок ``<b>{agent_name}</b>`` первого
    сообщения. Лимит Telegram считается по тексту *после* разбора сущностей,
    поэтому длина заголовка вычитается из бюджета первого чанка по «чистым»
    символам (без HTML-тегов).
    """
    body = output.strip()
    if not body:
        return []
    if agent_name is None:
        return [markdown_to_telegram_html(escape_html(part)) for part in split_text(body, limit=limit)]

    header = f"<b>{escape_html(agent_name)}</b>\n\n"
    budget = max(limit - len(agent_name) - 2, 1)
    parts = split_text(body, limit=budget)
    return [
        header + markdown_to_telegram_html(escape_html(parts[0])),
        *(markdown_to_telegram_html(escape_html(part)) for part in parts[1:]),
    ]
