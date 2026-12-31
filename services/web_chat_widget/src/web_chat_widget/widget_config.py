"""Бизнес-конфиг веб-виджета: регистрируется в ``ai-runner`` и редактируется в SQLAdmin."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TelegramBridgeConfig(BaseModel):
    """Параметры доставки тикетов в супергруппу операторов Telegram."""

    model_config = ConfigDict(extra="ignore")

    operator_chat_id: int | None = Field(
        default=None,
        description="ID супергруппы операторов с включёнными темами (Forum Topics)",
    )
    use_forum_topics: bool = Field(default=True, description="Создавать отдельный топик на каждый тикет")


class CrmBridgeConfig(BaseModel):
    """Задел под CRM-мост: схема БД и роуты виджета при подключении не меняются."""

    model_config = ConfigDict(extra="ignore")

    webhook_url: str | None = Field(default=None, description="URL вебхука CRM для создания тикетов")
    channel_id: str | None = Field(default=None, description="Идентификатор канала/очереди в CRM")


class WebWidgetConfig(BaseModel):
    """UX-, CORS- и маршрутизационные настройки виджета."""

    model_config = ConfigDict(extra="ignore")

    default_agent: str = Field(default="Dental Support", description="Агент ai-runner по умолчанию")
    default_agent_id: int | None = Field(
        default=None,
        description="Идентификатор агента по умолчанию в ai-runner (agents.id); fallback — default_agent",
    )
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["*"],
        description="Разрешённые Origin для встраивания виджета (CORS и GET /widget/config)",
    )
    operator_bridge: Literal["telegram", "crm", "none"] = Field(
        default="telegram",
        description="Мост к операторам: telegram, crm (в разработке) или none",
    )
    telegram_bridge: TelegramBridgeConfig = Field(
        default_factory=TelegramBridgeConfig,
        description="Параметры Telegram-моста",
    )
    crm_bridge: CrmBridgeConfig = Field(default_factory=CrmBridgeConfig, description="Параметры CRM-моста")
    widget_title: str = Field(default="Онлайн-консультант", description="Заголовок окна виджета")
    accent_color: str = Field(default="#2563eb", description="Акцентный цвет виджета (CSS)")
    welcome_message: str = Field(default="Здравствуйте! Чем я могу помочь?", description="Приветствие при открытии")
    maintenance_message: str = Field(
        default="Чат временно недоступен. Попробуйте позже.",
        description="Ответ при is_active=false",
    )
    escalation_user_notice: str = Field(
        default="Подключаю оператора. Вы можете продолжать писать в этот чат.",
        description="Уведомление посетителю при эскалации",
    )
    release_user_notice: str = Field(
        default="Оператор завершил диалог. Виртуальный ассистент снова на связи!",
        description="Уведомление посетителю после возврата диалога ассистенту",
    )
    allow_user_cancel_escalation: bool = Field(
        default=True,
        description="Показывать посетителю кнопку отмены ожидания оператора",
    )
    escalation_timeout_minutes: int | None = Field(
        default=30,
        description="Автовозврат к ассистенту по таймауту неактивности в минутах (None или 0 — выключено)",
    )
    user_cancel_notice: str = Field(
        default="Вы отменили вызов оператора. Виртуальный ассистент снова на связи!",
        description="Уведомление посетителю после ручной отмены ожидания оператора",
    )
    timeout_release_notice: str = Field(
        default=(
            "Оператор сейчас не смог подключиться. "
            "Виртуальный ассистент снова на связи — Вы можете продолжить диалог здесь."
        ),
        description="Уведомление посетителю при автовозврате по таймауту, если оператор не отвечал",
    )
    timeout_release_notice_after_reply: str = Field(
        default=(
            "Диалог с оператором завершён из-за неактивности. "
            "Виртуальный ассистент снова на связи — Вы можете продолжить диалог здесь."
        ),
        description="Уведомление посетителю при автовозврате по таймауту после ответа оператора",
    )
    error_fallback_message: str = Field(
        default="Произошла временная ошибка. Попробуйте повторить сообщение.",
        description="Ответ при ошибке вызова ai-runner",
    )
    request_timeout_seconds: int = Field(default=60, description="Таймаут ожидания ответа ai-runner")


def configured_agent_ids(config: WebWidgetConfig) -> list[int]:
    """Список ``agent_id``, обслуживаемых виджетом (сейчас только агент по умолчанию)."""
    if config.default_agent_id is None:
        return []
    return [config.default_agent_id]


def effective_timeout_minutes(minutes: int | None) -> int | None:
    """Нормализует настройку таймаута: ``None`` и ``<= 0`` выключают автовозврат."""
    if minutes is None or minutes <= 0:
        return None
    return minutes
