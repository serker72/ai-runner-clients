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
from ai_runner_client.schemas import (
    ClientConfigResponse,
    ConfigUpdatedEvent,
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
    "AiRunnerClient",
    "BaseClientEnvSettings",
    "ClientConfigResponse",
    "ConfigUpdatedEvent",
    "DynamicConfigManager",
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
