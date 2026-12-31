"""Модели БД сервиса ``web_chat_widget`` (PostgreSQL-схема ``web_widget``)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ai_runner_client.db.base import make_schema_base

SCHEMA = "web_widget"

if TYPE_CHECKING:
    # Статическая заглушка для mypy: реальный Base создаётся динамически ниже.
    from sqlalchemy.orm import DeclarativeBase

    class Base(DeclarativeBase):
        """Базовый класс моделей схемы ``web_widget`` (см. ``make_schema_base``)."""

else:
    Base = make_schema_base(SCHEMA)


class ChatSession(Base):
    """Диалог посетителя сайта в ``ai-runner``.

    Схема транспортно-нейтральная: привязка к операторскому каналу описывается
    парой ``bridge_type`` / ``external_thread_id``, поэтому подключение CRM
    не требует изменения таблицы и роутов виджета.
    """

    __tablename__ = "chat_sessions"

    session_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    service_code: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # Устойчивая привязка к агенту (``agents.id`` в ai-runner); NULL — старый конфиг без ``agent_id``.
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    visitor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    page_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_escalated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    bridge_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Для Telegram — строка str(topic_id), для CRM — ID тикета/чата.
    external_thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # Сохраняется и после release: защита от повторных EscalationEvent (at-least-once).
    last_escalation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    # Время перевода на оператора или последнего ответа оператора (точка отсчёта TTL).
    escalation_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Срок автовозврата к ассистенту; None — автовозврат выключен или сессия не эскалирована.
    escalation_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Время ответа оператора в текущей эскалации (None — оператор ещё не отвечал).
    operator_replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Время последней активности в эскалации (старт, сообщение посетителя, ответ оператора).
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Сериализованный ``ScenarioState`` активного YAML-сценария (JSON-строка, NULL — AI-чат).
    scenario_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ChatMessage(Base):
    """Сообщение диалога: ``user`` / ``assistant`` / ``operator`` / ``system``."""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey(f"{SCHEMA}.chat_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
