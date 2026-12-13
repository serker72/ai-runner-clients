"""Публичный API SDK для клиентских сервисов ``ai-runner``."""

from ai_runner_client.config_manager import DynamicConfigManager
from ai_runner_client.escalation_consumer import EscalationConsumer
from ai_runner_client.http_client import AiRunnerClient
from ai_runner_client.logging import configure_logging
from ai_runner_client.schemas import (
    ClientConfigResponse,
    ConfigUpdatedEvent,
    EscalationEvent,
    RunRequest,
    RunResponse,
    SessionStatusResponse,
)
from ai_runner_client.settings import BaseClientEnvSettings, secret_value
from ai_runner_client.telegram import create_telegram_bot

__version__ = "0.1.0"

__all__ = [
    "AiRunnerClient",
    "BaseClientEnvSettings",
    "ClientConfigResponse",
    "ConfigUpdatedEvent",
    "DynamicConfigManager",
    "EscalationConsumer",
    "EscalationEvent",
    "RunRequest",
    "RunResponse",
    "SessionStatusResponse",
    "__version__",
    "configure_logging",
    "create_telegram_bot",
    "secret_value",
]
