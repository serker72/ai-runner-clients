"""Сериализация кадров WebSocket-виджета (общая для маршрутов и уведомителей)."""

from __future__ import annotations

from typing import Any

from web_chat_widget.repository import MessageSnapshot


def message_payload(message: MessageSnapshot) -> dict[str, Any]:
    """Сериализует сообщение диалога для WebSocket-клиента."""
    return {
        "type": "message",
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "created_at": message.created_at.isoformat(),
    }


def notice_payload(content: str, *, level: str = "info") -> dict[str, Any]:
    """Служебное сообщение, которое не сохраняется в историю."""
    return {"type": "notice", "level": level, "content": content}


def escalation_state_payload(is_escalated: bool) -> dict[str, Any]:
    """Состояние ожидания оператора: виджет показывает или скрывает плашку отмены."""
    return {"type": "escalation_state", "is_escalated": is_escalated}


__all__ = ["escalation_state_payload", "message_payload", "notice_payload"]
