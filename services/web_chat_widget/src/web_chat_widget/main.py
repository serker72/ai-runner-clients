"""Точка входа сервиса ``web_chat_widget``: FastAPI приложение и фоновые задачи SDK."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ai_runner_client.config_manager import DynamicConfigManager
from ai_runner_client.db.base import create_session_factory
from ai_runner_client.escalation_consumer import EscalationConsumer
from ai_runner_client.escalation_timeout import EscalationTimeoutBroker, EscalationTimeoutMessage
from ai_runner_client.http_client import AiRunnerClient
from ai_runner_client.logging import configure_logging
from ai_runner_client.scenario_consumer import ScenarioEventConsumer
from ai_runner_client.scenario_manager import DynamicScenarioManager
from ai_runner_client.session_messages import SessionMessageRecorder
from ai_runner_client.settings import secret_value
from web_chat_widget.bridges import create_operator_bridge
from web_chat_widget.connection_manager import ConnectionManager
from web_chat_widget.env_settings import WebWidgetEnvSettings
from web_chat_widget.escalation_handler import EscalationHandler
from web_chat_widget.release import EscalationTimeoutHandler, create_release_use_case
from web_chat_widget.repository import ChatRepository
from web_chat_widget.routes import OperatorCallbacks, WidgetServices, router
from web_chat_widget.widget_config import WebWidgetConfig, configured_agent_ids, effective_timeout_minutes

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Поднимает логирование, БД, hot-reload конфига, консьюмеры эскалаций/таймеров и мост.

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
    messages = SessionMessageRecorder(core=ai_runner, service_code=settings.service_code)
    scenario_manager = DynamicScenarioManager(client=ai_runner)
    # Поздняя привязка: консьюмер таймеров ссылается на обработчик, который сам
    # ссылается на брокер — цикл разрывается присваиванием после сборки.
    timeout_handler_ref: list[EscalationTimeoutHandler] = []

    async def _on_timeout(message: EscalationTimeoutMessage) -> None:
        if timeout_handler_ref:
            await timeout_handler_ref[0].on_timeout(message)

    def _timeout_minutes() -> int | None:
        current = config_manager.current_config or WebWidgetConfig()
        return effective_timeout_minutes(current.escalation_timeout_minutes)

    async def _on_config_reloaded(config: WebWidgetConfig) -> None:
        if timeout_handler_ref:
            await timeout_handler_ref[0].apply_timeout_config(config.escalation_timeout_minutes)
        await scenario_manager.sync_agents(configured_agent_ids(config))

    config_manager = DynamicConfigManager[WebWidgetConfig](
        client=ai_runner,
        service_code=settings.service_code,
        display_name=settings.display_name,
        config_model=WebWidgetConfig,
        rabbitmq_url=settings.rabbitmq_url,
        on_reloaded=_on_config_reloaded,
    )
    connections = ConnectionManager()
    timeout_broker = EscalationTimeoutBroker(
        service_code=settings.service_code,
        rabbitmq_url=settings.rabbitmq_url,
        on_timeout=_on_timeout,
    )
    bridge = create_operator_bridge(
        config_provider=config_manager,
        repository=repository,
        token=settings.operator_tg_bot_token,
        on_operator_reply=lambda session_id, text: callbacks.on_operator_reply(session_id, text),
        on_operator_release=lambda session_id: callbacks.on_operator_release(session_id),
        proxy_url=settings.telegram_proxy_url,
        service_code=settings.service_code,
    )
    releaser = create_release_use_case(
        config=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        bridge=bridge,
        connections=connections,
        service_code=settings.service_code,
        messages=messages,
    )
    timeout_handler = EscalationTimeoutHandler(
        repository=repository,
        timer=timeout_broker,
        releaser=releaser,
        service_code=settings.service_code,
    )
    timeout_handler_ref.append(timeout_handler)
    callbacks = OperatorCallbacks(
        repository=repository,
        connections=connections,
        releaser=releaser,
        timer=timeout_broker,
        timeout_minutes=_timeout_minutes,
        service_code=settings.service_code,
        messages=messages,
    )
    escalation_handler = EscalationHandler(
        repository=repository,
        bridge=bridge,
        timer=timeout_broker,
        timeout_minutes=_timeout_minutes,
        service_code=settings.service_code,
        messages=messages,
    )
    escalation_consumer = EscalationConsumer(
        service_code=settings.service_code,
        rabbitmq_url=settings.rabbitmq_url,
        exchange_name=settings.rabbitmq_escalation_exchange,
        on_escalation=escalation_handler.on_escalation,
    )
    scenario_consumer = ScenarioEventConsumer(
        service_code=settings.service_code,
        rabbitmq_url=settings.rabbitmq_url,
        on_event=scenario_manager.handle_event,
    )

    app.state.services = WidgetServices(
        config=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        bridge=bridge,
        connections=connections,
        service_code=settings.service_code,
        releaser=releaser,
        timer=timeout_broker,
        messages=messages,
        scenarios=scenario_manager,
    )

    # Регистрация в ai-runner обязательна: без конфига сервис не знает агента и текстов.
    await timeout_broker.start()
    await config_manager.start()
    await bridge.start()
    await escalation_consumer.start()
    await scenario_consumer.start()
    # Таймеры не переживают перезапуск контейнера — восстанавливаем их из БД.
    await timeout_handler.apply_timeout_config(
        (config_manager.current_config or WebWidgetConfig()).escalation_timeout_minutes
    )
    try:
        yield
    finally:
        await scenario_consumer.stop()
        await escalation_consumer.stop()
        await bridge.stop()
        await timeout_broker.stop()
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
