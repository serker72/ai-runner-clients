"""Тесты двухуровневой конфигурации ``.env`` и приоритета источников."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError
from pydantic_settings import SettingsConfigDict

from ai_runner_client.settings import BaseClientEnvSettings
from web_chat_widget.env_settings import WebWidgetEnvSettings

ENV_VARS = (
    "AI_RUNNER_BASE_URL",
    "AI_RUNNER_API_KEY",
    "RABBITMQ_URL",
    "RABBITMQ_ESCALATION_EXCHANGE",
    "DATABASE_URL",
    "LOG_LEVEL",
    "APP_LOG_FORMAT",
)


class ServiceSettings(BaseClientEnvSettings):
    """Настройки вымышленного сервиса: каскад корневой .env -> сервисный .env."""

    model_config = SettingsConfigDict(
        env_file=(".env", "services/demo/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_code: str
    display_name: str


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "services" / "demo").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    yield tmp_path


def _write_root_env(project_dir: Path, log_level: str = "WARNING") -> None:
    (project_dir / ".env").write_text(
        "\n".join(
            [
                "AI_RUNNER_BASE_URL=http://ai-runner:8000",
                "AI_RUNNER_API_KEY=root-api-key",
                "RABBITMQ_URL=amqp://root-user:root-pass@rabbitmq:5672/",
                "DATABASE_URL=postgresql+psycopg://root/db",
                f"LOG_LEVEL={log_level}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def _write_service_env(project_dir: Path) -> None:
    (project_dir / "services" / "demo" / ".env").write_text(
        "\n".join(
            [
                "SERVICE_CODE=demo_service",
                "DISPLAY_NAME=Demo service",
                "LOG_LEVEL=DEBUG",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_service_env_overrides_root_env(project_dir: Path) -> None:
    _write_root_env(project_dir)
    _write_service_env(project_dir)

    settings = ServiceSettings()

    assert settings.service_code == "demo_service"
    assert settings.display_name == "Demo service"
    assert settings.log_level == "DEBUG"
    assert settings.ai_runner_base_url == "http://ai-runner:8000"
    assert settings.app_log_format == "json"
    assert isinstance(settings.ai_runner_api_key, SecretStr)
    assert str(settings.ai_runner_api_key) == "**********"
    assert "root-api-key" not in repr(settings)


def test_os_environment_has_highest_priority(
    project_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_root_env(project_dir)
    _write_service_env(project_dir)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("AI_RUNNER_API_KEY", "os-api-key")

    settings = ServiceSettings()

    assert settings.log_level == "ERROR"
    assert settings.ai_runner_api_key.get_secret_value() == "os-api-key"


def test_unknown_keys_are_ignored(project_dir: Path) -> None:
    _write_root_env(project_dir)
    _write_service_env(project_dir)
    with (project_dir / ".env").open("a", encoding="utf-8") as handle:
        handle.write("UNRELATED_INFRA_FLAG=1\n")
    with (project_dir / "services" / "demo" / ".env").open("a", encoding="utf-8") as handle:
        handle.write("BOT_SPECIFIC_ENV=telegram\n")

    settings = ServiceSettings()

    assert not hasattr(settings, "UNRELATED_INFRA_FLAG")
    assert not hasattr(settings, "BOT_SPECIFIC_ENV")


def test_missing_required_fields_raise(project_dir: Path) -> None:
    with pytest.raises(ValidationError):
        ServiceSettings()


def test_blank_operator_token_means_unconfigured() -> None:
    """``OPERATOR_TG_BOT_TOKEN=`` — это None: пустой токен не должен дойти до aiogram.

    ``Bot("")`` падает на валидации ещё в конструкторе, поэтому пустое значение
    из .env.test трактуется как «мост к операторам не настроен» (NoOpBridge).
    """
    settings = WebWidgetEnvSettings.model_validate(
        {
            "ai_runner_base_url": "http://ai-runner:8000",
            "ai_runner_api_key": "key",
            "rabbitmq_url": "amqp://user:pass@rabbitmq:5672/",
            "database_url": "postgresql+psycopg://user:pass@postgres:5432/db",
            "service_code": "test_web_chat_widget",
            "display_name": "Test web chat widget",
            "operator_tg_bot_token": "",
        }
    )

    assert settings.operator_tg_bot_token is None
