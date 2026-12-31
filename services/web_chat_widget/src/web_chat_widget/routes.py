"""HTTP- и WebSocket-маршруты веб-виджета."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, cast

import httpx
from fastapi import APIRouter, Query, Request, WebSocket, WebSocketDisconnect
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, JSONResponse, Response

from ai_runner_client.escalation_timeout import EscalationTimer
from ai_runner_client.scenario_engine import (
    EscalateAction,
    ScenarioEngine,
    ScenarioStepResult,
    filter_menu_buttons,
    format_escalation_summary,
)
from ai_runner_client.scenarios import CachedAgentScenario, InputNode, MenuNode
from ai_runner_client.schemas import EscalationEvent
from ai_runner_client.session_messages import ESCALATION_EVENT_TEXT, escalation_correlation_id
from web_chat_widget.bridges.base import OperatorBridge
from web_chat_widget.connection_manager import ConnectionManager
from web_chat_widget.payloads import (
    escalation_state_payload,
    message_payload,
    notice_payload,
    scenario_payload,
)
from web_chat_widget.ports import AgentRunner, ConfigProvider, ScenarioProvider, SessionMessages
from web_chat_widget.release import SessionReleaser
from web_chat_widget.repository import ChatRepository, SessionSnapshot
from web_chat_widget.widget_config import WebWidgetConfig, effective_timeout_minutes

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
WIDGET_SCRIPT = STATIC_DIR / "widget.js"
DEMO_PAGE = STATIC_DIR / "demo.html"

ORIGIN_STATUS_CODE = 4403
DEFAULT_VISITOR_NAME = "Посетитель сайта"

router = APIRouter()


@dataclass(frozen=True, slots=True)
class WidgetServices:
    """Зависимости маршрутов, созданные в ``lifespan`` приложения."""

    config: ConfigProvider[WebWidgetConfig]
    repository: ChatRepository
    ai_runner: AgentRunner
    bridge: OperatorBridge
    connections: ConnectionManager
    service_code: str
    releaser: SessionReleaser
    timer: EscalationTimer | None = None
    messages: SessionMessages | None = None
    scenarios: ScenarioProvider | None = None
    scenario_engine: ScenarioEngine = field(default_factory=ScenarioEngine)

    def current_config(self) -> WebWidgetConfig:
        """Актуальный конфиг; значения по умолчанию, пока ``ai-runner`` не ответил."""
        return self.config.current_config or WebWidgetConfig()

    def timeout_minutes(self) -> int | None:
        """Нормализованный таймаут автовозврата (``None`` — выключен)."""
        return effective_timeout_minutes(self.current_config().escalation_timeout_minutes)


def get_services(request: Request) -> WidgetServices:
    """Достаёт ``WidgetServices`` из состояния приложения."""
    return cast(WidgetServices, request.app.state.services)


def origin_allowed(allowed_origins: list[str], origin: str | None) -> bool:
    """Проверяет ``Origin`` по ``config.allowed_origins`` (``*`` разрешает всех)."""
    if not origin or "*" in allowed_origins:
        return True
    return origin in allowed_origins


def _with_cors(response: Response, origin: str | None) -> Response:
    """Проставляет заголовки CORS для встраивания виджета на сторонний сайт."""
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
    return response


class OperatorCallbacks:
    """Колбэки моста: ответ оператора и возврат диалога ассистенту."""

    def __init__(
        self,
        *,
        repository: ChatRepository,
        connections: ConnectionManager,
        releaser: SessionReleaser,
        timer: EscalationTimer | None = None,
        timeout_minutes: Callable[[], int | None] | None = None,
        service_code: str,
        messages: SessionMessages | None = None,
    ) -> None:
        self._repository = repository
        self._connections = connections
        self._releaser = releaser
        self._timer = timer
        self._timeout_minutes = timeout_minutes or (lambda: None)
        self._service_code = service_code
        self._messages = messages

    async def on_operator_reply(self, session_id: str, text: str) -> None:
        """Сохраняет ответ оператора, пушит его в сокеты и продлевает ожидание."""
        try:
            saved = await self._repository.add_message(session_id, role="operator", content=text)
        except LookupError:
            logger.warning(
                "operator reply for unknown session dropped",
                extra={"session_id": session_id, "service_code": self._service_code},
            )
            return
        delivered = await self._connections.send(session_id, message_payload(saved))
        await self._save_operator_reply(session_id, text)
        await self._extend_escalation(session_id)
        logger.info(
            "operator reply delivered",
            extra={
                "session_id": session_id,
                "service_code": self._service_code,
                "delivered": delivered,
            },
        )

    async def on_operator_release(self, session_id: str) -> bool:
        """Возвращает диалог ассистенту по инициативе оператора (``True`` — сделано сейчас)."""
        outcome = await self._releaser.release(session_id, "operator")
        return outcome.released

    async def _save_operator_reply(self, session_id: str, text: str) -> None:
        """Реплика оператора в истории диалога ``ai-runner`` (best-effort)."""
        if self._messages is None:
            return
        session = await self._repository.get_session(session_id)
        await self._messages.save_operator(
            session_id,
            text,
            correlation_id=escalation_correlation_id(session.last_escalation_id if session else None),
        )

    async def _extend_escalation(self, session_id: str) -> None:
        """Пересчитывает срок автовозврата после ответа оператора и переставляет таймер."""
        expires_at = await self._repository.touch_escalation(
            session_id,
            timeout_minutes=self._timeout_minutes(),
        )
        if self._timer is None or expires_at is None:
            return
        session = await self._repository.get_session(session_id)
        await self._timer.schedule(
            session_id=session_id,
            escalation_id=session.last_escalation_id if session is not None else None,
            expected_expires_at=expires_at,
        )


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    """Готовность сервиса: процесс жив и знает актуальный конфиг."""
    services = get_services(request)
    return {
        "status": "ok",
        "service_code": services.service_code,
        "is_active": services.config.is_active,
        "config_version": getattr(services.config, "config_version", None),
        "active_sessions": services.connections.active_sessions,
    }


@router.get("/widget/config")
async def widget_config(request: Request) -> Response:
    """Публичная часть ``WebWidgetConfig`` с проверкой ``Origin``."""
    services = get_services(request)
    config = services.current_config()
    origin = request.headers.get("origin")
    if not origin_allowed(config.allowed_origins, origin):
        logger.warning(
            "widget config request from disallowed origin",
            extra={"service_code": services.service_code, "origin": origin},
        )
        return JSONResponse({"detail": "origin is not allowed"}, status_code=403)

    payload: dict[str, Any] = {
        "service_code": services.service_code,
        "widget_title": config.widget_title,
        "accent_color": config.accent_color,
        "welcome_message": config.welcome_message,
        "maintenance_message": config.maintenance_message,
        "escalation_user_notice": config.escalation_user_notice,
        "release_user_notice": config.release_user_notice,
        "allow_user_cancel_escalation": config.allow_user_cancel_escalation,
        "user_cancel_notice": config.user_cancel_notice,
        "timeout_release_notice": config.timeout_release_notice,
        "timeout_release_notice_after_reply": config.timeout_release_notice_after_reply,
        "is_active": services.config.is_active,
    }
    response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
    return _with_cors(response, origin)


@router.get("/widget.js")
async def widget_script(request: Request) -> Response:
    """Отдаёт встраиваемый скрипт виджета (Shadow DOM + WebSocket)."""
    services = get_services(request)
    origin = request.headers.get("origin")
    if not origin_allowed(services.current_config().allowed_origins, origin):
        return JSONResponse({"detail": "origin is not allowed"}, status_code=403)
    response = FileResponse(WIDGET_SCRIPT, media_type="application/javascript")
    response.headers["Cache-Control"] = "no-store"
    return _with_cors(response, origin)


@router.get("/demo")
async def demo() -> Response:
    """Локальная демо-страница для ручной проверки виджета."""
    return FileResponse(DEMO_PAGE, media_type="text/html")


@router.post("/api/sessions/{session_id}/cancel-escalation")
async def cancel_escalation(
    request: Request,
    session_id: Annotated[str, PathParam(min_length=1, max_length=255)],
) -> Response:
    """Ручная отмена ожидания оператора: тот же сценарий, что и кадр ``cancel_escalation``.

    Проверка прав идентична остальным публичным эндпоинтам виджета — ``Origin``
    по ``config.allowed_origins``; отдельного секрета у сессии нет.
    """
    services = get_services(request)
    config = services.current_config()
    origin = request.headers.get("origin")
    if not origin_allowed(config.allowed_origins, origin):
        logger.warning(
            "cancel-escalation request from disallowed origin",
            extra={"service_code": services.service_code, "origin": origin},
        )
        return JSONResponse({"detail": "origin is not allowed"}, status_code=403)
    if not config.allow_user_cancel_escalation:
        return JSONResponse({"detail": "user cancel is disabled"}, status_code=403)

    outcome = await services.releaser.release(session_id, "user_cancel")
    response = JSONResponse({"session_id": session_id, "status": outcome.status})
    return _with_cors(response, origin)


@router.websocket("/ws/chat")
async def chat(
    websocket: WebSocket,
    session_id: Annotated[str, Query(min_length=1, max_length=255)],
) -> None:
    """Диалог посетителя: история, сообщения пользователя и ответы ассистента."""
    services = cast(WidgetServices, websocket.app.state.services)
    config = services.current_config()
    origin = websocket.headers.get("origin")
    if not origin_allowed(config.allowed_origins, origin):
        logger.warning(
            "websocket connection from disallowed origin rejected",
            extra={"service_code": services.service_code, "origin": origin},
        )
        await websocket.close(code=ORIGIN_STATUS_CODE)
        return

    await websocket.accept()
    session = await services.repository.get_or_create_session(
        session_id,
        service_code=services.service_code,
        visitor_name=websocket.query_params.get("visitor_name"),
        page_url=websocket.query_params.get("page_url"),
        agent_id=config.default_agent_id,
    )
    await services.connections.connect(session_id, websocket)
    logger.info(
        "websocket connected",
        extra={"session_id": session_id, "service_code": services.service_code},
    )

    try:
        await _send_history(websocket, services.repository, session, config, services.config.is_active)
        if not session.is_escalated:
            await _start_scenario(services, session)
        while True:
            payload = await _receive(websocket)
            frame_type = payload.get("type")
            if frame_type == "cancel_escalation":
                await _handle_cancel_escalation(services, session_id)
                continue
            if frame_type == "scenario_button":
                await _handle_scenario_button(services, session_id, payload)
                continue
            if frame_type == "scenario_input":
                text = _extract_text(payload)
                if text is not None:
                    await _handle_scenario_input(services, session_id, text)
                continue
            if frame_type == "scenario_cancel":
                await _handle_scenario_cancel(services, session_id)
                continue
            if frame_type == "scenario_menu":
                await _handle_scenario_menu(services, session_id)
                continue
            text = _extract_text(payload)
            if text is None:
                continue
            await _handle_user_message(services, session_id, text)
    except WebSocketDisconnect:
        logger.info(
            "websocket disconnected",
            extra={"session_id": session_id, "service_code": services.service_code},
        )
    finally:
        await services.connections.disconnect(session_id, websocket)


async def _receive(websocket: WebSocket) -> dict[str, Any]:
    """Читает JSON-кадр; невалидный JSON не рвёт соединение."""
    try:
        payload = await websocket.receive_json()
    except json.JSONDecodeError:
        await websocket.send_json(notice_payload("Некорректный формат сообщения.", level="error"))
        return {}
    if not isinstance(payload, dict):
        return {}
    return payload


def _extract_text(payload: dict[str, Any]) -> str | None:
    """Достаёт текст сообщения пользователя из кадра ``{"type": "message", "text": ...}``."""
    text = payload.get("text")
    if not isinstance(text, str):
        return None
    text = text.strip()
    return text or None


async def _release_expired_escalation(services: WidgetServices, session: SessionSnapshot) -> bool:
    """Ленивая страховка: освобождает сессию, если срок автовозврата уже истёк.

    Нужна на случай, когда сообщение из DLX ещё не обработано, а посетитель уже
    пишет: реплика должна уйти ассистенту, а не в неактуальный тред оператора.
    """
    expires_at = session.escalation_expires_at
    if not session.is_escalated or expires_at is None:
        return False
    if expires_at > datetime.now(UTC):
        return False
    logger.info(
        "expired escalation released on incoming message",
        extra={
            "service_code": services.service_code,
            "session_id": session.session_id,
            "escalation_id": session.last_escalation_id,
        },
    )
    outcome = await services.releaser.release(session.session_id, "timeout")
    return outcome.released


async def _handle_cancel_escalation(services: WidgetServices, session_id: str) -> None:
    """Отмена ожидания оператора по инициативе посетителя (кадр ``cancel_escalation``)."""
    if not services.current_config().allow_user_cancel_escalation:
        logger.info(
            "user cancel is disabled by config",
            extra={"service_code": services.service_code, "session_id": session_id},
        )
        await services.connections.send(
            session_id,
            notice_payload("Отмена вызова оператора отключена.", level="warning"),
        )
        return
    await services.releaser.release(session_id, "user_cancel")


def _scenario_for_session(
    services: WidgetServices,
    session: SessionSnapshot,
    config: WebWidgetConfig,
) -> CachedAgentScenario | None:
    """Сценарий агента сессии синхронно из памяти (без сетевых запросов)."""
    if services.scenarios is None:
        return None
    agent_id = session.agent_id if session.agent_id is not None else config.default_agent_id
    if agent_id is None:
        return None
    return services.scenarios.get(agent_id)


async def _send_scenario_result(
    services: WidgetServices,
    session: SessionSnapshot,
    cached: CachedAgentScenario | None,
    result: ScenarioStepResult,
) -> None:
    """Сохраняет состояние сценария, отправляет UI-кадр и обрабатывает терминальное действие."""
    if result.state is not None:
        await services.repository.set_scenario_state(session.session_id, result.state)
    elif session.scenario_state is not None:
        await services.repository.set_scenario_state(session.session_id, None)
    payload = scenario_payload(result, cached=cached, has_scenario=cached is not None)
    await services.connections.send(session.session_id, payload)
    if isinstance(result.terminal_action, EscalateAction):
        await _escalate_from_scenario(services, session, result.terminal_action)


async def _start_scenario(services: WidgetServices, session: SessionSnapshot) -> bool:
    """Запускает YAML-сценарий агента, если он настроен (``True`` — запущен)."""
    config = services.current_config()
    cached = _scenario_for_session(services, session, config)
    if cached is None:
        return False
    result = services.scenario_engine.start(cached, channel="web", supported_flows=set())
    await _send_scenario_result(services, session, cached, result)
    return True


async def _handle_scenario_button(
    services: WidgetServices,
    session_id: str,
    payload: dict[str, Any],
) -> None:
    """Клик по кнопке сценарного меню виджета (``button_id`` + ``step_seq``)."""
    button_id = payload.get("button_id")
    step_seq = payload.get("step_seq")
    if not isinstance(button_id, str) or not isinstance(step_seq, int):
        return
    session = await services.repository.get_session(session_id)
    if session is None:
        return
    if session.is_escalated:
        await services.connections.send(session_id, notice_payload("Диалог ведёт оператор.", level="info"))
        return
    config = services.current_config()
    cached = _scenario_for_session(services, session, config)
    state = session.scenario_state
    if cached is None or state is None:
        await services.connections.send(
            session_id,
            notice_payload("Меню устарело. Откройте меню заново.", level="info"),
        )
        return
    if step_seq != state.step_seq:
        await services.connections.send(
            session_id,
            notice_payload("Меню обновилось, выберите актуальный вариант.", level="info"),
        )
        return
    node = cached.scenario.nodes.get(state.current_node_id)
    if not isinstance(node, MenuNode):
        await services.connections.send(
            session_id,
            notice_payload("Меню устарело. Откройте меню заново.", level="info"),
        )
        return
    visible_ids = {button.id for button in filter_menu_buttons(node, "web")}
    if button_id not in visible_ids:
        await services.connections.send(
            session_id,
            notice_payload("Меню обновилось, выберите актуальный вариант.", level="info"),
        )
        return
    result = services.scenario_engine.on_button_click(
        cached,
        state,
        button_id,
        channel="web",
        supported_flows=set(),
    )
    await _send_scenario_result(services, session, cached, result)


async def _handle_scenario_input(services: WidgetServices, session_id: str, text: str) -> None:
    """Ввод значения для узла ``input`` активного сценария."""
    session = await services.repository.get_session(session_id)
    if session is None:
        return
    if session.is_escalated:
        await _handle_user_message(services, session_id, text)
        return
    config = services.current_config()
    cached = _scenario_for_session(services, session, config)
    state = session.scenario_state
    if cached is None or state is None:
        await _handle_user_message(services, session_id, text)
        return
    node = cached.scenario.nodes.get(state.current_node_id)
    if not isinstance(node, InputNode):
        await services.connections.send(session_id, notice_payload("Сейчас ввод не ожидается.", level="info"))
        return
    result = services.scenario_engine.on_input(
        cached,
        state,
        text,
        channel="web",
        supported_flows=set(),
    )
    await _send_scenario_result(services, session, cached, result)


async def _handle_scenario_cancel(services: WidgetServices, session_id: str) -> None:
    """Отмена ввода в активном сценарии."""
    session = await services.repository.get_session(session_id)
    if session is None or session.is_escalated:
        return
    config = services.current_config()
    cached = _scenario_for_session(services, session, config)
    state = session.scenario_state
    if cached is None or state is None:
        return
    result = services.scenario_engine.on_cancel(
        cached,
        state,
        channel="web",
        supported_flows=set(),
    )
    await _send_scenario_result(services, session, cached, result)


async def _handle_scenario_menu(services: WidgetServices, session_id: str) -> None:
    """Возврат в главное меню сценария по кнопке «Меню»."""
    session = await services.repository.get_session(session_id)
    if session is None:
        return
    if session.is_escalated:
        await services.connections.send(session_id, notice_payload("Диалог ведёт оператор.", level="info"))
        return
    config = services.current_config()
    cached = _scenario_for_session(services, session, config)
    if cached is None:
        await services.connections.send(
            session_id,
            notice_payload("У ассистента нет меню. Задайте вопрос в чате.", level="info"),
        )
        return
    result = services.scenario_engine.start(cached, channel="web", supported_flows=set())
    await _send_scenario_result(services, session, cached, result)


async def _escalate_from_scenario(
    services: WidgetServices,
    session: SessionSnapshot,
    action: EscalateAction,
) -> None:
    """Инициация эскалации из терминального действия сценария.

    Эскалация создаётся прямым вызовом ``POST /api/v1/sessions/{session_id}/escalate``;
    ``run_agent`` при этом не используется. Локальная сессия переводится в
    ``ESCALATED`` с полученным ``escalation_id``, а повторный ``EscalationEvent``
    из RabbitMQ отбрасывается по ``last_escalation_id``.
    """
    config = services.current_config()
    if session.scenario_state is not None:
        await services.repository.set_scenario_state(session.session_id, None)
    agent_id = session.agent_id if session.agent_id is not None else config.default_agent_id
    if agent_id is None:
        logger.error(
            "default_agent_id is not configured for scenario escalation",
            extra={"session_id": session.session_id, "service_code": services.service_code},
        )
        await services.connections.send(
            session.session_id,
            notice_payload(config.error_fallback_message, level="error"),
        )
        return
    summary = format_escalation_summary(action)
    try:
        response = await services.ai_runner.escalate_session(
            session.session_id,
            agent_id=agent_id,
            reason=action.reason,
            urgency=action.urgency,
            summary=summary,
        )
    except httpx.HTTPError:
        logger.exception(
            "ai-runner scenario escalation failed",
            extra={
                "session_id": session.session_id,
                "agent_id": agent_id,
                "service_code": services.service_code,
            },
        )
        await services.connections.send(
            session.session_id,
            notice_payload(config.error_fallback_message, level="error"),
        )
        return

    if response.already_escalated and session.is_escalated and session.last_escalation_id == response.escalation_id:
        logger.info(
            "duplicate scenario escalation ignored",
            extra={
                "session_id": session.session_id,
                "agent_id": agent_id,
                "escalation_id": response.escalation_id,
                "service_code": services.service_code,
            },
        )
        await services.connections.send(
            session.session_id,
            notice_payload(config.escalation_user_notice, level="info"),
        )
        await services.connections.send(session.session_id, escalation_state_payload(True))
        return

    event = EscalationEvent(
        escalation_id=response.escalation_id,
        session_id=session.session_id,
        service_code=services.service_code,
        agent_name=config.default_agent,
        urgency=response.urgency,
        reason=response.reason,
        summary=response.summary or None,
        client_context={
            "channel": "web",
            "service_code": services.service_code,
            "page_url": session.page_url,
            "full_name": session.visitor_name,
        },
        escalated_at=response.created_at,
    )
    if session.is_escalated and session.external_thread_id is not None:
        thread_id: str | None = session.external_thread_id
    else:
        thread_id = await services.bridge.open_ticket(event)
    expires_at = await services.repository.mark_escalated(
        session.session_id,
        bridge_type=session.bridge_type or services.bridge.bridge_type,
        external_thread_id=thread_id,
        escalation_id=response.escalation_id,
        timeout_minutes=services.timeout_minutes(),
    )
    if expires_at is not None and services.timer is not None:
        await services.timer.schedule(
            session_id=session.session_id,
            escalation_id=response.escalation_id,
            expected_expires_at=expires_at,
        )
    if services.messages is not None:
        await services.messages.save_system(
            session.session_id,
            ESCALATION_EVENT_TEXT,
            correlation_id=escalation_correlation_id(response.escalation_id),
        )
    logger.info(
        "session escalated by scenario",
        extra={
            "session_id": session.session_id,
            "agent_id": agent_id,
            "escalation_id": response.escalation_id,
            "service_code": services.service_code,
        },
    )
    await services.connections.send(
        session.session_id,
        notice_payload(config.escalation_user_notice, level="info"),
    )
    await services.connections.send(session.session_id, escalation_state_payload(True))


async def _send_history(
    websocket: WebSocket,
    repository: ChatRepository,
    session: SessionSnapshot,
    config: WebWidgetConfig,
    is_active: bool,
) -> None:
    """Отдаёт историю диалога и текущее состояние сессии при подключении."""
    history = await repository.get_history(session.session_id)
    await websocket.send_json(
        {
            "type": "history",
            "session_id": session.session_id,
            "is_escalated": session.is_escalated,
            "messages": [message_payload(message) for message in history],
        }
    )
    if not is_active:
        await websocket.send_json(notice_payload(config.maintenance_message, level="warning"))


async def _handle_user_message(services: WidgetServices, session_id: str, text: str) -> None:
    """Сохраняет сообщение пользователя и маршрутизирует его оператору либо агенту."""
    config = services.current_config()
    saved = await services.repository.add_message(session_id, role="user", content=text)
    await services.connections.send(session_id, message_payload(saved))

    session = await services.repository.get_session(session_id)
    if session is None:  # pragma: no cover - сессия создана при подключении
        return
    if session.agent_id is None and config.default_agent_id is not None:
        # Ленивый backfill: сессия создана по старому конфигу, новый уже знает agent_id.
        refreshed = await services.repository.ensure_agent_id(session_id, config.default_agent_id)
        session = refreshed or session

    if await _release_expired_escalation(services, session):
        session = await services.repository.get_session(session_id)
        if session is None:  # pragma: no cover - сессия только что существовала
            return

    sender_name = session.visitor_name or DEFAULT_VISITOR_NAME
    if session.is_escalated:
        await _forward_to_operator(services, session, text, sender_name)
        return

    if session.scenario_state is not None:
        cached = _scenario_for_session(services, session, config)
        if cached is None:
            await services.repository.set_scenario_state(session_id, None)
        else:
            node = cached.scenario.nodes.get(session.scenario_state.current_node_id)
            if isinstance(node, InputNode):
                result = services.scenario_engine.on_input(
                    cached,
                    session.scenario_state,
                    text,
                    channel="web",
                    supported_flows=set(),
                )
                await _send_scenario_result(services, session, cached, result)
                return
            await services.connections.send(
                session_id,
                notice_payload("Пожалуйста, выберите пункт меню.", level="info"),
            )
            return

    if not services.config.is_active:
        await services.connections.send(session_id, notice_payload(config.maintenance_message, level="warning"))
        return

    await _run_agent(services, session, text, config)


async def _forward_to_operator(
    services: WidgetServices,
    session: SessionSnapshot,
    text: str,
    sender_name: str,
) -> None:
    """Пересылает сообщение посетителя в тред оператора."""
    if session.external_thread_id is None:
        logger.warning(
            "escalated session has no operator thread, message dropped",
            extra={"session_id": session.session_id, "service_code": services.service_code},
        )
        await services.connections.send(
            session.session_id,
            notice_payload(services.current_config().escalation_user_notice, level="warning"),
        )
        return
    await services.bridge.forward_user_message(session.external_thread_id, text, sender_name)
    if services.messages is not None:
        # Сообщения, отправленные в обход /run, в историю ядра пишем сами.
        await services.messages.save_user(
            session.session_id,
            text,
            correlation_id=escalation_correlation_id(session.last_escalation_id),
        )
    expires_at = await services.repository.touch_activity(
        session.session_id,
        timeout_minutes=services.timeout_minutes(),
    )
    if expires_at is not None and services.timer is not None:
        await services.timer.schedule(
            session_id=session.session_id,
            escalation_id=session.last_escalation_id,
            expected_expires_at=expires_at,
        )


async def _run_agent(
    services: WidgetServices,
    session: SessionSnapshot,
    text: str,
    config: WebWidgetConfig,
) -> None:
    """Вызывает агента ``ai-runner`` и отправляет его ответ в сокеты сессии."""
    agent_id = config.default_agent_id
    if agent_id is None:
        # Contract-фаза: привязка только по agent_id, fallback по имени убран.
        logger.error(
            "default_agent_id is not configured",
            extra={
                "session_id": session.session_id,
                "agent": config.default_agent,
                "service_code": services.service_code,
            },
        )
        await services.connections.send(
            session.session_id,
            notice_payload(config.error_fallback_message, level="error"),
        )
        return
    client_context: dict[str, Any] = {
        "channel": "web",
        "service_code": services.service_code,
        "page_url": session.page_url,
        "full_name": session.visitor_name,
    }
    try:
        response = await services.ai_runner.run_agent(
            agent_id,
            text,
            session.session_id,
            client_context=client_context,
        )
    except httpx.HTTPError:
        logger.exception(
            "ai-runner run failed",
            extra={
                "session_id": session.session_id,
                "agent": config.default_agent,
                "agent_id": agent_id,
                "service_code": services.service_code,
            },
        )
        await services.connections.send(
            session.session_id,
            notice_payload(config.error_fallback_message, level="error"),
        )
        return

    if response.output:
        saved = await services.repository.add_message(
            session.session_id,
            role="assistant",
            content=response.output,
        )
        await services.connections.send(session.session_id, message_payload(saved))

    if response.escalated:
        await services.repository.set_escalated(session.session_id, is_escalated=True)
        logger.info(
            "session escalated by ai-runner",
            extra={
                "session_id": session.session_id,
                "agent": response.agent,
                "service_code": services.service_code,
            },
        )
        await services.connections.send(
            session.session_id,
            notice_payload(config.escalation_user_notice, level="info"),
        )
        await services.connections.send(session.session_id, escalation_state_payload(True))
