"""Async CRUD-операции над схемой ``web_widget``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy import ColumnElement, desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from web_chat_widget.models import ChatMessage, ChatSession

DEFAULT_HISTORY_LIMIT = 50

MessageRole = Literal["user", "assistant", "operator", "system"]


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    """Транспортно-нейтральный снимок сессии (не зависит от жизни ORM-сессии)."""

    session_id: str
    service_code: str
    visitor_name: str | None
    page_url: str | None
    is_escalated: bool
    bridge_type: str | None
    external_thread_id: str | None
    last_escalation_id: int | None


@dataclass(frozen=True, slots=True)
class MessageSnapshot:
    """Снимок сообщения диалога."""

    id: int
    session_id: str
    role: str
    content: str
    created_at: datetime


class ChatSessionStore(Protocol):
    """Минимальный интерфейс сессий для мостов и идемпотентного обработчика эскалаций."""

    async def get_session(self, session_id: str) -> SessionSnapshot | None: ...

    async def get_session_by_external_thread_id(
        self,
        thread_id: str,
        *,
        bridge_type: str = "telegram",
    ) -> SessionSnapshot | None: ...

    async def mark_escalated(
        self,
        session_id: str,
        *,
        bridge_type: str | None,
        external_thread_id: str | None,
        escalation_id: int,
    ) -> None: ...


def to_session_snapshot(row: ChatSession) -> SessionSnapshot:
    """Преобразует ORM-строку сессии в снимок."""
    return SessionSnapshot(
        session_id=row.session_id,
        service_code=row.service_code,
        visitor_name=row.visitor_name,
        page_url=row.page_url,
        is_escalated=row.is_escalated,
        bridge_type=row.bridge_type,
        external_thread_id=row.external_thread_id,
        last_escalation_id=row.last_escalation_id,
    )


def to_message_snapshot(row: ChatMessage) -> MessageSnapshot:
    """Преобразует ORM-строку сообщения в снимок."""
    return MessageSnapshot(
        id=row.id,
        session_id=row.session_id,
        role=row.role,
        content=row.content,
        created_at=row.created_at,
    )


class ChatRepository:
    """Репозиторий поверх SQLAlchemy ``AsyncSession`` (psycopg v3)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def get_or_create_session(
        self,
        session_id: str,
        *,
        service_code: str,
        visitor_name: str | None = None,
        page_url: str | None = None,
    ) -> SessionSnapshot:
        """Возвращает сессию, создавая её при первом обращении и обновляя контекст визита."""
        async with self._sessions() as session:
            row = await session.get(ChatSession, session_id)
            if row is None:
                row = ChatSession(
                    session_id=session_id,
                    service_code=service_code,
                    visitor_name=visitor_name,
                    page_url=page_url,
                    is_escalated=False,
                )
                session.add(row)
            else:
                if visitor_name:
                    row.visitor_name = visitor_name
                if page_url:
                    row.page_url = page_url
            await session.commit()
            return to_session_snapshot(row)

    async def get_session(self, session_id: str) -> SessionSnapshot | None:
        async with self._sessions() as session:
            row = await self._select_session(session, ChatSession.session_id == session_id)
            return to_session_snapshot(row) if row is not None else None

    async def get_session_by_external_thread_id(
        self,
        thread_id: str,
        *,
        bridge_type: str = "telegram",
    ) -> SessionSnapshot | None:
        """Ищет сессию по идентификатору треда конкретного моста (чужие треды не находятся)."""
        async with self._sessions() as session:
            row = await self._select_session(
                session,
                (ChatSession.external_thread_id == thread_id) & (ChatSession.bridge_type == bridge_type),
            )
            return to_session_snapshot(row) if row is not None else None

    async def touch_session(
        self,
        session_id: str,
        *,
        visitor_name: str | None = None,
        page_url: str | None = None,
    ) -> None:
        """Обновляет необязательный контекст визита (имя посетителя, URL страницы)."""
        if visitor_name is None and page_url is None:
            return
        async with self._sessions() as session:
            row = await self._require_session(session, session_id)
            if visitor_name is not None:
                row.visitor_name = visitor_name
            if page_url is not None:
                row.page_url = page_url
            await session.commit()

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None:
        """Флаг эскалации из ответа агента (``RunResponse.escalated``)."""
        async with self._sessions() as session:
            row = await self._require_session(session, session_id)
            row.is_escalated = is_escalated
            await session.commit()

    async def mark_escalated(
        self,
        session_id: str,
        *,
        bridge_type: str | None,
        external_thread_id: str | None,
        escalation_id: int,
    ) -> None:
        """В одной транзакции фиксирует открытый тикет и ``last_escalation_id``."""
        async with self._sessions() as session:
            row = await self._require_session(session, session_id)
            row.is_escalated = True
            row.bridge_type = bridge_type
            row.external_thread_id = external_thread_id
            if row.last_escalation_id is None or escalation_id >= row.last_escalation_id:
                row.last_escalation_id = escalation_id
            await session.commit()

    async def release(self, session_id: str) -> None:
        """Снимает эскалацию, сохраняя ``last_escalation_id`` (защита от дублей)."""
        async with self._sessions() as session:
            row = await self._require_session(session, session_id)
            row.is_escalated = False
            row.external_thread_id = None
            await session.commit()

    async def add_message(self, session_id: str, *, role: MessageRole, content: str) -> MessageSnapshot:
        """Сохраняет сообщение диалога (``session_id`` обязан существовать: FK)."""
        async with self._sessions() as session:
            await self._require_session(session, session_id)
            row = ChatMessage(session_id=session_id, role=role, content=content)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return to_message_snapshot(row)

    async def get_history(
        self,
        session_id: str,
        *,
        limit: int = DEFAULT_HISTORY_LIMIT,
    ) -> list[MessageSnapshot]:
        """Последние ``limit`` сообщений в хронологическом порядке."""
        if limit < 1:
            raise ValueError("limit must be positive")
        async with self._sessions() as session:
            result = await session.execute(
                select(ChatMessage)
                .where(ChatMessage.session_id == session_id)
                .order_by(desc(ChatMessage.id))
                .limit(limit)
            )
            rows = list(result.scalars().all())
            return [to_message_snapshot(row) for row in reversed(rows)]

    @staticmethod
    async def _select_session(session: AsyncSession, condition: ColumnElement[bool]) -> ChatSession | None:
        result = await session.execute(select(ChatSession).where(condition))
        return result.scalar_one_or_none()

    async def _require_session(self, session: AsyncSession, session_id: str) -> ChatSession:
        row = await self._select_session(session, ChatSession.session_id == session_id)
        if row is None:
            raise LookupError(f"session {session_id!r} is not found")
        return row
