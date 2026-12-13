"""Точка входа сервиса ``web_chat_widget``: FastAPI приложение и фоновые задачи SDK."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ai_runner_client.config_manager import DynamicConfigManager
from ai_runner_client.db.base import create_session_factory
from ai_runner_client.escalation_consumer import EscalationConsumer
from ai_runner_client.http_client import AiRunnerClient
from ai_runner_client.logging import configure_logging
from ai_runner_client.settings import secret_value
from web_chat_widget.bridges import create_operator_bridge
from web_chat_widget.connection_manager import ConnectionManager
from web_chat_widget.env_settings import WebWidgetEnvSettings
from web_chat_widget.escalation_handler import EscalationHandler
from web_chat_widget.repository import ChatRepository
from web_chat_widget.routes import OperatorCallbacks, WidgetServices, router
from web_chat_widget.widget_config import WebWidgetConfig

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Поднимает логирование, БД, hot-reload конфига, консьюмер эскалаций и мост.

    Останавливает всё в обратном порядке: сначала перестают приходить события,
    затем закрываются сокеты и внешние клиенты.
    """
    settings = WebWidgetEnvSettings()
    configure_logging(
        settings.log_level,
        settings.app_log_format,
        service_code=settings.service_code,
    )
    logger.info("starting web_chat_widget", extra={"service_code": settings.service_code})

    engine, session_factory = create_session_factory(secret_value(settings.database_url))
    repository = ChatRepository(session_factory)
    ai_runner = AiRunnerClient(
        base_url=settings.ai_runner_base_url,
        api_key=settings.ai_runner_api_key,
    )
    config_manager = DynamicConfigManager[WebWidgetConfig](
        client=ai_runner,
        service_code=settings.service_code,
        display_name=settings.display_name,
        config_model=WebWidgetConfig,
        rabbitmq_url=settings.rabbitmq_url,
    )
    connections = ConnectionManager()
    callbacks = OperatorCallbacks(
        config=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        connections=connections,
        service_code=settings.service_code,
    )
    bridge = create_operator_bridge(
        config_provider=config_manager,
        repository=repository,
        token=settings.operator_tg_bot_token,
        on_operator_reply=callbacks.on_operator_reply,
        on_operator_release=callbacks.on_operator_release,
        proxy_url=settings.telegram_proxy_url,
        service_code=settings.service_code,
    )
    escalation_handler = EscalationHandler(
        repository=repository,
        bridge=bridge,
        service_code=settings.service_code,
    )
    escalation_consumer = EscalationConsumer(
        service_code=settings.service_code,
        rabbitmq_url=settings.rabbitmq_url,
        exchange_name=settings.rabbitmq_escalation_exchange,
        on_escalation=escalation_handler.on_escalation,
    )

    app.state.services = WidgetServices(
        config=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        bridge=bridge,
        connections=connections,
        service_code=settings.service_code,
    )

    # Регистрация в ai-runner обязательна: без конфига сервис не знает агента и текстов.
    await config_manager.start()
    await bridge.start()
    await escalation_consumer.start()
    try:
        yield
    finally:
        await escalation_consumer.stop()
        await bridge.stop()
        await config_manager.stop()
        await ai_runner.aclose()
        await engine.dispose()
        logger.info("web_chat_widget stopped", extra={"service_code": settings.service_code})


app = FastAPI(
    title="ai-runner web chat widget",
    version="0.1.0",
    lifespan=lifespan,
)
app.include_router(router)
