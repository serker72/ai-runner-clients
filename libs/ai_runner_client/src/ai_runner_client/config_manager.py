"""Менеджер динамического конфига: саморегистрация, кэш и hot-reload через RabbitMQ."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import aio_pika
import httpx
from aio_pika import ExchangeType
from aio_pika.abc import AbstractConnection, AbstractIncomingMessage
from pydantic import BaseModel, SecretStr, ValidationError

from ai_runner_client.http_client import AiRunnerClient
from ai_runner_client.schemas import ClientConfigResponse, ConfigUpdatedEvent
from ai_runner_client.settings import secret_value

logger = logging.getLogger(__name__)

ConnectFactory = Callable[[str], Awaitable[AbstractConnection]]

DEFAULT_CONFIG_EXCHANGE = "clients.config_updated"


async def default_connect(url: str) -> AbstractConnection:
    """Соединение с RabbitMQ по умолчанию (подменяется в unit-тестах)."""
    return await aio_pika.connect_robust(url)


class DynamicConfigManager[T: BaseModel]:
    """Хранит актуальный конфиг сервиса и обновляет его по ``client.config_updated``."""

    def __init__(
        self,
        *,
        client: AiRunnerClient,
        service_code: str,
        display_name: str,
        config_model: type[T],
        rabbitmq_url: SecretStr | str,
        exchange_name: str = DEFAULT_CONFIG_EXCHANGE,
        connect: ConnectFactory | None = None,
        register_attempts: int = 5,
        register_backoff_seconds: float = 1.0,
        on_reloaded: Callable[[T], Awaitable[None]] | None = None,
    ) -> None:
        self.service_code = service_code
        self.display_name = display_name
        self.current_config: T | None = None
        self.is_active: bool = False
        self.config_version: int = 0

        self._on_reloaded = on_reloaded
        self._client = client
        self._config_model = config_model
        self._rabbitmq_url = secret_value(rabbitmq_url)
        self._exchange_name = exchange_name
        self._connect = connect or default_connect
        self._register_attempts = max(1, register_attempts)
        self._register_backoff_seconds = max(0.0, register_backoff_seconds)

        self._connection: AbstractConnection | None = None
        self._consumer_tag: str | None = None

    async def start(self) -> None:
        """Регистрирует клиента в ``ai-runner`` и подписывается на обновления конфига."""
        response = await self._register_with_backoff()
        config = self._apply(response)
        await self._notify_reloaded(config)

        self._connection = await self._connect(self._rabbitmq_url)
        channel = await self._connection.channel()
        exchange = await channel.declare_exchange(self._exchange_name, ExchangeType.TOPIC, durable=True)
        queue = await channel.declare_queue("", exclusive=True, auto_delete=True)
        await queue.bind(exchange, routing_key=self.service_code)
        self._consumer_tag = await queue.consume(self._on_message)
        logger.info(
            "config manager started",
            extra={"service_code": self.service_code, "config_version": self.config_version},
        )

    async def stop(self) -> None:
        """Закрывает AMQP-соединение (эксклюзивная очередь удаляется брокером)."""
        self._consumer_tag = None
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def refresh(self) -> T | None:
        """Перечитывает конфиг из ``ai-runner``; при невалидном ответе сохраняет предыдущий."""
        response = await self._client.get_client_config(self.service_code)
        try:
            candidate = self._config_model.model_validate(response.config)
        except ValidationError:
            logger.exception(
                "invalid config received, keeping previous valid version",
                extra={
                    "service_code": self.service_code,
                    "config_version": response.config_version,
                },
            )
            return None
        self.current_config = candidate
        self.is_active = response.is_active
        self.config_version = response.config_version
        logger.info(
            "config reloaded",
            extra={"service_code": self.service_code, "config_version": self.config_version},
        )
        await self._notify_reloaded(candidate)
        return candidate

    async def _notify_reloaded(self, config: T) -> None:
        """Вызывает сервисный хук после успешного применения конфига.

        Ошибка хука не должна откатывать уже применённый конфиг и приводить
        к повторной доставке сообщения из очереди.
        """
        if self._on_reloaded is None:
            return
        try:
            await self._on_reloaded(config)
        except Exception:
            logger.exception(
                "config reload hook failed",
                extra={"service_code": self.service_code, "config_version": self.config_version},
            )

    async def handle_update(self, event: ConfigUpdatedEvent) -> None:
        """Реакция на ``client.config_updated`` с дедупликацией по ``config_version``."""
        if event.config_version <= self.config_version and event.is_active == self.is_active:
            logger.info(
                "stale config notification ignored",
                extra={"service_code": self.service_code, "config_version": event.config_version},
            )
            return
        await self.refresh()

    async def _on_message(self, message: AbstractIncomingMessage) -> None:
        try:
            event = ConfigUpdatedEvent.model_validate_json(message.body)
        except ValidationError:
            logger.exception(
                "malformed config update payload, dropping message",
                extra={"service_code": self.service_code},
            )
            await message.nack(requeue=False)
            return
        try:
            await self.handle_update(event)
        except (httpx.HTTPError, OSError):
            logger.exception(
                "config update failed, requeueing",
                extra={"service_code": self.service_code, "config_version": event.config_version},
            )
            await message.nack(requeue=True)
            return
        await message.ack()

    async def _register_with_backoff(self) -> ClientConfigResponse:
        delay = self._register_backoff_seconds
        last_error: httpx.HTTPError | None = None
        for attempt in range(1, self._register_attempts + 1):
            try:
                return await self._client.register_client(
                    self.service_code,
                    self.display_name,
                    self._config_model,
                )
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == self._register_attempts:
                    break
                logger.warning(
                    "client registration failed, retrying",
                    extra={"service_code": self.service_code, "attempt": attempt},
                )
                await asyncio.sleep(delay)
                delay *= 2
        raise RuntimeError(f"cannot register client {self.service_code!r} in ai-runner") from last_error

    def _apply(self, response: ClientConfigResponse) -> T:
        config = self._config_model.model_validate(response.config)
        self.current_config = config
        self.is_active = response.is_active
        self.config_version = response.config_version
        return config
