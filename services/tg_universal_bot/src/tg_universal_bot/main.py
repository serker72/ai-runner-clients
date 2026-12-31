"""Точка входа сервиса ``tg_universal_bot``."""

from __future__ import annotations

import asyncio
import logging
import re

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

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
from ai_runner_client.telegram import create_telegram_bot
from tg_universal_bot.aiogram_gateway import AiogramGateway
from tg_universal_bot.bot_config import TelegramBotConfig, configured_agent_ids, effective_timeout_minutes
from tg_universal_bot.env_settings import TgBotEnvSettings
from tg_universal_bot.handlers import OperatorHandlers, UserContext, UserHandlers
from tg_universal_bot.handlers.operator import RELEASE_CALLBACK_PREFIX
from tg_universal_bot.handlers.user import CANCEL_CALLBACK_PREFIX
from tg_universal_bot.release import EscalationTimeoutHandler, create_release_use_case
from tg_universal_bot.repository import TgSessionRepository
from tg_universal_bot.scenario_renderer import (
    SCENARIO_CALLBACK_PREFIX,
    SCENARIO_CANCEL_PREFIX,
    parse_scenario_callback,
    parse_scenario_cancel,
)

logger = logging.getLogger(__name__)

AGENT_CALLBACK_PREFIX = "agent:"


def _user_context(message: Message) -> UserContext | None:
    if message.from_user is None:
        return None
    full_name = " ".join(part for part in (message.from_user.full_name,) if part).strip()
    return UserContext(
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        username=message.from_user.username,
        full_name=full_name,
    )


TICKET_ESCALATION_RE = re.compile(r"Тикет #(\d+)")

#: Краткие пометки вложений для сообщений без текста (нужны для непустого ``content``).
ATTACHMENT_LABELS: tuple[tuple[str, str], ...] = (
    ("photo", "[Фото]"),
    ("document", "[Файл]"),
    ("voice", "[Голосовое сообщение]"),
    ("audio", "[Аудио]"),
    ("video_note", "[Видеосообщение]"),
    ("video", "[Видео]"),
    ("sticker", "[Стикер]"),
    ("animation", "[GIF]"),
    ("location", "[Геолокация]"),
    ("contact", "[Контакт]"),
)


def extract_message_content(message: Message) -> str | None:
    """Текст сообщения для обработки: ``text``, ``caption`` или пометка типа вложения."""
    if message.text and message.text.strip():
        return message.text
    if message.caption and message.caption.strip():
        return message.caption
    for field_name, label in ATTACHMENT_LABELS:
        if getattr(message, field_name, None) is not None:
            return label
    return None


def extract_ticket_escalation_id(message: Message | None) -> int | None:
    """Номер тикета ``Тикет #N`` из текста или подписи сообщения (реплай оператора)."""
    if message is None:
        return None
    text = message.text or message.caption
    if not text:
        return None
    match = TICKET_ESCALATION_RE.search(text)
    return int(match.group(1)) if match is not None else None


def is_operator_chat_message(message: Message, config: TelegramBotConfig | None) -> bool:
    """Сообщение из операторского чата в формате, пригодном для ответа оператора.

    В режиме Forum Topics тикетом считается ветка (``message_thread_id``).
    В режиме единого чата оператор обязан ответить реплаем (``reply_to_message``)
    на карточку тикета или пересланное сообщение пользователя с номером тикета.
    Сообщения из любых других чатов и обычные сообщения без реплая — ``False``.
    """
    if config is None or config.operator_chat_id is None:
        return False
    if message.chat.id != config.operator_chat_id:
        return False
    if config.use_forum_topics:
        return message.message_thread_id is not None
    return message.reply_to_message is not None


