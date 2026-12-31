"""Модели БД сервиса ``tg_universal_bot`` (PostgreSQL-схема ``tg_bot``)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ai_runner_client.db.base import make_schema_base

SCHEMA = "tg_bot"

if TYPE_CHECKING:
    # Статическая заглушка для mypy: реальный Base создаётся динамически ниже.
    from sqlalchemy.orm import DeclarativeBase

    class Base(DeclarativeBase):
        """Базовый класс моделей схемы ``tg_bot`` (см. ``make_schema_base``)."""

else:
    Base = make_schema_base(SCHEMA)


class UserSession(Base):
    """Привязка пользователя Telegram к текущему активному агенту."""

    __tablename__ = "user_sessions"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    service_code: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    active_agent: Mapped[str] = mapped_column(String(255), nullable=False)
    # Устойчивая привязка к агенту (``agents.id`` в ai-runner); NULL — старый конфиг без ``agent_id``.
    active_agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class UserAgentSession(Base):
    """Поагентное состояние диалога и эскалации пользователя.

    ``session_id`` синхронизирован с сессией ядра
    ``tg:<service_code>:<user_id>:<agent_slug>``: эскалация одного агента
    не блокирует переключение и диалог с другим.
    """

    __tablename__ = "user_agent_sessions"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "agent_name",
            name="uq_user_agent_sessions_user_id_agent_name",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tg_bot.user_sessions.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Устойчивая привязка к агенту (``agents.id`` в ai-runner); NULL — до ленивого заполнения.
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    session_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    is_escalated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    topic_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    # Сохраняется и после release: защита от повторных EscalationEvent (at-least-once).
    last_escalation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    # ``message_id`` уведомления с кнопкой «Вернуться к ассистенту» (снимаем клавиатуру при release).
    cancel_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # TTL ожидания оператора: активность оператора и рассчитанный срок автовозврата.
    escalation_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    escalation_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Время ответа оператора в текущей эскалации (None — оператор ещё не отвечал).
    operator_replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Время последней активности в эскалации (старт, сообщение пользователя, ответ оператора).
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Сериализованный ``ScenarioState`` активного YAML-сценария (JSON-строка, NULL — AI-чат).
    scenario_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
