"""Тесты точечной поддержки прокси для клиентов Telegram Bot API (``aiogram``)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict

from ai_runner_client.settings import BaseClientEnvSettings
from ai_runner_client.telegram import create_telegram_bot, mask_proxy_url
from tg_universal_bot.env_settings import TgBotEnvSettings
from tg_universal_bot.main import build_bot
from web_chat_widget.bridges import NoOpBridge, TelegramForumBridge, create_operator_bridge
from web_chat_widget.env_settings import WebWidgetEnvSettings
from web_chat_widget.widget_config import WebWidgetConfig

# Валидный по формату aiogram токен: Bot проверяет шаблон ``<id>:<35 символов>``.
BOT_TOKEN = f"42:{'a' * 35}"
PROXY_WITH_CREDENTIALS = "socks5://proxy-user:proxy-pass@proxy.example:1080"
PROXY_FOR_BOT = "socks5://host.docker.internal:1080"

REQUIRED_INFRA = {
    "ai_runner_base_url": "http://ai-runner:8000",
    "ai_runner_api_key": "key",
    "rabbitmq_url": "amqp://user:pass@rabbitmq:5672/",
    "database_url": "postgresql+psycopg://user:pass@postgres:5432/db",
}

ENV_VARS = (
    "AI_RUNNER_BASE_URL",
    "AI_RUNNER_API_KEY",
    "RABBITMQ_URL",
    "RABBITMQ_ESCALATION_EXCHANGE",
    "DATABASE_URL",
    "LOG_LEVEL",
    "APP_LOG_FORMAT",
    "TELEGRAM_PROXY_URL",
    "SERVICE_CODE",
    "DISPLAY_NAME",
    "TELEGRAM_BOT_TOKEN",
    "OPERATOR_TG_BOT_TOKEN",
)


class ServiceSettings(BaseClientEnvSettings):
    """Вымышленный сервис: каскад корневой ``.env`` -> сервисный ``.env``."""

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


def _write_env(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_root_env(project_dir: Path, proxy_line: str = "TELEGRAM_PROXY_URL=") -> None:
    _write_env(
        project_dir / ".env",
        [
            "AI_RUNNER_BASE_URL=http://ai-runner:8000",
            "AI_RUNNER_API_KEY=root-api-key",
            "RABBITMQ_URL=amqp://root-user:root-pass@rabbitmq:5672/",
            "DATABASE_URL=postgresql+psycopg://root/db",
            proxy_line,
        ],
    )


def _write_service_env(project_dir: Path, extra: list[str] | None = None) -> None:
    _write_env(
        project_dir / "services" / "demo" / ".env",
        ["SERVICE_CODE=demo_service", "DISPLAY_NAME=Demo service", *(extra or [])],
    )


def test_blank_proxy_in_env_is_none(project_dir: Path) -> None:
    """``TELEGRAM_PROXY_URL=`` в .env — это «прокси нет», а не пустая строка."""
    _write_root_env(project_dir)
    _write_service_env(project_dir)

    assert ServiceSettings().telegram_proxy_url is None


def test_whitespace_proxy_is_none() -> None:
    settings = ServiceSettings.model_validate(
        {
            **REQUIRED_INFRA,
            "service_code": "demo_service",
            "display_name": "Demo service",
            "telegram_proxy_url": "   ",
        }
    )

    assert settings.telegram_proxy_url is None


def test_absent_proxy_stays_none(project_dir: Path) -> None:
    """Переменной нет вовсе (например, в .env.test) — значение остаётся ``None``."""
    _write_root_env(project_dir, proxy_line="# TELEGRAM_PROXY_URL не задан")
    _write_service_env(project_dir)

    assert ServiceSettings().telegram_proxy_url is None


def test_proxy_parsed_as_secret_and_masked_in_repr(project_dir: Path) -> None:
    _write_root_env(project_dir, proxy_line=f"TELEGRAM_PROXY_URL={PROXY_WITH_CREDENTIALS}")
    _write_service_env(project_dir)

    settings = ServiceSettings()

    assert isinstance(settings.telegram_proxy_url, SecretStr)
    assert settings.telegram_proxy_url.get_secret_value() == PROXY_WITH_CREDENTIALS
    assert "proxy-pass" not in repr(settings)
    assert "proxy-pass" not in str(settings.telegram_proxy_url)


def test_service_env_overrides_root_proxy(project_dir: Path) -> None:
    _write_root_env(project_dir, proxy_line="TELEGRAM_PROXY_URL=http://root-proxy:2080")
    _write_service_env(project_dir, extra=["TELEGRAM_PROXY_URL=socks5://service-proxy:1080"])

    proxy = ServiceSettings().telegram_proxy_url

    assert proxy is not None
    assert proxy.get_secret_value() == "socks5://service-proxy:1080"


def test_os_environment_overrides_both_env_files(
    project_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_root_env(project_dir, proxy_line="TELEGRAM_PROXY_URL=http://root-proxy:2080")
    _write_service_env(project_dir, extra=["TELEGRAM_PROXY_URL=socks5://service-proxy:1080"])
    monkeypatch.setenv("TELEGRAM_PROXY_URL", "socks4://os-proxy:9050")

    proxy = ServiceSettings().telegram_proxy_url

    assert proxy is not None
    assert proxy.get_secret_value() == "socks4://os-proxy:9050"


def test_services_inherit_proxy_field() -> None:
    """Поле живёт в SDK, поэтому доступно обоим сервисам без дублирования."""
    bot_settings = TgBotEnvSettings.model_validate(
        {
            **REQUIRED_INFRA,
            "service_code": "tg_test_bot",
            "display_name": "Test tg bot",
            "telegram_bot_token": BOT_TOKEN,
            "telegram_proxy_url": PROXY_FOR_BOT,
        }
    )
    widget_settings = WebWidgetEnvSettings.model_validate(
        {
            **REQUIRED_INFRA,
            "service_code": "test_web_chat_widget",
            "display_name": "Test web chat widget",
            "telegram_proxy_url": "",
        }
    )

    assert bot_settings.telegram_proxy_url is not None
    assert bot_settings.telegram_proxy_url.get_secret_value() == PROXY_FOR_BOT
    assert widget_settings.telegram_proxy_url is None


# --- Маскирование ---------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_proxy", "masked"),
    [
        (PROXY_WITH_CREDENTIALS, "socks5://proxy.example:1080"),
        ("http://user:pass@host.docker.internal:2080", "http://host.docker.internal:2080"),
        ("socks5://host.docker.internal:1080", "socks5://host.docker.internal:1080"),
        ("http://proxy.example", "http://proxy.example"),
    ],
)
def test_mask_proxy_url_hides_credentials(raw_proxy: str, masked: str) -> None:
    assert mask_proxy_url(raw_proxy) == masked
    assert mask_proxy_url(SecretStr(raw_proxy)) == masked


# --- create_telegram_bot --------------------------------------------------


async def test_create_telegram_bot_with_proxy_uses_aiohttp_session() -> None:
    bot = create_telegram_bot(BOT_TOKEN, proxy_url=SecretStr(PROXY_FOR_BOT))
    try:
        assert isinstance(bot.session, AiohttpSession)
        assert bot.session.proxy == PROXY_FOR_BOT
        # aiohttp-socks ставится вместе с SDK: без него aiogram не соберёт коннектор.
        assert bot.session._connector_type.__name__ == "ProxyConnector"
    finally:
        await bot.session.close()


async def test_create_telegram_bot_without_proxy_keeps_default_session() -> None:
    bot = create_telegram_bot(BOT_TOKEN, proxy_url=None)
    try:
        assert isinstance(bot.session, AiohttpSession)
        assert bot.session.proxy is None
    finally:
        await bot.session.close()


@pytest.mark.parametrize("blank_proxy", ["", "   ", None])
async def test_create_telegram_bot_treats_blank_proxy_as_disabled(blank_proxy: str | None) -> None:
    bot = create_telegram_bot(BOT_TOKEN, proxy_url=blank_proxy)
    try:
        assert bot.session.proxy is None
    finally:
        await bot.session.close()


async def test_create_telegram_bot_does_not_leak_proxy_credentials_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="ai_runner_client.telegram"):
        bot = create_telegram_bot(BOT_TOKEN, proxy_url=PROXY_WITH_CREDENTIALS)
    try:
        record = next(r for r in caplog.records if r.name == "ai_runner_client.telegram")
        assert record.levelno == logging.INFO
        assert record.telegram_proxy == "socks5://proxy.example:1080"  # type: ignore[attr-defined]
        assert "proxy-user" not in caplog.text
        assert "proxy-pass" not in caplog.text
    finally:
        await bot.session.close()


# --- Проброс в сервисы ----------------------------------------------------


async def test_tg_bot_startup_passes_proxy_to_bot() -> None:
    settings = TgBotEnvSettings.model_validate(
        {
            **REQUIRED_INFRA,
            "service_code": "tg_test_bot",
            "display_name": "Test tg bot",
            "telegram_bot_token": BOT_TOKEN,
            "telegram_proxy_url": PROXY_FOR_BOT,
        }
    )

    bot = build_bot(settings)
    try:
        assert isinstance(bot.session, AiohttpSession)
        assert bot.session.proxy == PROXY_FOR_BOT
    finally:
        await bot.session.close()


async def test_tg_bot_startup_without_proxy_uses_standard_session() -> None:
    settings = TgBotEnvSettings.model_validate(
        {
            **REQUIRED_INFRA,
            "service_code": "tg_test_bot",
            "display_name": "Test tg bot",
            "telegram_bot_token": BOT_TOKEN,
            "telegram_proxy_url": "",
        }
    )

    bot = build_bot(settings)
    try:
        assert bot.session.proxy is None
    finally:
        await bot.session.close()


async def test_create_operator_bridge_passes_proxy_to_bridge() -> None:
    bridge = create_operator_bridge(
        config_provider=_FakeConfigManager(bridge_type="telegram"),
        repository=_FakeRepository(),  # type: ignore[arg-type]
        token=SecretStr(BOT_TOKEN),
        on_operator_reply=_noop_reply,
        on_operator_release=_noop_release,
        proxy_url=SecretStr(PROXY_FOR_BOT),
        service_code="test_web_chat_widget",
    )
    try:
        assert isinstance(bridge, TelegramForumBridge)
        assert bridge._bot.session.proxy == PROXY_FOR_BOT  # type: ignore[attr-defined]
    finally:
        await bridge._bot.session.close()  # type: ignore[attr-defined]


async def test_create_operator_bridge_keeps_noop_fallback_with_proxy() -> None:
    """Без токена прокси не создаёт бота: fallback на NoOpBridge сохраняется."""
    tokenless = create_operator_bridge(
        config_provider=_FakeConfigManager(bridge_type="telegram"),
        repository=_FakeRepository(),  # type: ignore[arg-type]
        token=None,
        on_operator_reply=_noop_reply,
        on_operator_release=_noop_release,
        proxy_url=SecretStr(PROXY_FOR_BOT),
        service_code="test_web_chat_widget",
    )
    non_telegram = create_operator_bridge(
        config_provider=_FakeConfigManager(bridge_type="crm"),
        repository=_FakeRepository(),  # type: ignore[arg-type]
        token=SecretStr(BOT_TOKEN),
        on_operator_reply=_noop_reply,
        on_operator_release=_noop_release,
        proxy_url=SecretStr(PROXY_FOR_BOT),
        service_code="test_web_chat_widget",
    )

    assert isinstance(tokenless, NoOpBridge)
    assert isinstance(non_telegram, NoOpBridge)


# --- Фейки ----------------------------------------------------------------


async def _noop_reply(session_id: str, text: str) -> None:
    """Колбэк-заглушка ответа оператора."""


async def _noop_release(session_id: str) -> None:
    """Колбэк-заглушка возврата диалога."""


class _FakeConfigManager:
    """Отдаёт готовый бизнес-конфиг без регистрации в ``ai-runner``."""

    def __init__(self, *, bridge_type: Literal["telegram", "crm", "none"]) -> None:
        self.current_config = WebWidgetConfig(operator_bridge=bridge_type)
        self.is_active = True


class _FakeRepository:
    """Репозиторий не нужен: тесты проверяют только сборку моста."""
