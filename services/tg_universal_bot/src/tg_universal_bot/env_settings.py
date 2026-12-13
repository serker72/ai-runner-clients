"""Настройки окружения сервиса ``tg_universal_bot``."""

from __future__ import annotations

from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict

from ai_runner_client.settings import BaseClientEnvSettings


class TgBotEnvSettings(BaseClientEnvSettings):
    """Каскад ``.env`` -> ``services/tg_universal_bot/.env``.

    Переменные окружения процесса имеют приоритет над обоими файлами
    (``ai-migrate`` вызывает ``load_dotenv(override=False)``).
    """

    model_config = SettingsConfigDict(
        env_file=(".env", "services/tg_universal_bot/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_code: str
    display_name: str
    telegram_bot_token: SecretStr
