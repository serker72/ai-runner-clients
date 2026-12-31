"""Сериализация кадров WebSocket-виджета (общая для маршрутов и уведомителей)."""

from __future__ import annotations

from typing import Any

from ai_runner_client.scenario_engine import (
    AI_CHAT_INVITATION,
    AskInputStep,
    ScenarioStepResult,
    ShowMenuStep,
    StartAiChatAction,
    build_rendered_buttons,
)
from ai_runner_client.scenarios import CachedAgentScenario, InputNode, MenuNode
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


def _menu_payload(step: ShowMenuStep) -> dict[str, Any]:
    buttons: list[dict[str, Any]] = []
    for button in step.buttons:
        item: dict[str, Any] = {"id": button.id, "text": button.text, "kind": button.kind}
        if button.kind == "open_url" and button.url:
            item["url"] = button.url
            item["target"] = button.target
        buttons.append(item)
    return {
        "step_seq": step.step_seq,
        "layout": step.channels.web.layout,
        "buttons": buttons,
    }


def _input_payload(step: AskInputStep) -> dict[str, Any]:
    return {
        "step_seq": step.step_seq,
        "input_type": step.input_type,
        "required": step.required,
        "can_cancel": step.can_cancel,
    }


def scenario_payload(
    result: ScenarioStepResult,
    *,
    cached: CachedAgentScenario | None,
    has_scenario: bool,
) -> dict[str, Any]:
    """Сериализует результат ``ScenarioEngine`` в структурированный UI-ответ виджета.

    При ``InputErrorStep`` (состояние остаётся на текущем узле) меню/поле ввода
    восстанавливаются по ``cached.scenario``, чтобы фронтенд не терял текущий шаг.
    """
    messages: list[dict[str, str]] = []
    menu: dict[str, Any] | None = None
    input_field: dict[str, Any] | None = None

    for step in result.steps:
        if isinstance(step, ShowMenuStep):
            messages.append({"role": "assistant", "text": step.text})
            menu = _menu_payload(step)
        elif isinstance(step, AskInputStep):
            messages.append({"role": "assistant", "text": step.text})
            input_field = _input_payload(step)
        else:
            messages.append({"role": "assistant", "text": step.text})

    if result.state is not None and cached is not None and (menu is None or input_field is None):
        node = cached.scenario.nodes.get(result.state.current_node_id)
        if menu is None and isinstance(node, MenuNode):
            rendered = build_rendered_buttons(node, "web", result.state.variables)
            web_layout = node.channels.web.layout if node.channels is not None and node.channels.web else "chips"
            menu = {
                "step_seq": result.state.step_seq,
                "layout": web_layout,
                "buttons": [
                    {
                        "id": button.id,
                        "text": button.text,
                        "kind": button.kind,
                        **(
                            {"url": button.url, "target": button.target}
                            if button.kind == "open_url" and button.url
                            else {}
                        ),
                    }
                    for button in rendered
                ],
            }
        if input_field is None and isinstance(node, InputNode):
            input_field = {
                "step_seq": result.state.step_seq,
                "input_type": node.input_type,
                "required": node.required,
                "can_cancel": node.cancel_next is not None,
            }

    mode = "scenario" if result.state is not None else "ai_chat"
    if result.state is None and isinstance(result.terminal_action, StartAiChatAction) and not messages:
        messages.append({"role": "assistant", "text": AI_CHAT_INVITATION})

    return {
        "type": "scenario",
        "mode": mode,
        "messages": messages,
        "menu": menu if result.state is not None else None,
        "input": input_field if result.state is not None else None,
        "has_scenario": has_scenario,
    }


__all__ = [
    "escalation_state_payload",
    "message_payload",
    "notice_payload",
    "scenario_payload",
]
