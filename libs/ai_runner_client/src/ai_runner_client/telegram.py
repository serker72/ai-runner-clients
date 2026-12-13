"""Фабрика клиента Telegram Bot API с точечной поддержкой прокси.

Прокси включается только для запросов ``aiogram``: внутренний трафик сервисов
(``ai-runner``, PostgreSQL, RabbitMQ в сети ``runner_mesh``) идёт напрямую, а
глобальные ``HTTP_PROXY``/``HTTPS_PROXY`` сознательно не используются.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from pydantic import SecretStr

logger = logging.getLogger(__name__)


def _raw_proxy_url(proxy_url: SecretStr | str | None) -> str | None:
    """Возвращает строку прокси или ``None``, если прокси не задан/пустой."""
    if proxy_url is None:
        return None
    value = proxy_url.get_secret_value() if isinstance(proxy_url, SecretStr) else proxy_url
    return value.strip() or None


def mask_proxy_url(proxy_url: SecretStr | str) -> str:
    """Маскирует учётные данные прокси: остаются только схема и ``host:port``."""
    value = proxy_url.get_secret_value() if isinstance(proxy_url, SecretStr) else proxy_url
    stripped = value.strip()
    parsed = urlsplit(stripped if "//" in stripped else f"//{stripped}")
    host = parsed.hostname or "unknown-host"
    port = f":{parsed.port}" if parsed.port is not None else ""
    return f"{parsed.scheme}://{host}{port}" if parsed.scheme else f"{host}{port}"


def create_telegram_bot(
    token: str,
    proxy_url: SecretStr | str | None = None,
    **bot_kwargs: Any,
) -> Bot:
    """Создаёт ``Bot`` с прокси-сессией либо со стандартной сессией aiogram.

    Args:
        token: Токен бота (строка, без ``SecretStr`` — aiogram хранит его сам).
        proxy_url: ``http://``, ``https://``, ``socks4://`` или ``socks5://`` прокси.
        **bot_kwargs: Прочие аргументы ``Bot`` (например, ``default=...``).
    """
    raw_proxy = _raw_proxy_url(proxy_url)
    if raw_proxy is None:
        return Bot(token=token, **bot_kwargs)

    logger.info(
        "telegram bot api client uses proxy",
        extra={"telegram_proxy": mask_proxy_url(raw_proxy)},
    )
    return Bot(token=token, session=AiohttpSession(proxy=raw_proxy), **bot_kwargs)
