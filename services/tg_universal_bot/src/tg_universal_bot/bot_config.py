"""Бизнес-конфиг бота: регистрируется в ``ai-runner`` и редактируется в SQLAdmin."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentOption(BaseModel):
    """Пункт inline-клавиатуры выбора агента в режиме ``multi``."""

    model_config = ConfigDict(extra="ignore")

    agent_name: str = Field(description="Имя агента в ai-runner (используется в /run)")
    agent_id: int | None = Field(
        default=None,
        description="Идентификатор агента в ai-runner (agents.id); устойчивая привязка вместо agent_name",
    )
    title: str = Field(description="Подпись кнопки для пользователя")
    description: str = Field(default="", description="Короткое описание агента")


class TelegramBotConfig(BaseModel):
    """UX- и маршрутизационные настройки Telegram-бота."""

    model_config = ConfigDict(extra="ignore")

    mode: Literal["single", "multi"] = Field(
        default="single",
        description="single — один агент без выбора, multi — inline-клавиатура из available_agents",
    )
    default_agent: str = Field(default="Dental Support", description="Агент по умолчанию")
    default_agent_id: int | None = Field(
        default=None,
        description="Идентификатор агента по умолчанию в ai-runner (agents.id); fallback — default_agent",
    )
    available_agents: list[AgentOption] = Field(
        default_factory=list,
        description="Доступные агенты для режима multi",
    )
    operator_chat_id: int | None = Field(
        default=None,
        description="ID супергруппы операторов с включёнными темами (Forum Topics)",
    )
    use_forum_topics: bool = Field(default=True, description="Создавать отдельный топик на каждый тикет")
    welcome_message: str = Field(default="Здравствуйте! Чем я могу помочь?", description="Приветствие /start")
    maintenance_message: str = Field(
        default="Бот временно недоступен. Попробуйте позже.",
        description="Ответ при is_active=false",
    )
    escalation_user_notice: str = Field(
        default="Подключаю оператора. Вы можете продолжать писать в этот чат.",
        description="Уведомление пользователю при эскалации",
    )
    release_user_notice: str = Field(
        default="Оператор завершил диалог. Виртуальный ассистент снова на связи!",
        description="Уведомление пользователю после возврата диалога боту",
    )
    allow_user_cancel_escalation: bool = Field(
        default=True,
        description="Показывать кнопку «Вернуться к ассистенту» при ожидании оператора",
    )
    escalation_timeout_minutes: int | None = Field(
        default=30,
        description="Автовозврат к ассистенту по таймауту неактивности в минутах (None или 0 — выключено)",
    )
    user_cancel_notice: str = Field(
        default="Вы отменили вызов оператора. Виртуальный ассистент снова на связи!",
        description="Уведомление пользователю после ручной отмены ожидания оператора",
    )
    timeout_release_notice: str = Field(
        default=(
            "Оператор сейчас не смог подключиться. "
            "Виртуальный ассистент снова на связи — Вы можете продолжить диалог здесь."
        ),
        description="Уведомление пользователю при автовозврате по таймауту, если оператор не отвечал",
    )
    timeout_release_notice_after_reply: str = Field(
        default=(
            "Диалог с оператором завершён из-за неактивности. "
            "Виртуальный ассистент снова на связи — Вы можете продолжить диалог здесь."
        ),
        description="Уведомление пользователю при автовозврате по таймауту после ответа оператора",
    )
    error_fallback_message: str = Field(
        default="Произошла временная ошибка. Попробуйте повторить сообщение.",
        description="Ответ при ошибке вызова ai-runner",
    )
    request_timeout_seconds: int = Field(default=60, description="Таймаут ожидания ответа ai-runner")


def effective_timeout_minutes(minutes: int | None) -> int | None:
    """Нормализует настройку таймаута: ``None`` и ``<= 0`` выключают автовозврат."""
    if minutes is None or minutes <= 0:
        return None
    return minutes


def agent_slug(agent_name: str) -> str:
    """Стабильный слаг агента для ``session_id`` (``tg:<service>:<user>:<slug>``)."""
    slug = re.sub(r"[^a-z0-9]+", "-", agent_name.strip().lower()).strip("-")
    return slug or "default"


def resolve_agent_id(config: TelegramBotConfig, agent_name: str) -> int | None:
    """Идентификатор агента из конфига: ``available_agents`` -> ``default_agent_id`` -> ``None``.

    ``None`` означает, что ``agent_id`` в конфиге не задан: вызов ``ai-runner``
    выполняться не должен (fallback по имени агента убран в Contract-фазе).
    """
    for option in config.available_agents:
        if option.agent_name != agent_name:
            continue
        if option.agent_id is not None:
            return option.agent_id
        if agent_name == config.default_agent:
            return config.default_agent_id
        return None
    if agent_name == config.default_agent:
        return config.default_agent_id
    return None


def configured_agent_ids(config: TelegramBotConfig) -> list[int]:
    """Все ``agent_id`` из конфига: ``available_agents`` и ``default_agent_id``."""
    ids: set[int] = set()
    if config.default_agent_id is not None:
        ids.add(config.default_agent_id)
    for option in config.available_agents:
        if option.agent_id is not None:
            ids.add(option.agent_id)
    return sorted(ids)


def resolve_agent_name_by_id(config: TelegramBotConfig, agent_id: int) -> str | None:
    """Актуальное имя агента по ``agent_id`` (``None`` — агент в конфиге не найден).

    Нужно для сценария переименования: связь хранится по ``agent_id``, а имя
    подтягивается из свежего конфига.
    """
    if config.default_agent_id == agent_id:
        return config.default_agent
    for option in config.available_agents:
        if option.agent_id == agent_id:
            return option.agent_name
    return None
