"""Pydantic-схемы публичного контракта ``ai-runner``."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

#: Роли сообщений, которые клиентские сервисы дописывают в историю сессии.
SessionMessageRole = Literal["user", "operator", "system"]


class RunRequest(BaseModel):
    """Тело запроса ``POST /api/v1/agents/{agent_id}/run``."""

    prompt: str
    session_id: str
    client_context: dict[str, Any] | None = None


class RunResponse(BaseModel):
    """Ответ вызова агента."""

    agent: str
    output: str
    session_status: str
    escalated: bool = False


class ClientConfigResponse(BaseModel):
    """Актуальный конфиг клиента (``POST /clients/register`` и ``GET /clients/{code}/config``)."""

    service_code: str
    display_name: str
    config: dict[str, Any] = Field(default_factory=dict)
    config_version: int = 1
    is_active: bool = True


class SessionStatusResponse(BaseModel):
    """Ответ ``POST /api/v1/sessions/{session_id}/release``."""

    session_id: str
    status: str


class SessionMessageResponse(BaseModel):
    """Ответ ``POST /api/v1/sessions/{session_id}/messages``."""

    id: int
    session_id: str
    role: str
    content: str
    correlation_id: str | None = None
    created_at: datetime


class EscalationEvent(BaseModel):
    """Событие эскалации из RabbitMQ-очереди ``support.escalation.{service_code}``."""

    model_config = ConfigDict(extra="ignore")

    escalation_id: int
    session_id: str
    service_code: str
    agent_name: str
    urgency: str
    reason: str
    summary: str | None = None
    client_context: dict[str, Any] | None = None
    escalated_at: datetime


class ConfigUpdatedEvent(BaseModel):
    """Уведомление ``client.config_updated`` из ``clients.config_updated``."""

    model_config = ConfigDict(extra="ignore")

    service_code: str | None = None
    config_version: int
    is_active: bool = True
