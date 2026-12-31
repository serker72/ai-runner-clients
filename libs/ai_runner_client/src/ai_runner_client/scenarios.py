"""Pydantic-модели сценариев агентов и событий ``agent.scenario_updated``.

Схемы повторяют каноническую схему ``ai-runners`` (``scenarios/schema.py``), но
клиентская валидация толерантна к неизвестным полям и будущим каналам: блоки
``channels`` (и сами узлы) используют ``extra="ignore"``, чтобы добавление
``channels.max`` на сервере не ломало уже развёрнутых клиентов.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, StringConstraints, field_validator

ChannelType = Literal["telegram", "web"]
ButtonAction = Literal["start_ai_chat", "open_url", "escalate"]
MessageAction = Literal["none", "start_ai_chat", "escalate"]
InputType = Literal["text", "phone", "email", "date", "number"]
BuiltinFlowName = Literal["yclients_booking", "yclients_manage_bookings"]
Urgency = Literal["low", "normal", "high", "critical"]

NonEmptyStr = Annotated[str, StringConstraints(min_length=1)]
NodeId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
ButtonId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
SaveAs = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class _ScenarioModel(BaseModel):
    """Базовый класс клиентских схем сценария: неизвестные поля игнорируются."""

    model_config = ConfigDict(extra="ignore")


class TelegramLayoutChannels(_ScenarioModel):
    """Канальные переопределения Telegram для узлов с кнопками/сообщениями."""

    layout: Literal["inline", "reply"] = "inline"
    columns: int = Field(default=1, ge=1, le=8)


class WebLayoutChannels(_ScenarioModel):
    """Канальные переопределения веб-канала для узлов с кнопками/сообщениями."""

    layout: Literal["chips", "buttons", "list"] = "chips"


class MenuChannelOverrides(_ScenarioModel):
    """Канальные переопределения узла ``menu``."""

    telegram: TelegramLayoutChannels | None = None
    web: WebLayoutChannels | None = None


class MessageChannelOverrides(_ScenarioModel):
    """Канальные переопределения узла ``message``."""

    telegram: TelegramLayoutChannels | None = None
    web: WebLayoutChannels | None = None


class TelegramInputChannels(_ScenarioModel):
    """Канальные переопределения Telegram для узла ``input``."""

    layout: Literal["inline", "reply"] = "inline"
    columns: int = Field(default=1, ge=1, le=8)
    offer_contact_button: bool = False
    contact_button_text: str | None = None


class InputChannelOverrides(_ScenarioModel):
    """Канальные переопределения узла ``input``."""

    telegram: TelegramInputChannels | None = None
    web: WebLayoutChannels | None = None


class TelegramButtonChannels(_ScenarioModel):
    """Канальные переопределения Telegram для кнопки ``menu``."""

    layout: Literal["inline", "reply"] = "inline"
    columns: int = Field(default=1, ge=1, le=8)
    open_as: Literal["url", "web_app"] = "url"


class WebButtonChannels(_ScenarioModel):
    """Канальные переопределения веб-канала для кнопки ``menu``."""

    layout: Literal["chips", "buttons", "list"] = "chips"
    target: Literal["_blank", "_self"] = "_blank"


class ButtonChannelOverrides(_ScenarioModel):
    """Канальные переопределения кнопки ``menu``."""

    telegram: TelegramButtonChannels | None = None
    web: WebButtonChannels | None = None


class MenuButton(_ScenarioModel):
    """Кнопка узла ``menu``: переход по ``next`` либо действие ``action``."""

    id: ButtonId
    text: NonEmptyStr
    next: str | None = None
    action: ButtonAction | None = None
    url: AnyHttpUrl | None = None
    urgency: Urgency | None = None
    reason: str | None = None
    only_channels: list[ChannelType] | None = None
    exclude_channels: list[ChannelType] | None = None
    channels: ButtonChannelOverrides | None = None


class MenuNode(_ScenarioModel):
    """Узел меню: текст и набор кнопок."""

    type: Literal["menu"]
    text: NonEmptyStr
    buttons: list[MenuButton] = Field(min_length=1)
    channels: MenuChannelOverrides | None = None


class InputNode(_ScenarioModel):
    """Узел ввода значения с сохранением в переменную сценария."""

    type: Literal["input"]
    text: NonEmptyStr
    input_type: InputType = "text"
    save_as: SaveAs
    required: bool = True
    validation_regex: str | None = None
    error_text: str | None = None
    next: str
    cancel_next: str | None = None
    channels: InputChannelOverrides | None = None

    @field_validator("validation_regex")
    @classmethod
    def _validation_regex_compiles(cls, value: str | None) -> str | None:
        """Отклонить регулярное выражение, которое не компилируется."""
        if value is None:
            return value
        try:
            re.compile(value)
        except re.error as exc:
            msg = f"некорректное регулярное выражение: {exc}"
            raise ValueError(msg) from exc
        return value


class MessageNode(_ScenarioModel):
    """Узел сообщения: переход ``next`` либо терминальное действие ``action``."""

    type: Literal["message"]
    text: NonEmptyStr
    next: str | None = None
    action: MessageAction = "none"
    urgency: Urgency | None = None
    reason: str | None = None
    channels: MessageChannelOverrides | None = None


class BuiltinFlowNode(_ScenarioModel):
    """Узел встроенного доменного сценария (например, онлайн-запись YCLIENTS)."""

    type: Literal["builtin_flow"]
    flow: BuiltinFlowName
    params: dict[str, Any] = Field(default_factory=dict)
    on_complete: str
    on_cancel: str
    on_error: str | None = None
    unsupported_fallback: Literal["start_ai_chat", "escalate", "skip"] = "start_ai_chat"


ScenarioNode = Annotated[
    MenuNode | InputNode | MessageNode | BuiltinFlowNode,
    Field(discriminator="type"),
]


class AgentScenarioDefinition(_ScenarioModel):
    """Корневая модель каналоненезависимого сценария агента."""

    version: Literal[1] = 1
    entry: str
    nodes: dict[NodeId, ScenarioNode] = Field(min_length=1)


class AgentScenarioResponse(BaseModel):
    """Ответ ``GET /api/v1/agents/{agent_id}/scenario``."""

    model_config = ConfigDict(extra="ignore")

    agent_id: int
    schema_version: int
    content_hash: str
    updated_at: datetime
    scenario: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CachedAgentScenario:
    """Валидированная запись сценария в памяти клиентского сервиса."""

    agent_id: int
    schema_version: int
    content_hash: str
    updated_at: datetime
    scenario: AgentScenarioDefinition


@dataclass(frozen=True, slots=True)
class ScenarioFetchResult:
    """Результат ``AiRunnerClient.get_agent_scenario``."""

    status: Literal["ok", "not_modified", "not_found"]
    data: AgentScenarioResponse | None = None


class AgentScenarioUpdatedEvent(BaseModel):
    """Событие ``agent.scenario_updated`` из RabbitMQ (exchange конфигов клиентов)."""

    model_config = ConfigDict(extra="ignore")

    event: Literal["agent.scenario_updated"]
    agent_id: int
    is_active: bool
    content_hash: str | None = None
    updated_at: datetime


__all__ = [
    "AgentScenarioDefinition",
    "AgentScenarioResponse",
    "AgentScenarioUpdatedEvent",
    "BuiltinFlowName",
    "BuiltinFlowNode",
    "ButtonAction",
    "ButtonChannelOverrides",
    "CachedAgentScenario",
    "ChannelType",
    "InputChannelOverrides",
    "InputNode",
    "InputType",
    "MenuButton",
    "MenuChannelOverrides",
    "MenuNode",
    "MessageAction",
    "MessageChannelOverrides",
    "MessageNode",
    "ScenarioFetchResult",
    "ScenarioNode",
    "TelegramButtonChannels",
    "TelegramInputChannels",
    "TelegramLayoutChannels",
    "Urgency",
    "WebButtonChannels",
    "WebLayoutChannels",
]
