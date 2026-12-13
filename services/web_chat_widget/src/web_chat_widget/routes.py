"""HTTP- и WebSocket-маршруты веб-виджета."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, cast

import httpx
from fastapi import APIRouter, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response

from web_chat_widget.bridges.base import OperatorBridge
from web_chat_widget.connection_manager import ConnectionManager
from web_chat_widget.ports import AgentRunner, ConfigProvider
from web_chat_widget.repository import ChatRepository, MessageSnapshot, SessionSnapshot
from web_chat_widget.widget_config import WebWidgetConfig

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

    def current_config(self) -> WebWidgetConfig:
        """Актуальный конфиг; значения по умолчанию, пока ``ai-runner`` не ответил."""
        return self.config.current_config or WebWidgetConfig()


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


def message_payload(message: MessageSnapshot) -> dict[str, Any]:
    """Сериализует сообщение диалога для WebSocket-клиента."""
    return {
        "type": "message",
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "created_at": message.created_at.isoformat(),
    }


def notice_payload(content: str, *, level: str = "info") -> dict[str, Any]:
    """Служебное сообщение, которое не сохраняется в историю."""
    return {"type": "notice", "level": level, "content": content}


class OperatorCallbacks:
    """Колбэки моста: ответ оператора и возврат диалога ассистенту."""

    def __init__(
        self,
        *,
        config: ConfigProvider[WebWidgetConfig],
        repository: ChatRepository,
        ai_runner: AgentRunner,
        connections: ConnectionManager,
        service_code: str,
    ) -> None:
        self._config = config
        self._repository = repository
        self._ai_runner = ai_runner
        self._connections = connections
        self._service_code = service_code

    async def on_operator_reply(self, session_id: str, text: str) -> None:
        """Сохраняет ответ оператора и пушит его в активные сокеты сессии."""
        try:
            saved = await self._repository.add_message(session_id, role="operator", content=text)
        except LookupError:
            logger.warning(
                "operator reply for unknown session dropped",
                extra={"session_id": session_id, "service_code": self._service_code},
            )
            return
        delivered = await self._connections.send(session_id, message_payload(saved))
        logger.info(
            "operator reply delivered",
            extra={
                "session_id": session_id,
                "service_code": self._service_code,
                "delivered": delivered,
            },
        )

    async def on_operator_release(self, session_id: str) -> None:
        """Возвращает сессию ассистенту, сбрасывает эскалацию и уведомляет посетителя."""
        try:
            await self._ai_runner.release_session(session_id)
        except httpx.HTTPError:
            # Возврат диалога в ui важнее, чем ошибка транзитного вызова ai-runner.
            logger.exception(
                "ai-runner session release failed",
                extra={"session_id": session_id, "service_code": self._service_code},
            )

        try:
            await self._repository.release(session_id)
            notice = (self._config.current_config or WebWidgetConfig()).release_user_notice
            saved = await self._repository.add_message(session_id, role="system", content=notice)
        except LookupError:
            logger.warning(
                "release for unknown session ignored",
                extra={"session_id": session_id, "service_code": self._service_code},
            )
            return

        await self._connections.send(session_id, message_payload(saved))
        logger.info(
            "dialog returned to assistant",
            extra={"session_id": session_id, "service_code": self._service_code},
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
        "widget_title": config.widget_title,
        "accent_color": config.accent_color,
        "welcome_message": config.welcome_message,
        "maintenance_message": config.maintenance_message,
        "escalation_user_notice": config.escalation_user_notice,
        "release_user_notice": config.release_user_notice,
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
    )
    await services.connections.connect(session_id, websocket)
    logger.info(
        "websocket connected",
        extra={"session_id": session_id, "service_code": services.service_code},
    )

    try:
        await _send_history(websocket, services.repository, session, config, services.config.is_active)
        while True:
            text = _extract_text(await _receive(websocket))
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

    sender_name = session.visitor_name or DEFAULT_VISITOR_NAME
    if session.is_escalated:
        await _forward_to_operator(services, session, text, sender_name)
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


async def _run_agent(
    services: WidgetServices,
    session: SessionSnapshot,
    text: str,
    config: WebWidgetConfig,
) -> None:
    """Вызывает агента ``ai-runner`` и отправляет его ответ в сокеты сессии."""
    try:
        response = await services.ai_runner.run_agent(
            config.default_agent,
            text,
            session.session_id,
            client_context={
                "channel": "web",
                "service_code": services.service_code,
                "page_url": session.page_url,
                "full_name": session.visitor_name,
            },
        )
    except httpx.HTTPError:
        logger.exception(
            "ai-runner run failed",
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
