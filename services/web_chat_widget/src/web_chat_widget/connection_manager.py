"""Реестр активных WebSocket-подключений по ``session_id``."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

logger = logging.getLogger(__name__)


class ConnectionManager:
    """Хранит открытые сокеты сессии и рассылает в них сообщения.

    Один ``session_id`` может быть открыт в нескольких вкладках браузера:
    сообщение уходит во все живые сокеты, «мёртвые» удаляются при первой
    неудачной отправке. Реестр живёт в памяти процесса: рассылка нужна только
    для мгновенной доставки, а полная история читается из ``web_widget.chat_messages``.
    """

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, session_id: str, websocket: WebSocket) -> None:
        """Регистрирует сокет сессии."""
        async with self._lock:
            self._connections.setdefault(session_id, set()).add(websocket)

    async def disconnect(self, session_id: str, websocket: WebSocket) -> None:
        """Удаляет сокет сессии; пустая сессия вычищается из реестра."""
        async with self._lock:
            sockets = self._connections.get(session_id)
            if sockets is None:
                return
            sockets.discard(websocket)
            if not sockets:
                self._connections.pop(session_id, None)

    def has_connections(self, session_id: str) -> bool:
        """``True``, если у сессии есть хотя бы один открытый сокет."""
        return bool(self._connections.get(session_id))

    @property
    def active_sessions(self) -> int:
        """Количество сессий с открытыми сокетами."""
        return len(self._connections)

    async def send(self, session_id: str, payload: dict[str, Any]) -> int:
        """Отправляет JSON всем сокетам сессии и возвращает число доставок."""
        sockets = tuple(self._connections.get(session_id, ()))
        stale: list[WebSocket] = []
        delivered = 0
        for websocket in sockets:
            if websocket.client_state is not WebSocketState.CONNECTED:
                stale.append(websocket)
                continue
            try:
                await websocket.send_json(payload)
            except (RuntimeError, OSError, WebSocketDisconnect):
                stale.append(websocket)
                continue
            delivered += 1

        for websocket in stale:
            await self.disconnect(session_id, websocket)
        if stale:
            logger.info(
                "stale websocket connections dropped",
                extra={"session_id": session_id, "dropped": len(stale)},
            )
        return delivered