def build_router(
    *,
    user_handlers: UserHandlers,
    operator_handlers: OperatorHandlers,
    config_manager: DynamicConfigManager[TelegramBotConfig],
) -> Router:
    """Собирает aiogram Router: сообщения операторов, личные сообщения клиентов и inline-кнопки."""
    router = Router(name="tg_universal_bot")

    @router.message(lambda message: is_operator_chat_message(message, config_manager.current_config))
    async def handle_operator_message(message: Message) -> None:
        if not message.text:
            return
        config = config_manager.current_config
        if config is None or config.operator_chat_id is None:  # pragma: no cover - отсечено фильтром выше
            return
        if config.use_forum_topics:
            topic_id = message.message_thread_id
            if topic_id is None:  # pragma: no cover - отсечено фильтром выше
                return
            await operator_handlers.on_operator_message(topic_id, message.text, html_text=message.html_text)
            return
        escalation_id = extract_ticket_escalation_id(message.reply_to_message)
        if escalation_id is None:
            logger.debug("operator message without ticket number ignored")
            return
        await operator_handlers.on_operator_ticket_reply(escalation_id, message.text, html_text=message.html_text)

    @router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
    async def handle_start(message: Message) -> None:
        ctx = _user_context(message)
        if ctx is not None:
            await user_handlers.on_start(ctx)

    @router.message(Command("switch"), F.chat.type == ChatType.PRIVATE)
    async def handle_switch(message: Message) -> None:
        ctx = _user_context(message)
        if ctx is not None:
            await user_handlers.on_switch(ctx)

    @router.message(Command("menu"), F.chat.type == ChatType.PRIVATE)
    async def handle_menu(message: Message) -> None:
        ctx = _user_context(message)
        if ctx is not None:
            await user_handlers.on_menu(ctx)

    @router.callback_query(F.data.startswith(SCENARIO_CALLBACK_PREFIX))
    async def handle_scenario_button(callback: CallbackQuery) -> None:
        if callback.data is None or callback.from_user is None or callback.message is None:
            await callback.answer()
            return
        parsed = parse_scenario_callback(callback.data)
        if parsed is None:
            await callback.answer()
            return
        step_seq, button_index = parsed
        ctx = UserContext(
            user_id=callback.from_user.id,
            chat_id=callback.message.chat.id,
            username=callback.from_user.username,
            full_name=callback.from_user.full_name,
        )
        await user_handlers.on_scenario_button(
            ctx,
            step_seq=step_seq,
            button_index=button_index,
            callback_query_id=callback.id,
        )

    @router.callback_query(F.data.startswith(SCENARIO_CANCEL_PREFIX))
    async def handle_scenario_cancel(callback: CallbackQuery) -> None:
        if callback.data is None or callback.from_user is None or callback.message is None:
            await callback.answer()
            return
        step_seq = parse_scenario_cancel(callback.data)
        if step_seq is None:
            await callback.answer()
            return
        ctx = UserContext(
            user_id=callback.from_user.id,
            chat_id=callback.message.chat.id,
            username=callback.from_user.username,
            full_name=callback.from_user.full_name,
        )
        await user_handlers.on_scenario_cancel(
            ctx,
            step_seq=step_seq,
            callback_query_id=callback.id,
        )

    @router.callback_query(F.data.startswith(AGENT_CALLBACK_PREFIX))
    async def handle_agent_choice(callback: CallbackQuery) -> None:
        if callback.data is None or callback.from_user is None or callback.message is None:
            await callback.answer()
            return
        agent = callback.data[len(AGENT_CALLBACK_PREFIX) :]
        ctx = UserContext(
            user_id=callback.from_user.id,
            chat_id=callback.message.chat.id,
            username=callback.from_user.username,
            full_name=callback.from_user.full_name,
        )
        await user_handlers.on_agent_selected(ctx, agent, message_id=callback.message.message_id)
        await callback.answer()

    @router.callback_query(F.data.startswith(RELEASE_CALLBACK_PREFIX))
    async def handle_release(callback: CallbackQuery) -> None:
        if callback.data is None or callback.message is None:
            await callback.answer()
            return
        session_id = callback.data[len(RELEASE_CALLBACK_PREFIX) :]
        await operator_handlers.on_release(
            session_id,
            message_id=callback.message.message_id,
            callback_query_id=callback.id,
        )

    @router.callback_query(F.data.startswith(CANCEL_CALLBACK_PREFIX))
    async def handle_user_cancel(callback: CallbackQuery) -> None:
        if callback.data is None or callback.from_user is None or callback.message is None:
            await callback.answer()
            return
        session_id = callback.data[len(CANCEL_CALLBACK_PREFIX) :]
        ctx = UserContext(
            user_id=callback.from_user.id,
            chat_id=callback.message.chat.id,
            username=callback.from_user.username,
            full_name=callback.from_user.full_name,
        )
        released = await user_handlers.on_user_cancel(
            ctx,
            message_id=callback.message.message_id,
            session_id=session_id,
        )
        await callback.answer("Диалог возвращён ассистенту" if released else "Ожидание оператора уже завершено")

    @router.message(F.chat.type == ChatType.PRIVATE)
    async def handle_user_message(message: Message) -> None:
        content = extract_message_content(message)
        contact_phone = message.contact.phone_number if message.contact is not None else None
        if content is None and contact_phone is None:
            return
        ctx = _user_context(message)
        if ctx is not None:
            await user_handlers.on_message(
                ctx,
                content or "",
                html_text=message.html_text,
                contact_phone=contact_phone,
            )

    return router


