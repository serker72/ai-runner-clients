"""Базовые настройки окружения клиентских сервисов."""

from __future__ import annotations

from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class BaseClientEnvSettings(BaseSettings):
    """Общая инфраструктурная часть конфигурации (уровень 1 — корневой ``.env``).

    Сервисы наследуют этот класс и переопределяют ``model_config.env_file`` каскадом
    ``(".env", "services/<service>/.env")``. Посторонние переменные игнорируются.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ai_runner_base_url: str
    ai_runner_api_key: SecretStr
    rabbitmq_url: SecretStr
    rabbitmq_escalation_exchange: str = "support.escalations"
    database_url: SecretStr
    log_level: str = "INFO"
    app_log_format: Literal["json", "text"] = "json"


def secret_value(value: SecretStr | str) -> str:
    """Возвращает чистое строковое значение секрета (для передачи в клиенты соединений)."""
    return value.get_secret_value() if isinstance(value, SecretStr) else value
