"""Async CRUD-операции над ``tg_bot.user_sessions``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tg_universal_bot.models import UserSession


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    """Транспортно-нейтральный снимок сессии (не зависит от жизни ORM-сессии)."""

    user_id: int
    chat_id: int
    service_code: str
    active_agent: str
    session_id: str
    is_escalated: bool
    topic_id: int | None
    last_escalation_id: int | None


class SessionRepository(Protocol):
    """Интерфейс репозитория сессий (реализация — ``TgSessionRepository``)."""

    async def get_or_create_session(
        self,
        *,
        user_id: int,
        chat_id: int,
        service_code: str,
        default_agent: str,
        session_id: str,
    ) -> SessionSnapshot: ...

    async def get_session_by_session_id(self, session_id: str) -> SessionSnapshot | None: ...

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None: ...

    async def set_active_agent(self, *, user_id: int, agent: str, session_id: str) -> SessionSnapshot: ...

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None: ...

    async def mark_escalated(self, session_id: str, *, topic_id: int | None, escalation_id: int) -> None: ...

    async def clear_escalation(self, session_id: str) -> None: ...


def to_snapshot(row: UserSession) -> SessionSnapshot:
    """Преобразует ORM-строку в снимок."""
    return SessionSnapshot(
        user_id=row.user_id,
        chat_id=row.chat_id,
        service_code=row.service_code,
        active_agent=row.active_agent,
        session_id=row.session_id,
        is_escalated=row.is_escalated,
        topic_id=row.topic_id,
        last_escalation_id=row.last_escalation_id,
    )


class TgSessionRepository:
    """Репозиторий поверх SQLAlchemy ``AsyncSession`` (psycopg v3)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def get_or_create_session(
        self,
        *,
        user_id: int,
        chat_id: int,
        service_code: str,
        default_agent: str,
        session_id: str,
    ) -> SessionSnapshot:
        async with self._sessions() as session:
            row = await session.get(UserSession, user_id)
            if row is None:
                row = UserSession(
                    user_id=user_id,
                    chat_id=chat_id,
                    service_code=service_code,
                    active_agent=default_agent,
                    session_id=session_id,
                    is_escalated=False,
                )
                session.add(row)
            elif row.chat_id != chat_id:
                row.chat_id = chat_id
            await session.commit()
            return to_snapshot(row)

    async def get_session_by_session_id(self, session_id: str) -> SessionSnapshot | None:
        async with self._sessions() as session:
            row = await self._select_one(session, UserSession.session_id == session_id)
            return to_snapshot(row) if row is not None else None

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None:
        async with self._sessions() as session:
            row = await self._select_one(session, UserSession.topic_id == topic_id)
            return to_snapshot(row) if row is not None else None

    async def set_active_agent(self, *, user_id: int, agent: str, session_id: str) -> SessionSnapshot:
        async with self._sessions() as session:
            row = await session.get(UserSession, user_id)
            if row is None:
                raise LookupError(f"session for user {user_id} is not initialized")
            row.active_agent = agent
            row.session_id = session_id
            await session.commit()
            return to_snapshot(row)

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None:
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.is_escalated = is_escalated
            await session.commit()

    async def mark_escalated(self, session_id: str, *, topic_id: int | None, escalation_id: int) -> None:
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.is_escalated = True
            row.topic_id = topic_id
            if row.last_escalation_id is None or escalation_id >= row.last_escalation_id:
                row.last_escalation_id = escalation_id
            await session.commit()

    async def clear_escalation(self, session_id: str) -> None:
        """Снимает эскалацию, сохраняя ``last_escalation_id`` (защита от дублей)."""
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.is_escalated = False
            row.topic_id = None
            await session.commit()

    @staticmethod
    async def _select_one(session: AsyncSession, condition: ColumnElement[bool]) -> UserSession | None:
        result = await session.execute(select(UserSession).where(condition))
        return result.scalar_one_or_none()

    async def _require(self, session: AsyncSession, session_id: str) -> UserSession:
        row = await self._select_one(session, UserSession.session_id == session_id)
        if row is None:
            raise LookupError(f"session {session_id!r} is not found")
        return row
