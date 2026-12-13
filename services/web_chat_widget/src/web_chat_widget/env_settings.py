"""Настройки окружения сервиса ``web_chat_widget``."""

from __future__ import annotations

from typing import Any

from pydantic import SecretStr, field_validator
from pydantic_settings import SettingsConfigDict

from ai_runner_client.settings import BaseClientEnvSettings


class WebWidgetEnvSettings(BaseClientEnvSettings):
    """Каскад ``.env`` -> ``services/web_chat_widget/.env``.

    Переменные окружения процесса имеют приоритет над обоими файлами
    (``ai-migrate`` вызывает ``load_dotenv(override=False)``).
    """

    model_config = SettingsConfigDict(
        env_file=(".env", "services/web_chat_widget/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_code: str
    display_name: str
    # Отдельный токен бота-моста: не совпадает с TELEGRAM_BOT_TOKEN у tg_universal_bot.
    operator_tg_bot_token: SecretStr | None = None

    @field_validator("operator_tg_bot_token", mode="before")
    @classmethod
    def _empty_token_means_unconfigured(cls, value: Any) -> Any:
        """``OPERATOR_TG_BOT_TOKEN=`` трактуется как «мост не настроен».

        Иначе ``Bot("")`` падает на валидации токена ещё в конструкторе и сервис
        не стартует; фабрика мостов в этом случае подставляет ``NoOpBridge``.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value