def build_bot(settings: TgBotEnvSettings) -> Bot:
    """Создаёт клиент Bot API; прокси (``TELEGRAM_PROXY_URL``) применяется точечно."""
    return create_telegram_bot(
        secret_value(settings.telegram_bot_token),
        proxy_url=settings.telegram_proxy_url,
    )


async def run() -> None:
    """Запускает бота, hot-reload конфига и консьюмер эскалаций."""
    settings = TgBotEnvSettings()
    configure_logging(
        settings.log_level,
        settings.app_log_format,
        service_code=settings.service_code,
    )
    logger.info("starting tg_universal_bot", extra={"service_code": settings.service_code})

    engine, session_factory = create_session_factory(secret_value(settings.database_url))
    repository = TgSessionRepository(session_factory)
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
        current = config_manager.current_config or TelegramBotConfig()
        return effective_timeout_minutes(current.escalation_timeout_minutes)

    async def _on_config_reloaded(config: TelegramBotConfig) -> None:
        if timeout_handler_ref:
            await timeout_handler_ref[0].apply_timeout_config(config.escalation_timeout_minutes)
        await scenario_manager.sync_agents(configured_agent_ids(config))

    config_manager = DynamicConfigManager[TelegramBotConfig](
        client=ai_runner,
        service_code=settings.service_code,
        display_name=settings.display_name,
        config_model=TelegramBotConfig,
        rabbitmq_url=settings.rabbitmq_url,
        on_reloaded=_on_config_reloaded,
    )
    bot = build_bot(settings)
    gateway = AiogramGateway(bot)
    timeout_broker = EscalationTimeoutBroker(
        service_code=settings.service_code,
        rabbitmq_url=settings.rabbitmq_url,
        on_timeout=_on_timeout,
    )
    releaser = create_release_use_case(
        config=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        gateway=gateway,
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

    user_handlers = UserHandlers(
        config_manager=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        gateway=gateway,
        service_code=settings.service_code,
        releaser=releaser,
        timer=timeout_broker,
        timeout_minutes=_timeout_minutes,
        messages=messages,
        scenario_provider=scenario_manager,
    )
    operator_handlers = OperatorHandlers(
        config_manager=config_manager,
        repository=repository,
        ai_runner=ai_runner,
        gateway=gateway,
        service_code=settings.service_code,
        releaser=releaser,
        timer=timeout_broker,
        timeout_minutes=_timeout_minutes,
        messages=messages,
    )
    escalation_consumer = EscalationConsumer(
        service_code=settings.service_code,
        rabbitmq_url=settings.rabbitmq_url,
        exchange_name=settings.rabbitmq_escalation_exchange,
        on_escalation=operator_handlers.handle_escalation,
    )
    scenario_consumer = ScenarioEventConsumer(
        service_code=settings.service_code,
        rabbitmq_url=settings.rabbitmq_url,
        on_event=scenario_manager.handle_event,
    )

    dispatcher = Dispatcher()
    dispatcher.include_router(
        build_router(
            user_handlers=user_handlers,
            operator_handlers=operator_handlers,
            config_manager=config_manager,
        )
    )

    await timeout_broker.start()
    await config_manager.start()
    await escalation_consumer.start()
    await scenario_consumer.start()
    # Таймеры живут только в RabbitMQ — после рестарта восстанавливаем их из БД.
    await timeout_handler.apply_timeout_config(
        (config_manager.current_config or TelegramBotConfig()).escalation_timeout_minutes
    )
    try:
        await dispatcher.start_polling(bot)
    finally:
        await scenario_consumer.stop()
        await escalation_consumer.stop()
        await timeout_broker.stop()
        await config_manager.stop()
        await ai_runner.aclose()
        await bot.session.close()
        await engine.dispose()
        logger.info("tg_universal_bot stopped", extra={"service_code": settings.service_code})


def main() -> None:
    try:
        asyncio.run(run())
    except (KeyboardInterrupt, SystemExit):  # pragma: no cover - штатная остановка контейнера
        logger.info("tg_universal_bot interrupted")


if __name__ == "__main__":  # pragma: no cover
    main()
