"""Публичный API SDK для клиентских сервисов ``ai-runner``."""

from ai_runner_client.config_manager import DynamicConfigManager
from ai_runner_client.escalation_consumer import EscalationConsumer
from ai_runner_client.escalation_release import (
    EscalationReleaseOutcome,
    EscalationReleaseUseCase,
    ReleaseReason,
)
from ai_runner_client.escalation_timeout import (
    EscalationTimeoutBroker,
    EscalationTimeoutMessage,
    EscalationTimer,
    TimeoutSessionState,
    decide_timeout_action,
)
from ai_runner_client.http_client import AiRunnerClient
from ai_runner_client.logging import configure_logging
from ai_runner_client.scenario_consumer import (
    SCENARIO_UPDATED_ROUTING_KEY,
    ScenarioEventConsumer,
)
from ai_runner_client.scenario_manager import DynamicScenarioManager
from ai_runner_client.scenarios import (
    AgentScenarioDefinition,
    AgentScenarioResponse,
    AgentScenarioUpdatedEvent,
    CachedAgentScenario,
    ScenarioFetchResult,
)
from ai_runner_client.schemas import (
    ClientConfigResponse,
    ConfigUpdatedEvent,
    EscalateSessionRequest,
    EscalateSessionResponse,
    EscalationEvent,
    RunRequest,
    RunResponse,
    SessionMessageResponse,
    SessionMessageRole,
    SessionStatusResponse,
)
from ai_runner_client.session_messages import (
    ESCALATION_EVENT_TEXT,
    SessionMessageRecorder,
    escalation_correlation_id,
    release_event_text,
)
from ai_runner_client.settings import BaseClientEnvSettings, secret_value
from ai_runner_client.telegram import create_telegram_bot

__version__ = "0.1.0"

__all__ = [
    "ESCALATION_EVENT_TEXT",
    "SCENARIO_UPDATED_ROUTING_KEY",
    "AgentScenarioDefinition",
    "AgentScenarioResponse",
    "AgentScenarioUpdatedEvent",
    "AiRunnerClient",
    "BaseClientEnvSettings",
    "CachedAgentScenario",
    "ClientConfigResponse",
    "ConfigUpdatedEvent",
    "DynamicConfigManager",
    "DynamicScenarioManager",
    "EscalateSessionRequest",
    "EscalateSessionResponse",
    "EscalationConsumer",
    "EscalationEvent",
    "EscalationReleaseOutcome",
    "EscalationReleaseUseCase",
    "EscalationTimeoutBroker",
    "EscalationTimeoutMessage",
    "EscalationTimer",
    "ReleaseReason",
    "RunRequest",
    "RunResponse",
    "ScenarioEventConsumer",
    "ScenarioFetchResult",
    "SessionMessageRecorder",
    "SessionMessageResponse",
    "SessionMessageRole",
    "SessionStatusResponse",
    "TimeoutSessionState",
    "__version__",
    "configure_logging",
    "create_telegram_bot",
    "decide_timeout_action",
    "escalation_correlation_id",
    "release_event_text",
    "secret_value",
]
