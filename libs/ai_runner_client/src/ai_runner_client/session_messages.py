"""Best-effort запись реплик оператора и служебных событий в историю ``ai-runner``.

История диалога в ядре пишется двумя источниками: пайплайном запуска агента
(``user``/``assistant``) и клиентскими сервисами (``operator``/``system``).
Запись через HTTP не должна влиять на доставку: если ``ai-runner`` недоступен
или вернул ошибку, событие только логируется, а пользовательский сценарий
(пересылка ответа оператору, уведомление, закрытие тикета) продолжается.
"""

from __future__ import annotations

import logging
from typing import Protocol

from ai_runner_client.schemas import SessionMessageResponse, SessionMessageRole

logger = logging.getLogger(__name__)

#: Текст служебного события «диалог переведён на оператора».
ESCALATION_EVENT_TEXT = "Диалог переведён на оператора."

#: Тексты служебных событий завершения ожидания оператора по каждой причине.
RELEASE_EVENT_TEXTS: dict[str, str] = {
    "operator": "Диалог завершён оператором и возвращён ассистенту.",
    "user_cancel": "Пользователь отменил ожидание оператора.",
    "timeout": "Ожидание подключения оператора завершено по таймауту; диалог возвращён ассистенту.",
}

#: Текст system-события автозакрытия, когда оператор уже отвечал в тикете.
TIMEOUT_AFTER_REPLY_EVENT_TEXT = "Диалог с оператором завершён по таймауту неактивности; диалог возвращён ассистенту."


def release_event_text(reason: str, *, operator_replied: bool = False) -> str:
    """Текст system-события для причины завершения ожидания оператора."""
    if reason == "timeout" and operator_replied:
        return TIMEOUT_AFTER_REPLY_EVENT_TEXT
    return RELEASE_EVENT_TEXTS.get(reason, f"Ожидание оператора завершено ({reason}).")


def escalation_correlation_id(escalation_id: int | None) -> str | None:
    """``correlation_id`` события эскалации (``None``, если тикет неизвестен)."""
    if escalation_id is None:
        return None
    return f"escalation:{escalation_id}"


class SessionMessageWriter(Protocol):
    """Подмножество ``AiRunnerClient``, используемое рекордером."""

    async def save_session_message(
        self,
        session_id: str,
        role: SessionMessageRole,
        content: str,
        correlation_id: str | None = None,
    ) -> SessionMessageResponse: ...


class SessionMessageRecorder:
    """Пишет ``operator``/``system`` сообщения, глотая ошибки транспорта.

    Возвращает ``True``, если событие принято ядром, и ``False``, если запись
    не удалась (ошибка уже залогирована как ``WARNING``).
    """

    def __init__(self, *, core: SessionMessageWriter, service_code: str | None = None) -> None:
        self._core = core
        self._service_code = service_code

    async def save_user(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool:
        """Сохраняет реплику пользователя, отправленную в обход запуска агента."""
        return await self._save(session_id, "user", content, correlation_id)

    async def save_operator(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool:
        """Сохраняет реплику живого оператора."""
        return await self._save(session_id, "operator", content, correlation_id)

    async def save_system(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool:
        """Сохраняет служебное событие жизненного цикла сессии."""
        return await self._save(session_id, "system", content, correlation_id)

    async def _save(
        self,
        session_id: str,
        role: SessionMessageRole,
        content: str,
        correlation_id: str | None,
    ) -> bool:
        if not content.strip():
            return False
        try:
            await self._core.save_session_message(session_id, role, content, correlation_id)
        except Exception:
            # Best-effort: история не важнее доставки ответа пользователю.
            logger.warning(
                "failed to save session message",
                extra={
                    "service_code": self._service_code,
                    "session_id": session_id,
                    "role": role,
                    "correlation_id": correlation_id,
                },
                exc_info=True,
            )
            return False
        return True


__all__ = [
    "ESCALATION_EVENT_TEXT",
    "RELEASE_EVENT_TEXTS",
    "TIMEOUT_AFTER_REPLY_EVENT_TEXT",
    "SessionMessageRecorder",
    "SessionMessageWriter",
    "escalation_correlation_id",
    "release_event_text",
]
