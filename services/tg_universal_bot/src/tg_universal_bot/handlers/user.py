"""Обработчики диалога пользователя с ИИ-агентом."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from ai_runner_client.escalation_release import ReleaseReason
from ai_runner_client.escalation_timeout import EscalationTimer
from ai_runner_client.scenario_engine import (
    EscalateAction,
    ScenarioEngine,
    ScenarioStepResult,
    filter_menu_buttons,
    format_escalation_summary,
    substitute_variables,
)
from ai_runner_client.scenarios import CachedAgentScenario, InputNode, MenuNode
from ai_runner_client.schemas import EscalationEvent
from ai_runner_client.session_messages import ESCALATION_EVENT_TEXT, escalation_correlation_id
from tg_universal_bot.bot_config import (
    AgentOption,
    TelegramBotConfig,
    resolve_agent_id,
    resolve_agent_name_by_id,
)
from tg_universal_bot.formatting import (
    format_agent_menu_text,
    format_assistant_message,
    format_escalation_card,
    format_topic_name,
    format_user_message,
)
from tg_universal_bot.handlers._common import send_html_with_fallback
from tg_universal_bot.handlers.operator import RELEASE_BUTTON_TEXT, release_callback_data
from tg_universal_bot.ports import (
    AgentRunner,
    ConfigProvider,
    ScenarioProvider,
    SessionMessages,
    TelegramGateway,
)
from tg_universal_bot.repository import SessionRepository, SessionSnapshot, build_session_id
from tg_universal_bot.scenario_renderer import TelegramScenarioRenderer

if TYPE_CHECKING:
    from tg_universal_bot.release import SessionReleaser

logger = logging.getLogger(__name__)

#: Префикс ``callback_data`` кнопки отмены вызова оператора.
CANCEL_CALLBACK_PREFIX = "cancel:"


def cancel_callback_data(session_id: str) -> str:
    """``callback_data`` кнопки «Вернуться к ассистенту»."""
    return f"{CANCEL_CALLBACK_PREFIX}{session_id}"


@dataclass(frozen=True, slots=True)
class UserContext:
    """Идентификация пользователя Telegram для обработчиков."""

    user_id: int
    chat_id: int
    username: str | None = None
    full_name: str = ""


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
        releaser: SessionReleaser | None = None,
        clock: Callable[[], datetime] | None = None,
        timer: EscalationTimer | None = None,
        timeout_minutes: Callable[[], int | None] | None = None,
        messages: SessionMessages | None = None,
        scenario_provider: ScenarioProvider | None = None,
    ) -> None:
        self._config_manager = config_manager
        self._repository = repository
        self._ai_runner = ai_runner
        self._gateway = gateway
        self._service_code = service_code
        self._releaser = releaser
        self._clock = clock or (lambda: datetime.now(UTC))
        self._timer = timer
        self._timeout_minutes = timeout_minutes or (lambda: None)
        self._messages = messages
        self._scenario_provider = scenario_provider
        self._scenario_engine = ScenarioEngine()
        self._scenario_renderer = TelegramScenarioRenderer(gateway)

    def get_scenario(self, agent_id: int) -> CachedAgentScenario | None:
        """Точка расширения: закэшированный сценарий агента из памяти (без I/O)."""
        if self._scenario_provider is None:
            return None
        return self._scenario_provider.get(agent_id)

    def _scenario_for_session(self, session: SessionSnapshot) -> CachedAgentScenario | None:
        """Сценарий текущего агента сессии (синхронно из памяти, без сети)."""
        if session.agent_id is None:
            return None
        return self.get_scenario(session.agent_id)

    @property
    def config(self) -> TelegramBotConfig:
        """Актуальный конфиг (значения по умолчанию, пока ``ai-runner`` не ответил)."""
        return self._config_manager.current_config or TelegramBotConfig()

    async def on_start(self, ctx: UserContext) -> None:
        """``/start``: приветствие либо клавиатура выбора агента.

        Если диалог всё ещё висит в эскалации, ``/start`` трактуется как явный
        отказ от ожидания оператора: тикет закрывается, сессия возвращается ИИ.
        """
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.send_text(ctx.chat_id, config.maintenance_message)
            return
        # Эскалацию снимаем ДО создания/обновления сессии: иначе кнопка и карточка
        # тикета останутся висеть, а topic_id будет уже потерян.
        await self._release_active_escalation(ctx)
        session = await self._get_or_create(ctx, config)
        session = await self._sync_agent_id(session, config)
        if config.mode == "multi":
            await self._send_agent_choice(ctx, session.active_agent)
            return
        cached = self._scenario_for_session(session)
        if cached is not None:
            await self._start_scenario(ctx, session, config, cached)
            return
        await self._gateway.send_text(ctx.chat_id, config.welcome_message)

    async def on_menu(self, ctx: UserContext) -> None:
        """``/menu``: запуск YAML-сценария текущего агента (или сообщение об его отсутствии)."""
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.send_text(ctx.chat_id, config.maintenance_message)
            return
        session = await self._get_or_create(ctx, config)
        session = await self._sync_agent_id(session, config)
        if session.is_escalated:
            await self._gateway.send_text(ctx.chat_id, "Диалог ведёт оператор. Дождитесь ответа или отправьте /start.")
            return
        cached = self._scenario_for_session(session)
        if cached is None:
            await self._gateway.send_text(ctx.chat_id, "У этого ассистента нет меню. Задайте вопрос в чате.")
            return
        await self._start_scenario(ctx, session, config, cached)

    async def on_switch(self, ctx: UserContext) -> None:
        """``/switch``: смена агента (в режиме ``single`` — повторное приветствие)."""
        await self.on_start(ctx)

    async def on_agent_selected(
        self,
        ctx: UserContext,
        agent: str,
        *,
        message_id: int | None = None,
    ) -> bool:
        """Сохраняет выбранного агента и возвращает ``True`` при успехе.

        Переключение доступно и во время эскалации другого агента: состояние
        эскалаций хранится поагентно и не блокирует смену специалиста.
        """
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.send_text(ctx.chat_id, config.maintenance_message)
            return False
        session = await self._get_or_create(ctx, config)
        agent_id = resolve_agent_id(config, agent)
        session_id = build_session_id(self._service_code, ctx.user_id, agent, agent_id)
        updated = await self._repository.set_active_agent(
            user_id=ctx.user_id,
            agent=agent,
            session_id=session_id,
            agent_id=agent_id,
        )
        # Повторный выбор текущего агента: меню уже актуально, редактировать нечего.
        if message_id is not None and session.active_agent != agent:
            await self._gateway.edit_agent_choice(
                ctx.chat_id,
                message_id,
                self._available_agents(config),
                text=self._agent_choice_text(config, agent),
                active_agent=agent,
            )
        logger.info(
            "active agent switched",
            extra={
                "session_id": session_id,
                "agent": agent,
                "agent_id": agent_id,
                "service_code": self._service_code,
            },
        )
        await self._gateway.send_text(ctx.chat_id, f"✅ Активный ассистент: {self._agent_title(config, agent)}")
        # Смена агента сбрасывает прежний прогресс сценария и запускает сценарий нового агента.
        if updated.scenario_state is not None:
            await self._repository.set_scenario_state(updated.session_id, None)
        cached = self._scenario_for_session(updated)
        if cached is not None:
            await self._start_scenario(ctx, updated, config, cached)
        return True

    async def on_message(
        self,
        ctx: UserContext,
        text: str,
        *,
        html_text: str | None = None,
        contact_phone: str | None = None,
    ) -> None:
        """Входящее сообщение: пересылка оператору при эскалации либо ``/run``.

        В ``ai-runner`` (агент или история) всегда уходит обычный ``text``;
        ``html_text`` используется только для форматирования пересылки оператору.
        При активном YAML-сценарии сообщение (и контакт телефона) обрабатывает
        ``ScenarioEngine``; в режиме ``ESCALATED`` сценарий сообщения не перехватывает.
        """
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.send_text(ctx.chat_id, config.maintenance_message)
            return
        session = await self._get_or_create(ctx, config)
        session = await self._sync_agent_id(session, config)

        if session.is_escalated:
            if await self._release_if_expired(session):
                refreshed = await self._repository.get_session_by_session_id(session.session_id)
                session = refreshed or session
            if session.is_escalated:
                await self._forward_to_operator(
                    session.chat_id,
                    session.topic_id,
                    text,
                    config,
                    escalation_id=session.last_escalation_id,
                    session_id=session.session_id,
                    html_text=html_text,
                )
                return

        if session.scenario_state is not None:
            cached = self._scenario_for_session(session)
            if cached is None:
                await self._repository.set_scenario_state(session.session_id, None)
            else:
                handled = await self._handle_scenario_message(
                    ctx,
                    session,
                    cached,
                    text,
                    contact_phone=contact_phone,
                    config=config,
                )
                if handled:
                    return

        await self._gateway.send_typing(ctx.chat_id)
        if session.agent_id is None:
            # Contract-фаза: привязка только по agent_id, fallback по имени убран.
            logger.error(
                "agent_id is not configured for active agent",
                extra={
                    "session_id": session.session_id,
                    "agent": session.active_agent,
                    "service_code": self._service_code,
                },
            )
            await self._gateway.send_text(ctx.chat_id, config.error_fallback_message)
            return
        try:
            response = await self._ai_runner.run_agent(
                session.agent_id,
                text,
                session.session_id,
                self._client_context(ctx),
            )
        except httpx.HTTPError:
            logger.exception(
                "ai-runner run failed",
                extra={
                    "session_id": session.session_id,
                    "agent": session.active_agent,
                    "agent_id": session.agent_id,
                },
            )
            await self._gateway.send_text(ctx.chat_id, config.error_fallback_message)
            return

        if response.output:
            for part in format_assistant_message(
                output=response.output,
                agent_name=session.active_agent if config.mode == "multi" else None,
            ):
                await self._gateway.send_html(ctx.chat_id, part)
        if response.escalated:
            await self._repository.set_escalated(session.session_id, is_escalated=True)
            logger.info(
                "session escalated by ai-runner",
                extra={"session_id": session.session_id, "agent": response.agent},
            )
            await self._send_escalation_notice(ctx.chat_id, session.session_id, config)

    async def on_user_cancel(
        self,
        ctx: UserContext,
        *,
        message_id: int | None = None,
        session_id: str | None = None,
    ) -> bool:
        """Отмена ожидания оператора по кнопке «Вернуться к ассистенту»."""
        config = self.config
        if not config.allow_user_cancel_escalation:
            logger.info(
                "user cancel is disabled by config",
                extra={"service_code": self._service_code, "user_id": ctx.user_id},
            )
            return False
        if session_id is not None:
            session = await self._repository.get_session_by_session_id(session_id)
            if session is None or session.user_id != ctx.user_id:
                return False
        else:
            session = await self._get_or_create(ctx, config)
        if not session.is_escalated:
            return False
        if message_id is not None and session.cancel_message_id != message_id:
            # Клавиатуру снимает notifier при release — ему нужен актуальный message_id.
            await self._repository.set_cancel_message_id(session.session_id, message_id)
        return await self._release(session.session_id, "user_cancel")

    async def on_scenario_button(
        self,
        ctx: UserContext,
        *,
        step_seq: int,
        button_index: int,
        callback_query_id: str,
    ) -> None:
        """Клик по кнопке сценарного меню (``callback_data = sc:<step_seq>:<index>``)."""
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.answer_callback(callback_query_id, config.maintenance_message)
            return
        session = await self._get_or_create(ctx, config)
        session = await self._sync_agent_id(session, config)
        if session.is_escalated:
            await self._gateway.answer_callback(callback_query_id, "Диалог ведёт оператор")
            return
        cached = self._scenario_for_session(session)
        state = session.scenario_state
        if cached is None or state is None:
            await self._gateway.answer_callback(callback_query_id, "Меню устарело, отправьте /menu")
            return
        if step_seq != state.step_seq:
            await self._gateway.answer_callback(callback_query_id, "Меню обновилось, выберите актуальный вариант")
            return
        node = cached.scenario.nodes.get(state.current_node_id)
        if not isinstance(node, MenuNode):
            await self._gateway.answer_callback(callback_query_id, "Меню устарело, отправьте /menu")
            return
        visible = filter_menu_buttons(node, "telegram")
        if button_index < 0 or button_index >= len(visible):
            await self._gateway.answer_callback(callback_query_id, "Меню обновилось, выберите актуальный вариант")
            return
        button = visible[button_index]
        result = self._scenario_engine.on_button_click(
            cached,
            state,
            button.id,
            channel="telegram",
            supported_flows=set(),
        )
        await self._gateway.answer_callback(callback_query_id)
        await self._render_scenario_result(ctx, session, result, config)

    async def on_scenario_cancel(
        self,
        ctx: UserContext,
        *,
        step_seq: int,
        callback_query_id: str,
    ) -> None:
        """Отмена ввода по inline-кнопке ``sc_cancel:<step_seq>``."""
        config = self.config
        if not self._config_manager.is_active:
            await self._gateway.answer_callback(callback_query_id, config.maintenance_message)
            return
        session = await self._get_or_create(ctx, config)
        session = await self._sync_agent_id(session, config)
        if session.is_escalated:
            await self._gateway.answer_callback(callback_query_id, "Диалог ведёт оператор")
            return
        cached = self._scenario_for_session(session)
        state = session.scenario_state
        if cached is None or state is None:
            await self._gateway.answer_callback(callback_query_id, "Меню устарело, отправьте /menu")
            return
        if step_seq != state.step_seq:
            await self._gateway.answer_callback(callback_query_id, "Меню обновилось, выберите актуальный вариант")
            return
        result = self._scenario_engine.on_cancel(
            cached,
            state,
            channel="telegram",
            supported_flows=set(),
        )
        await self._gateway.answer_callback(callback_query_id)
        await self._render_scenario_result(ctx, session, result, config)

    async def _start_scenario(
        self,
        ctx: UserContext,
        session: SessionSnapshot,
        config: TelegramBotConfig,
        cached: CachedAgentScenario,
    ) -> None:
        result = self._scenario_engine.start(cached, channel="telegram", supported_flows=set())
        await self._render_scenario_result(ctx, session, result, config)

    async def _render_scenario_result(
        self,
        ctx: UserContext,
        session: SessionSnapshot,
        result: ScenarioStepResult,
        config: TelegramBotConfig,
    ) -> None:
        """Сохраняет состояние сценария, рендерит шаги и выполняет терминальное действие."""
        if result.state is not None:
            await self._repository.set_scenario_state(session.session_id, result.state)
        elif session.scenario_state is not None:
            await self._repository.set_scenario_state(session.session_id, None)
        await self._scenario_renderer.render(ctx.chat_id, result)
        if isinstance(result.terminal_action, EscalateAction):
            await self._escalate_from_scenario(ctx, session, result.terminal_action, config)

    async def _handle_scenario_message(
        self,
        ctx: UserContext,
        session: SessionSnapshot,
        cached: CachedAgentScenario,
        text: str,
        *,
        contact_phone: str | None,
        config: TelegramBotConfig,
    ) -> bool:
        """Обрабатывает текстовое сообщение/контакт при активном сценарии.

        Возвращает ``True``, если сообщение обработано сценарием (в AI-чат не идёт).
        """
        state = session.scenario_state
        if state is None:
            return False
        node = cached.scenario.nodes.get(state.current_node_id)
        if node is None:
            result = self._scenario_engine.start(cached, channel="telegram", supported_flows=set())
            await self._render_scenario_result(ctx, session, result, config)
            return True

        if isinstance(node, InputNode):
            if contact_phone is not None and node.input_type == "phone":
                result = self._scenario_engine.on_input(
                    cached,
                    state,
                    contact_phone,
                    channel="telegram",
                    supported_flows=set(),
                )
            elif node.cancel_next is not None and text.strip().lower() in {"отмена", "cancel"}:
                result = self._scenario_engine.on_cancel(
                    cached,
                    state,
                    channel="telegram",
                    supported_flows=set(),
                )
            else:
                result = self._scenario_engine.on_input(
                    cached,
                    state,
                    text,
                    channel="telegram",
                    supported_flows=set(),
                )
            await self._render_scenario_result(ctx, session, result, config)
            return True

        if isinstance(node, MenuNode):
            telegram = node.channels.telegram if node.channels is not None else None
            layout = telegram.layout if telegram is not None else "inline"
            if layout == "reply":
                visible = filter_menu_buttons(node, "telegram")
                normalized = text.strip()
                for button in visible:
                    label = substitute_variables(button.text, state.variables).strip()
                    if label == normalized:
                        result = self._scenario_engine.on_button_click(
                            cached,
                            state,
                            button.id,
                            channel="telegram",
                            supported_flows=set(),
                        )
                        await self._render_scenario_result(ctx, session, result, config)
                        return True
                await self._gateway.send_text(ctx.chat_id, "Пожалуйста, выберите вариант с клавиатуры.")
                return True
            await self._gateway.send_text(
                ctx.chat_id,
                "Пожалуйста, выберите пункт меню выше или отправьте /menu для возврата.",
            )
            return True

        # Текущий узел не может быть интерактивным (message/builtin) — сбрасываем сценарий.
        await self._repository.set_scenario_state(session.session_id, None)
        return False

    async def _escalate_from_scenario(
        self,
        ctx: UserContext,
        session: SessionSnapshot,
        action: EscalateAction,
        config: TelegramBotConfig,
    ) -> None:
        """Инициация эскалации из терминального действия сценария.

        Эскалация создаётся прямым вызовом ``POST /api/v1/sessions/{session_id}/escalate``;
        ``run_agent`` при этом не используется. При успехе тикет сразу открывается
        в операторском чате (повторный ``EscalationEvent`` из RabbitMQ будет
        отброшен по ``last_escalation_id``).
        """
        if session.scenario_state is not None:
            await self._repository.set_scenario_state(session.session_id, None)
        if session.agent_id is None:
            logger.error(
                "agent_id is not configured for scenario escalation",
                extra={"session_id": session.session_id, "service_code": self._service_code},
            )
            await self._gateway.send_text(ctx.chat_id, config.error_fallback_message)
            return
        summary = format_escalation_summary(action)
        try:
            response = await self._ai_runner.escalate_session(
                session.session_id,
                agent_id=session.agent_id,
                reason=action.reason,
                urgency=action.urgency,
                summary=summary,
            )
        except httpx.HTTPError:
            logger.exception(
                "ai-runner scenario escalation failed",
                extra={
                    "session_id": session.session_id,
                    "agent": session.active_agent,
                    "agent_id": session.agent_id,
                },
            )
            await self._gateway.send_text(ctx.chat_id, config.error_fallback_message)
            return

        if response.already_escalated and session.is_escalated and session.last_escalation_id == response.escalation_id:
            logger.info(
                "duplicate scenario escalation ignored",
                extra={
                    "session_id": session.session_id,
                    "agent": session.active_agent,
                    "agent_id": session.agent_id,
                    "escalation_id": response.escalation_id,
                    "service_code": self._service_code,
                },
            )
            await self._send_escalation_notice(
                ctx.chat_id,
                session.session_id,
                config,
                remove_reply_keyboard=self._scenario_renderer.has_reply_keyboard(ctx.chat_id),
            )
            return

        event = EscalationEvent(
            escalation_id=response.escalation_id,
            session_id=session.session_id,
            service_code=self._service_code,
            agent_name=session.active_agent,
            urgency=response.urgency,
            reason=response.reason,
            summary=response.summary or None,
            client_context=self._client_context(ctx),
            escalated_at=response.created_at,
        )
        await self._open_escalation_ticket(ctx, session, event, config)
        logger.info(
            "session escalated by scenario",
            extra={
                "session_id": session.session_id,
                "agent": session.active_agent,
                "agent_id": session.agent_id,
                "escalation_id": response.escalation_id,
                "service_code": self._service_code,
            },
        )
        await self._send_escalation_notice(
            ctx.chat_id,
            session.session_id,
            config,
            remove_reply_keyboard=self._scenario_renderer.has_reply_keyboard(ctx.chat_id),
        )

    async def _open_escalation_ticket(
        self,
        ctx: UserContext,
        session: SessionSnapshot,
        event: EscalationEvent,
        config: TelegramBotConfig,
    ) -> None:
        """Открывает тикет в операторском чате/топике и фиксирует эскалацию в БД."""
        if config.operator_chat_id is None:
            logger.warning(
                "operator_chat_id is not configured, ticket is not delivered",
                extra={"session_id": session.session_id, "escalation_id": event.escalation_id},
            )
            expires_at = await self._repository.mark_escalated(
                session.session_id,
                topic_id=None,
                escalation_id=event.escalation_id,
                timeout_minutes=self._timeout_minutes(),
            )
            await self._schedule_escalation_timeout(session.session_id, event.escalation_id, expires_at)
            await self._save_escalation_event(session.session_id, event.escalation_id)
            return
        user_name = ctx.full_name.strip() or (f"@{ctx.username}" if ctx.username else f"user {session.session_id}")
        thread_id: int | None = None
        if config.use_forum_topics:
            if session.is_escalated and session.topic_id is not None:
                thread_id = session.topic_id
            else:
                thread_id = await self._gateway.create_topic(
                    config.operator_chat_id,
                    format_topic_name(event, user_name=user_name),
                )
        card_message_id = await self._gateway.send_card(
            config.operator_chat_id,
            format_escalation_card(event, user_name=user_name, username=ctx.username),
            thread_id=thread_id,
            callback_text=RELEASE_BUTTON_TEXT,
            callback_data=release_callback_data(session.session_id),
        )
        topic_id = thread_id if config.use_forum_topics else card_message_id
        expires_at = await self._repository.mark_escalated(
            session.session_id,
            topic_id=topic_id,
            escalation_id=event.escalation_id,
            timeout_minutes=self._timeout_minutes(),
        )
        await self._schedule_escalation_timeout(session.session_id, event.escalation_id, expires_at)
        await self._save_escalation_event(session.session_id, event.escalation_id)

    async def _schedule_escalation_timeout(
        self,
        session_id: str,
        escalation_id: int,
        expires_at: datetime | None,
    ) -> None:
        if expires_at is not None and self._timer is not None:
            await self._timer.schedule(
                session_id=session_id,
                escalation_id=escalation_id,
                expected_expires_at=expires_at,
            )

    async def _save_escalation_event(self, session_id: str, escalation_id: int) -> None:
        if self._messages is None:
            return
        await self._messages.save_system(
            session_id,
            ESCALATION_EVENT_TEXT,
            correlation_id=escalation_correlation_id(escalation_id),
        )

    async def _send_escalation_notice(
        self,
        chat_id: int,
        session_id: str,
        config: TelegramBotConfig,
        *,
        remove_reply_keyboard: bool = False,
    ) -> None:
        """Уведомление о переводе на оператора; при включённой опции — с кнопкой отмены."""
        if remove_reply_keyboard:
            await self._scenario_renderer.clear_reply_keyboard(chat_id, text=config.escalation_user_notice)
            return
        if not config.allow_user_cancel_escalation:
            await self._gateway.send_text(chat_id, config.escalation_user_notice)
            return
        message_id = await self._gateway.send_cancel_choice(
            chat_id,
            config.escalation_user_notice,
            callback_data=cancel_callback_data(session_id),
        )
        # Запоминаем сообщение с кнопкой: при release клавиатуру нужно снять.
        await self._repository.set_cancel_message_id(session_id, message_id)

    async def _release_active_escalation(self, ctx: UserContext) -> None:
        """Снимает активную эскалацию пользователя до пересоздания сессии."""
        session = await self._repository.get_session_by_user_id(ctx.user_id)
        if session is None or not session.is_escalated:
            return
        logger.info(
            "dialog is escalated, /start resets escalation",
            extra={"session_id": session.session_id, "service_code": self._service_code},
        )
        await self._release(session.session_id, "user_cancel")

    async def _release(self, session_id: str, reason: ReleaseReason) -> bool:
        """Освобождает сессию через общий юзкейс (``True`` — сделано этим вызовом)."""
        if self._releaser is None:  # pragma: no cover - зависит от wiring в main.py
            logger.warning("releaser is not configured", extra={"service_code": self._service_code})
            return False
        outcome = await self._releaser.release(session_id, reason)
        return outcome.released

    async def _release_if_expired(self, session: SessionSnapshot) -> bool:
        """Ленивая страховка: освобождает сессию, если срок автовозврата уже истёк."""
        expires_at = session.escalation_expires_at
        if expires_at is None or expires_at > self._clock():
            return False
        logger.info(
            "expired escalation released on incoming message",
            extra={
                "service_code": self._service_code,
                "session_id": session.session_id,
                "escalation_id": session.last_escalation_id,
            },
        )
        return await self._release(session.session_id, "timeout")

    async def _forward_to_operator(
        self,
        chat_id: int,
        topic_id: int | None,
        text: str,
        config: TelegramBotConfig,
        *,
        escalation_id: int | None = None,
        session_id: str | None = None,
        html_text: str | None = None,
    ) -> None:
        if config.operator_chat_id is None or topic_id is None:
            logger.warning("escalated session has no operator topic, message dropped")
            await self._gateway.send_text(chat_id, config.escalation_user_notice)
            return
        # В едином чате ``topic_id`` — id карточки, а не ``message_thread_id``.
        thread_id = topic_id if config.use_forum_topics else None
        await send_html_with_fallback(
            self._gateway,
            config.operator_chat_id,
            html_message=format_user_message(text, escalation_id=escalation_id, html_text=html_text),
            plain_message=format_user_message(text, escalation_id=escalation_id),
            thread_id=thread_id,
            log_context={
                "service_code": self._service_code,
                "session_id": session_id,
                "escalation_id": escalation_id,
                "thread_id": thread_id,
                "direction": "user_to_operator",
            },
        )
        if session_id is not None:
            # Сообщения, отправленные в обход /run, в историю ядра пишем сами.
            if self._messages is not None:
                await self._messages.save_user(
                    session_id,
                    text,
                    correlation_id=escalation_correlation_id(escalation_id),
                )
            expires_at = await self._repository.touch_activity(
                session_id,
                timeout_minutes=self._timeout_minutes(),
            )
            if expires_at is not None and self._timer is not None:
                await self._timer.schedule(
                    session_id=session_id,
                    escalation_id=escalation_id,
                    expected_expires_at=expires_at,
                )

    async def _send_agent_choice(self, ctx: UserContext, selected: str) -> None:
        config = self.config
        agents = self._available_agents(config)
        await self._gateway.send_agent_choice(
            ctx.chat_id,
            agents,
            text=self._agent_choice_text(config, selected),
            active_agent=selected,
        )

    def _agent_choice_text(self, config: TelegramBotConfig, selected: str) -> str:
        """HTML-текст меню выбора агента (общий для ``/start`` и переключения по кнопке)."""
        return format_agent_menu_text(
            welcome_message=config.welcome_message,
            agents=self._available_agents(config),
            selected=selected,
        )

    @staticmethod
    def _available_agents(config: TelegramBotConfig) -> list[AgentOption]:
        return config.available_agents or [AgentOption(agent_name=config.default_agent, title=config.default_agent)]

    @staticmethod
    def _agent_title(config: TelegramBotConfig, agent: str) -> str:
        for option in config.available_agents:
            if option.agent_name == agent:
                return option.title
        return agent

    async def _get_or_create(self, ctx: UserContext, config: TelegramBotConfig) -> SessionSnapshot:
        default_agent_id = resolve_agent_id(config, config.default_agent)
        session_id = build_session_id(self._service_code, ctx.user_id, config.default_agent, default_agent_id)
        return await self._repository.get_or_create_session(
            user_id=ctx.user_id,
            chat_id=ctx.chat_id,
            service_code=self._service_code,
            default_agent=config.default_agent,
            session_id=session_id,
            default_agent_id=default_agent_id,
        )

    async def _sync_agent_id(self, session: SessionSnapshot, config: TelegramBotConfig) -> SessionSnapshot:
        """Ленивое заполнение ``agent_id`` и синхронизация имени агента (Expand-фаза).

        Нужно для записей, созданных по старому конфигу, и для переименованных в
        ``ai-runner`` агентов: связь восстанавливается по имени (или уже есть по
        ``agent_id``), после чего закрепляется по ``agent_id`` и актуальному имени.
        """
        agent_id = session.agent_id if session.agent_id is not None else resolve_agent_id(config, session.active_agent)
        if agent_id is None:
            return session
        current_name = resolve_agent_name_by_id(config, agent_id)
        if session.agent_id == agent_id and (current_name is None or current_name == session.active_agent):
            return session
        refreshed = await self._repository.ensure_agent_id(
            session_id=session.session_id,
            agent_id=agent_id,
            agent_name=current_name,
        )
        return refreshed or session

    def _client_context(self, ctx: UserContext) -> dict[str, Any]:
        return {
            "channel": "telegram",
            "service_code": self._service_code,
            "chat_id": ctx.chat_id,
            "user_id": ctx.user_id,
            "username": ctx.username,
            "full_name": ctx.full_name,
        }
