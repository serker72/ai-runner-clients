"""Канало-независимый движок исполнения YAML-сценариев агента.

Модуль не зависит от ``aiogram``, ``FastAPI`` и БД: он принимает валидированный
сценарий (:class:`~ai_runner_client.scenarios.CachedAgentScenario`) и состояние
выполнения (:class:`ScenarioState`), а возвращает набор шагов рендеринга
(:class:`ScenarioStepResult`), которые конкретный канал превращает в UI.

Правила исполнения:
* пустой/неизвестный узел или несовместимый ``builtin_flow`` не роняют диалог —
  движок мягко деградирует до AI-чата или эскалации;
* подстановка переменных ``{var_name}`` выполняется безопасным regex (не
  ``str.format``), поэтому неизвестные плейсхолдеры и попытки инъекции атрибутов
  остаются текстом;
* ``step_seq`` инкрементируется на каждом переходе и защищает от кликов по
  устаревшим кнопкам.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ai_runner_client.scenarios import (
    BuiltinFlowNode,
    CachedAgentScenario,
    ChannelType,
    InputNode,
    InputType,
    MenuButton,
    MenuNode,
    MessageNode,
    Urgency,
)

logger = logging.getLogger(__name__)

#: Максимальное число последовательных переходов внутри одного вызова (защита от циклов).
MAX_CHAIN_HOPS = 10

#: Приглашение в AI-чат при переходе без текстового сообщения.
AI_CHAT_INVITATION = "Задайте ваш вопрос, я постараюсь помочь."

#: Безопасный шаблон подстановки переменных сценария (``{save_as}``).
_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]{0,63})\}")

#: Понятные тексты ошибок ввода по умолчанию, если узел не задал ``error_text``.
DEFAULT_INPUT_ERRORS: dict[InputType, str] = {
    "text": "Пожалуйста, введите текст.",
    "phone": "Введите корректный номер телефона.",
    "email": "Введите корректный email.",
    "date": "Введите дату в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД.",
    "number": "Введите число.",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_NUMBER_RE = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")
_PHONE_ALLOWED_RE = re.compile(r"^[\d\s()+\-]+$")
_DATE_FORMATS: tuple[str, ...] = ("%Y-%m-%d", "%d.%m.%Y")


class _EngineModel(BaseModel):
    """Базовый класс моделей движка с ``extra="ignore"``."""

    model_config = ConfigDict(extra="ignore")


class ScenarioState(_EngineModel):
    """Состояние выполнения сценария (сериализуется в JSON для БД/Redis)."""

    agent_id: int
    scenario_hash: str
    current_node_id: str
    variables: dict[str, str] = Field(default_factory=dict)
    step_seq: int = 0


class TelegramRenderOptions(_EngineModel):
    """Настройки рендеринга для Telegram (переопределения узла/кнопки)."""

    layout: Literal["inline", "reply"] = "inline"
    columns: int = Field(default=1, ge=1, le=8)
    open_as: Literal["url", "web_app"] = "url"
    offer_contact_button: bool = False
    contact_button_text: str | None = None


class WebRenderOptions(_EngineModel):
    """Настройки рендеринга для веб-виджета (переопределения узла/кнопки)."""

    layout: Literal["chips", "buttons", "list"] = "chips"
    target: Literal["_blank", "_self"] = "_blank"


class RenderChannels(_EngineModel):
    """Канальные настройки рендеринга шага (для обоих каналов сразу)."""

    telegram: TelegramRenderOptions = Field(default_factory=TelegramRenderOptions)
    web: WebRenderOptions = Field(default_factory=WebRenderOptions)


class RenderedButton(_EngineModel):
    """Готовая к рендерингу кнопка меню."""

    id: str
    text: str
    kind: Literal["action", "open_url"] = "action"
    url: str | None = None
    target: Literal["_blank", "_self"] = "_blank"
    open_as: Literal["url", "web_app"] = "url"


class ShowMessageStep(_EngineModel):
    """Показать сообщение без интерактивных элементов."""

    kind: Literal["message"] = "message"
    text: str
    channels: RenderChannels = Field(default_factory=RenderChannels)


class ShowMenuStep(_EngineModel):
    """Показать меню с кнопками."""

    kind: Literal["menu"] = "menu"
    node_id: str
    step_seq: int
    text: str
    buttons: list[RenderedButton]
    channels: RenderChannels = Field(default_factory=RenderChannels)


class AskInputStep(_EngineModel):
    """Запросить у пользователя значение поля."""

    kind: Literal["input"] = "input"
    node_id: str
    step_seq: int
    text: str
    input_type: InputType
    required: bool
    can_cancel: bool
    channels: RenderChannels = Field(default_factory=RenderChannels)


class InputErrorStep(_EngineModel):
    """Ошибка валидации ввода: текущий узел не меняется."""

    kind: Literal["input_error"] = "input_error"
    text: str


RenderStep = Annotated[
    ShowMessageStep | ShowMenuStep | AskInputStep | InputErrorStep,
    Field(discriminator="kind"),
]


class StartAiChatAction(_EngineModel):
    """Терминальное действие: вернуть управление AI-чату."""

    kind: Literal["start_ai_chat"] = "start_ai_chat"
    variables: dict[str, str] = Field(default_factory=dict)


class EscalateAction(_EngineModel):
    """Терминальное действие: перевести диалог на оператора."""

    kind: Literal["escalate"] = "escalate"
    reason: str
    urgency: Urgency = "normal"
    variables: dict[str, str] = Field(default_factory=dict)


TerminalAction = Annotated[
    StartAiChatAction | EscalateAction,
    Field(discriminator="kind"),
]


class ScenarioStepResult(_EngineModel):
    """Результат одного вызова движка: новый state, шаги рендеринга и терминальное действие."""

    state: ScenarioState | None = None
    steps: list[RenderStep] = Field(default_factory=list)
    terminal_action: TerminalAction | None = None


def substitute_variables(text: str, variables: dict[str, str]) -> str:
    """Безопасно подставляет ``{var_name}`` из ``variables``.

    Использует только regex ``\\{([a-z][a-z0-9_]{0,63})\\}``: неизвестные
    плейсхолдеры и попытки вроде ``{0.__class__}`` остаются текстом без ошибок.
    """
    if not text:
        return text

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in variables:
            return variables[name]
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, text)


def button_visible_for_channel(button: MenuButton, channel: ChannelType) -> bool:
    """``True``, если кнопка показывается в данном канале."""
    if button.only_channels is not None and channel not in button.only_channels:
        return False
    return not (button.exclude_channels is not None and channel in button.exclude_channels)


def filter_menu_buttons(node: MenuNode, channel: ChannelType) -> list[MenuButton]:
    """Кнопки узла меню, видимые в указанном канале (порядок сохраняется)."""
    return [button for button in node.buttons if button_visible_for_channel(button, channel)]


def build_rendered_buttons(
    node: MenuNode,
    channel: ChannelType,
    variables: dict[str, str],
) -> list[RenderedButton]:
    """Готовые к рендерингу кнопки узла меню для указанного канала."""
    return [_render_button(button, variables) for button in filter_menu_buttons(node, channel)]


def build_escalation_summary(variables: dict[str, str]) -> str:
    """Человекочитаемая сводка собранных переменных для карточки/причины эскалации."""
    return ", ".join(f"{key}: {value}" for key, value in sorted(variables.items()))


def build_escalation_prompt(action: EscalateAction) -> str:
    """Текст запроса к агенту ``ai-runner`` для инициации эскалации из сценария.

    В ``ai-runner`` пока нет отдельного HTTP-эндпоинта создания эскалации от
    клиента, поэтому движок передаёт причину, срочность и собранные поля в
    штатный ``POST /api/v1/agents/{agent_id}/run`` (см. адаптеры сервисов).
    """
    parts: list[str] = [
        "Требуется перевод диалога на оператора.",
        f"Причина: {action.reason or 'не указана'}.",
        f"Срочность: {action.urgency}.",
    ]
    summary = build_escalation_summary(action.variables)
    if summary:
        parts.append(f"Данные клиента: {summary}.")
    return " ".join(parts)


def _menu_channels(node: MenuNode) -> RenderChannels:
    telegram = node.channels.telegram if node.channels is not None else None
    web = node.channels.web if node.channels is not None else None
    return RenderChannels(
        telegram=TelegramRenderOptions(
            layout=telegram.layout if telegram is not None else "inline",
            columns=telegram.columns if telegram is not None else 1,
        ),
        web=WebRenderOptions(layout=web.layout if web is not None else "chips"),
    )


def _input_channels(node: InputNode) -> RenderChannels:
    telegram = node.channels.telegram if node.channels is not None else None
    web = node.channels.web if node.channels is not None else None
    return RenderChannels(
        telegram=TelegramRenderOptions(
            layout=telegram.layout if telegram is not None else "inline",
            columns=telegram.columns if telegram is not None else 1,
            offer_contact_button=telegram.offer_contact_button if telegram is not None else False,
            contact_button_text=telegram.contact_button_text if telegram is not None else None,
        ),
        web=WebRenderOptions(layout=web.layout if web is not None else "chips"),
    )


def _render_button(button: MenuButton, variables: dict[str, str]) -> RenderedButton:
    telegram = button.channels.telegram if button.channels is not None else None
    web = button.channels.web if button.channels is not None else None
    return RenderedButton(
        id=button.id,
        text=substitute_variables(button.text, variables),
        kind="open_url" if button.action == "open_url" else "action",
        url=str(button.url) if button.url is not None else None,
        target=web.target if web is not None else "_blank",
        open_as=telegram.open_as if telegram is not None else "url",
    )


def _validate_input_value(node: InputNode, raw_value: str) -> tuple[bool, str]:
    """Проверяет и нормализует введённое значение.

    Возвращает ``(ok, normalized_value)``. ``validation_regex`` (если задан)
    проверяется через ``re.fullmatch`` — шаблон должен совпадать со значением
    целиком.
    """
    value = raw_value.strip()
    if not value:
        if node.required:
            return False, ""
        return True, ""

    input_type = node.input_type
    normalized = value

    if input_type == "phone":
        if not _PHONE_ALLOWED_RE.fullmatch(value):
            return False, ""
        digits = re.sub(r"\D", "", value)
        if not 10 <= len(digits) <= 15:
            return False, ""
        if len(digits) == 11 and digits.startswith("8"):
            normalized = f"+7{digits[1:]}"
        elif (len(digits) == 11 and digits.startswith("7")) or value.startswith("+"):
            normalized = f"+{digits}"
        else:
            normalized = digits
    elif input_type == "email":
        if not _EMAIL_RE.fullmatch(value):
            return False, ""
        normalized = value
    elif input_type == "date":
        parsed: datetime | None = None
        for fmt in _DATE_FORMATS:
            try:
                parsed = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            return False, ""
        normalized = parsed.date().isoformat()
    elif input_type == "number":
        if not _NUMBER_RE.fullmatch(value):
            return False, ""
        try:
            float(value.replace(",", "."))
        except ValueError:
            return False, ""
        normalized = value.replace(",", ".")
    else:  # text
        normalized = value

    if node.validation_regex is not None and re.fullmatch(node.validation_regex, normalized) is None:
        return False, ""

    return True, normalized


class ScenarioEngine:
    """Детерминированный исполнитель графа сценария без побочных эффектов.

    Экземпляр не хранит состояние между вызовами: всё состояние передаётся
    явно через :class:`ScenarioState`, что позволяет хранить его в БД/Redis и
    переживать перезапуски сервисов.
    """

    def start(
        self,
        cached: CachedAgentScenario,
        *,
        channel: ChannelType,
        supported_flows: set[str] | None = None,
    ) -> ScenarioStepResult:
        """Запускает сценарий с ``entry``-узла."""
        scenario = cached.scenario
        entry = scenario.entry
        if entry not in scenario.nodes:
            logger.warning(
                "scenario entry node is missing, falling back to ai chat",
                extra={"agent_id": cached.agent_id, "node_id": entry},
            )
            return ScenarioStepResult(
                state=None,
                steps=[],
                terminal_action=StartAiChatAction(),
            )
        state = ScenarioState(
            agent_id=cached.agent_id,
            scenario_hash=cached.content_hash,
            current_node_id=entry,
            variables={},
            step_seq=0,
        )
        return self._run_node(cached, state, channel=channel, supported_flows=supported_flows or set(), steps=[])

    def on_button_click(
        self,
        cached: CachedAgentScenario,
        state: ScenarioState,
        button_id: str,
        *,
        channel: ChannelType,
        supported_flows: set[str] | None = None,
    ) -> ScenarioStepResult:
        """Обрабатывает клик по кнопке меню (или выбор пункта reply-меню)."""
        current = self._prepare_state(cached, state)
        if current is None:
            return self.start(cached, channel=channel, supported_flows=supported_flows)

        node = cached.scenario.nodes[current.current_node_id]
        if not isinstance(node, MenuNode):
            logger.warning(
                "button click for non-menu node ignored",
                extra={"agent_id": cached.agent_id, "node_id": current.current_node_id},
            )
            return ScenarioStepResult(state=current, steps=[])

        visible = filter_menu_buttons(node, channel)
        button = next((item for item in visible if item.id == button_id), None)
        if button is None:
            logger.warning(
                "button not found in current menu node",
                extra={"agent_id": cached.agent_id, "node_id": current.current_node_id, "button_id": button_id},
            )
            return ScenarioStepResult(state=current, steps=[])

        variables = dict(current.variables)
        if button.next is not None:
            current.current_node_id = button.next
            return self._run_node(
                cached,
                current,
                channel=channel,
                supported_flows=supported_flows or set(),
                steps=[],
            )

        action = button.action
        if action == "open_url":
            # URL-кнопки обрабатываются клиентом; сюда клик попадать не должен.
            return ScenarioStepResult(state=current, steps=[])
        if action == "escalate":
            reason = substitute_variables(button.reason or "", variables)
            return ScenarioStepResult(
                state=None,
                steps=[],
                terminal_action=EscalateAction(
                    reason=reason,
                    urgency=button.urgency or "normal",
                    variables=variables,
                ),
            )
        # ``start_ai_chat`` либо отсутствие действия — возврат в AI-чат.
        return ScenarioStepResult(
            state=None,
            steps=[],
            terminal_action=StartAiChatAction(variables=variables),
        )

    def on_input(
        self,
        cached: CachedAgentScenario,
        state: ScenarioState,
        value: str,
        *,
        channel: ChannelType,
        supported_flows: set[str] | None = None,
    ) -> ScenarioStepResult:
        """Обрабатывает введённое пользователем значение для узла ``input``."""
        current = self._prepare_state(cached, state)
        if current is None:
            return self.start(cached, channel=channel, supported_flows=supported_flows)

        node = cached.scenario.nodes[current.current_node_id]
        if not isinstance(node, InputNode):
            logger.warning(
                "input received for non-input node ignored",
                extra={"agent_id": cached.agent_id, "node_id": current.current_node_id},
            )
            return ScenarioStepResult(state=current, steps=[])

        ok, normalized = _validate_input_value(node, value)
        if not ok:
            error_text = node.error_text or DEFAULT_INPUT_ERRORS[node.input_type]
            return ScenarioStepResult(
                state=current,
                steps=[InputErrorStep(text=error_text)],
            )

        if normalized:
            current.variables[node.save_as] = normalized
        current.current_node_id = node.next
        return self._run_node(
            cached,
            current,
            channel=channel,
            supported_flows=supported_flows or set(),
            steps=[],
        )

    def on_cancel(
        self,
        cached: CachedAgentScenario,
        state: ScenarioState,
        *,
        channel: ChannelType,
        supported_flows: set[str] | None = None,
    ) -> ScenarioStepResult:
        """Отменяет ввод: переходит в ``cancel_next`` либо игнорирует отмену."""
        current = self._prepare_state(cached, state)
        if current is None:
            return self.start(cached, channel=channel, supported_flows=supported_flows)

        node = cached.scenario.nodes[current.current_node_id]
        if not isinstance(node, InputNode):
            return ScenarioStepResult(state=current, steps=[])
        if node.cancel_next is None:
            return ScenarioStepResult(state=current, steps=[])
        current.current_node_id = node.cancel_next
        return self._run_node(
            cached,
            current,
            channel=channel,
            supported_flows=supported_flows or set(),
            steps=[],
        )

    @staticmethod
    def _prepare_state(
        cached: CachedAgentScenario,
        state: ScenarioState,
    ) -> ScenarioState | None:
        """Копирует состояние и проверяет актуальность узла после hot-reload.

        Если ``current_node_id`` исчез из обновлённого сценария, возвращает
        ``None`` — вызывающий метод перезапускает сценарий с ``entry``.
        """
        if state.current_node_id not in cached.scenario.nodes:
            logger.warning(
                "scenario node disappeared after hot-reload, restarting from entry",
                extra={
                    "agent_id": cached.agent_id,
                    "node_id": state.current_node_id,
                    "scenario_hash": cached.content_hash,
                },
            )
            return None
        current = state.model_copy(deep=True)
        current.scenario_hash = cached.content_hash
        current.agent_id = cached.agent_id
        return current

    def _run_node(
        self,
        cached: CachedAgentScenario,
        state: ScenarioState,
        *,
        channel: ChannelType,
        supported_flows: set[str],
        steps: list[RenderStep],
    ) -> ScenarioStepResult:
        """Исполняет узлы, начиная с ``state.current_node_id``, до интерактивного/терминального."""
        hops = 0
        node_id = state.current_node_id
        while True:
            if hops >= MAX_CHAIN_HOPS:
                logger.warning(
                    "scenario message chain exceeded max hops, falling back to ai chat",
                    extra={"agent_id": cached.agent_id, "node_id": node_id, "max_hops": MAX_CHAIN_HOPS},
                )
                return ScenarioStepResult(
                    state=None,
                    steps=steps,
                    terminal_action=StartAiChatAction(variables=dict(state.variables)),
                )
            hops += 1

            node = cached.scenario.nodes.get(node_id)
            if node is None:
                logger.warning(
                    "scenario node is missing during transition, falling back to ai chat",
                    extra={"agent_id": cached.agent_id, "node_id": node_id},
                )
                return ScenarioStepResult(
                    state=None,
                    steps=steps,
                    terminal_action=StartAiChatAction(variables=dict(state.variables)),
                )

            state.step_seq += 1
            state.current_node_id = node_id
            variables = state.variables

            if isinstance(node, MessageNode):
                steps.append(
                    ShowMessageStep(
                        text=substitute_variables(node.text, variables),
                        channels=RenderChannels(),
                    )
                )
                if node.action == "escalate":
                    reason = substitute_variables(node.reason or "", variables)
                    return ScenarioStepResult(
                        state=None,
                        steps=steps,
                        terminal_action=EscalateAction(
                            reason=reason,
                            urgency=node.urgency or "normal",
                            variables=dict(variables),
                        ),
                    )
                if node.action == "start_ai_chat":
                    return ScenarioStepResult(
                        state=None,
                        steps=steps,
                        terminal_action=StartAiChatAction(variables=dict(variables)),
                    )
                if node.next is not None:
                    node_id = node.next
                    continue
                # Тупик (``action == "none"`` без ``next``): не застреваем в сценарии.
                return ScenarioStepResult(
                    state=None,
                    steps=steps,
                    terminal_action=StartAiChatAction(variables=dict(variables)),
                )

            if isinstance(node, MenuNode):
                visible = filter_menu_buttons(node, channel)
                if not visible:
                    logger.warning(
                        "menu node has no visible buttons for channel, falling back to ai chat",
                        extra={"agent_id": cached.agent_id, "node_id": node_id, "channel": channel},
                    )
                    return ScenarioStepResult(
                        state=None,
                        steps=steps,
                        terminal_action=StartAiChatAction(variables=dict(variables)),
                    )
                steps.append(
                    ShowMenuStep(
                        node_id=node_id,
                        step_seq=state.step_seq,
                        text=substitute_variables(node.text, variables),
                        buttons=build_rendered_buttons(node, channel, variables),
                        channels=_menu_channels(node),
                    )
                )
                return ScenarioStepResult(state=state, steps=steps)

            if isinstance(node, InputNode):
                steps.append(
                    AskInputStep(
                        node_id=node_id,
                        step_seq=state.step_seq,
                        text=substitute_variables(node.text, variables),
                        input_type=node.input_type,
                        required=node.required,
                        can_cancel=node.cancel_next is not None,
                        channels=_input_channels(node),
                    )
                )
                return ScenarioStepResult(state=state, steps=steps)

            # ``BuiltinFlowNode``: на этом этапе встроенные потоки не реализованы.
            assert isinstance(node, BuiltinFlowNode)
            if node.flow not in supported_flows:
                logger.warning(
                    "builtin flow is not supported by channel, applying fallback",
                    extra={
                        "agent_id": cached.agent_id,
                        "node_id": node_id,
                        "flow": node.flow,
                        "fallback": node.unsupported_fallback,
                    },
                )
            else:
                logger.warning(
                    "builtin flow execution is not implemented, applying fallback",
                    extra={"agent_id": cached.agent_id, "node_id": node_id, "flow": node.flow},
                )
            fallback = node.unsupported_fallback
            if fallback == "escalate":
                return ScenarioStepResult(
                    state=None,
                    steps=steps,
                    terminal_action=EscalateAction(
                        reason="Требуется встроенный сценарий, недоступный в этом канале.",
                        urgency="normal",
                        variables=dict(variables),
                    ),
                )
            if fallback == "skip":
                node_id = node.on_cancel
                continue
            return ScenarioStepResult(
                state=None,
                steps=steps,
                terminal_action=StartAiChatAction(variables=dict(variables)),
            )


__all__ = [
    "AI_CHAT_INVITATION",
    "DEFAULT_INPUT_ERRORS",
    "MAX_CHAIN_HOPS",
    "AskInputStep",
    "EscalateAction",
    "InputErrorStep",
    "RenderChannels",
    "RenderStep",
    "RenderedButton",
    "ScenarioEngine",
    "ScenarioState",
    "ScenarioStepResult",
    "ShowMenuStep",
    "ShowMessageStep",
    "StartAiChatAction",
    "TelegramRenderOptions",
    "TerminalAction",
    "WebRenderOptions",
    "build_escalation_prompt",
    "build_escalation_summary",
    "build_rendered_buttons",
    "button_visible_for_channel",
    "filter_menu_buttons",
    "substitute_variables",
]
