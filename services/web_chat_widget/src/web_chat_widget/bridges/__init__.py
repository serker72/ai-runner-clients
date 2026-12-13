"""Фабрика мостов к операторам и их публичные типы."""

from __future__ import annotations

import logging

from pydantic import SecretStr

from web_chat_widget.bridges.base import (
    OperatorBridge,
    OperatorReleaseCallback,
    OperatorReplyCallback,
    SessionLookup,
)
from web_chat_widget.bridges.noop import NoOpBridge
from web_chat_widget.bridges.telegram_forum import TelegramForumBridge
from web_chat_widget.ports import ConfigProvider
from web_chat_widget.widget_config import WebWidgetConfig

logger = logging.getLogger(__name__)

__all__ = [
    "NoOpBridge",
    "OperatorBridge",
    "OperatorReleaseCallback",
    "OperatorReplyCallback",
    "SessionLookup",
    "TelegramForumBridge",
    "create_operator_bridge",
]


def create_operator_bridge(
    *,
    config_provider: ConfigProvider[WebWidgetConfig],
    repository: SessionLookup,
    token: SecretStr | None,
    on_operator_reply: OperatorReplyCallback,
    on_operator_release: OperatorReleaseCallback,
    proxy_url: SecretStr | str | None = None,
    service_code: str | None = None,
) -> OperatorBridge:
    """Выбирает реализацию моста по актуальному ``operator_bridge``.

    ``crm`` и ``none`` дают ``NoOpBridge`` с предупреждением: сервис продолжает
    работать, а точка подключения будущего ``CrmWebhookBridge`` остаётся чистой.
    """
    config = config_provider.current_config or WebWidgetConfig()
    if config.operator_bridge == "telegram":
        if token is None:
            logger.warning(
                "OPERATOR_TG_BOT_TOKEN is not set, falling back to no-op bridge",
                extra={"service_code": service_code},
            )
            return NoOpBridge(service_code=service_code)
        return TelegramForumBridge(
            token=token,
            config_provider=config_provider,
            repository=repository,
            on_operator_reply=on_operator_reply,
            on_operator_release=on_operator_release,
            proxy_url=proxy_url,
            service_code=service_code,
        )

    logger.warning(
        "operator bridge is not implemented yet, falling back to no-op bridge",
        extra={"service_code": service_code, "operator_bridge": config.operator_bridge},
    )
    return NoOpBridge(service_code=service_code)
