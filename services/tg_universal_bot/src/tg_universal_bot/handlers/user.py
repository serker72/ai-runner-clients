"""Обработчики диалога пользователя с ИИ-агентом."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from tg_universal_bot.bot_config import AgentOption, TelegramBotConfig, agent_slug
from tg_universal_bot.formatting import format_operator_message
from tg_universal_bot.ports import AgentRunner, ConfigProvider, TelegramGateway
from tg_universal_bot.repository import SessionRepository, SessionSnapshot

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UserContext:
    """Идентификация пользователя Telegram для обработчиков."""

    user_id: int
    chat_id: int
    username: str | None = None
    full_name: str = ""


def build_session_id(service_code: str, user_id: int, agent: str) -> str:
    """``session_id`` в формате ``tg:<service_code>:<user_id>:<agent_slug>``."""
    return f"tg:{service_code}:{user_id}:{agent_slug(agent)}"


class UserHandlers:
    """``/start``, ``/switch``, выбор агента и маршрутизация сообщений."""

    def __init__(
        self,
        *,
        config_manager: ConfigProvider[TelegramBotConfig],
        repository: SessionRepository,
        ai_runner: AgentRunner,
        gateway: TelegramGateway,
        service_code: str,
    ) -> None:
        self._config_manager = config_manager
        self._repository = repository
        self._ai_runner = ai_runner
        self._gateway = gateway
        self._service_code = service_code

    @property
    def config(self) -> TelegramBotConfig:
        """Актуальный конфиг (значения по умолчанию, пока ``ai-runner`` не ответил)."""
        return self._config_manager.current_config or TelegramBotConfig()

    async def on_start(self, ctx: UserContext) -> None:
        """``/start``: приветствие либо клавиатура выбора агента."""
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.send_text(ctx.chat_id, config.maintenance_message)
            return
        session = await self._get_or_create(ctx, config)
        if session.is_escalated:
            logger.info(
                "dialog is escalated, /start answered by operator notice",
                extra={"session_id": session.session_id, "service_code": self._service_code},
            )
            await self._gateway.send_text(ctx.chat_id, config.escalation_user_notice)
            return
        if config.mode == "multi":
            await self._send_agent_choice(ctx, session.active_agent)
            return
        await self._gateway.send_text(ctx.chat_id, config.welcome_message)

    async def on_switch(self, ctx: UserContext) -> None:
        """``/switch``: смена агента (в режиме ``single`` — повторное приветствие)."""
        await self.on_start(ctx)

    async def on_agent_selected(self, ctx: UserContext, agent: str) -> bool:
        """Сохраняет выбранного агента и возвращает ``True`` при успехе."""
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.send_text(ctx.chat_id, config.maintenance_message)
            return False
        session = await self._get_or_create(ctx, config)
        if session.is_escalated:
            await self._gateway.send_text(ctx.chat_id, config.escalation_user_notice)
            return False
        session_id = build_session_id(self._service_code, ctx.user_id, agent)
        await self._repository.set_active_agent(user_id=ctx.user_id, agent=agent, session_id=session_id)
        logger.info(
            "active agent switched",
            extra={"session_id": session_id, "agent": agent, "service_code": self._service_code},
        )
        await self._gateway.send_text(ctx.chat_id, config.welcome_message)
        return True

    async def on_message(self, ctx: UserContext, text: str) -> None:
        """Входящее сообщение: пересылка оператору при эскалации либо ``/run``."""
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.send_text(ctx.chat_id, config.maintenance_message)
            return
        session = await self._get_or_create(ctx, config)

        if session.is_escalated:
            await self._forward_to_operator(session.chat_id, session.topic_id, text, config)
            return

        await self._gateway.send_typing(ctx.chat_id)
        try:
            response = await self._ai_runner.run_agent(
                session.active_agent,
                text,
                session.session_id,
                self._client_context(ctx),
            )
        except httpx.HTTPError:
            logger.exception(
                "ai-runner run failed",
                extra={"session_id": session.session_id, "agent": session.active_agent},
            )
            await self._gateway.send_text(ctx.chat_id, config.error_fallback_message)
            return

        if response.output:
            await self._gateway.send_text(ctx.chat_id, response.output)
        if response.escalated:
            await self._repository.set_escalated(session.session_id, is_escalated=True)
            logger.info(
                "session escalated by ai-runner",
                extra={"session_id": session.session_id, "agent": response.agent},
            )
            await self._gateway.send_text(ctx.chat_id, config.escalation_user_notice)

    async def _forward_to_operator(
        self,
        chat_id: int,
        topic_id: int | None,
        text: str,
        config: TelegramBotConfig,
    ) -> None:
        if config.operator_chat_id is None or topic_id is None:
            logger.warning("escalated session has no operator topic, message dropped")
            await self._gateway.send_text(chat_id, config.escalation_user_notice)
            return
        await self._gateway.send_text(
            config.operator_chat_id,
            format_operator_message(text),
            thread_id=topic_id,
        )

    async def _send_agent_choice(self, ctx: UserContext, selected: str) -> None:
        config = self.config
        agents = config.available_agents or [AgentOption(agent_name=config.default_agent, title=config.default_agent)]
        await self._gateway.send_agent_choice(
            ctx.chat_id,
            agents,
            text=f"{config.welcome_message}\n\nТекущий агент: {selected}. Выберите другого:",
        )

    async def _get_or_create(self, ctx: UserContext, config: TelegramBotConfig) -> SessionSnapshot:
        session_id = build_session_id(self._service_code, ctx.user_id, config.default_agent)
        return await self._repository.get_or_create_session(
            user_id=ctx.user_id,
            chat_id=ctx.chat_id,
            service_code=self._service_code,
            default_agent=config.default_agent,
            session_id=session_id,
        )

    def _client_context(self, ctx: UserContext) -> dict[str, Any]:
        return {
            "channel": "telegram",
            "service_code": self._service_code,
            "chat_id": ctx.chat_id,
            "user_id": ctx.user_id,
            "username": ctx.username,
            "full_name": ctx.full_name,
        }
