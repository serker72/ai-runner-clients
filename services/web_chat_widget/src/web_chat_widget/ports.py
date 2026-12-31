"""Порты сервиса ``web_chat_widget``: актуальный конфиг и клиент ``ai-runner``."""

from __future__ import annotations

from typing import Any, Protocol, TypeVar

from ai_runner_client.scenarios import CachedAgentScenario
from ai_runner_client.schemas import EscalateSessionResponse, RunResponse, SessionStatusResponse

T_co = TypeVar("T_co", covariant=True)


class ScenarioProvider(Protocol):
    """Синхронный доступ к закэшированному сценарию агента (без сетевых запросов)."""

    def get(self, agent_id: int) -> CachedAgentScenario | None: ...


class ConfigProvider(Protocol[T_co]):
    """Актуальный конфиг + признак ``is_active`` (реализация — ``DynamicConfigManager``)."""

    @property
    def current_config(self) -> T_co | None: ...

    @property
    def is_active(self) -> bool: ...


class AgentRunner(Protocol):
    """Подмножество публичного API ``ai-runner``, используемое виджетом."""

    async def run_agent(
        self,
        agent_id: int,
        prompt: str,
        session_id: str,
        client_context: dict[str, Any] | None = None,
    ) -> RunResponse: ...

    async def release_session(self, session_id: str) -> SessionStatusResponse: ...

    async def escalate_session(
        self,
        session_id: str,
        *,
        agent_id: int,
        reason: str,
        urgency: str = "normal",
        summary: str = "",
    ) -> EscalateSessionResponse: ...


class SessionMessages(Protocol):
    """Best-effort запись ``user``/``operator``/``system`` сообщений в историю ``ai-runner``."""

    async def save_user(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool: ...

    async def save_operator(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool: ...

    async def save_system(
        self,
        session_id: str,
        content: str,
        *,
        correlation_id: str | None = None,
    ) -> bool: ...
