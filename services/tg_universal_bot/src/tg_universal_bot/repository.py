"""Async CRUD-операции над ``tg_bot.user_sessions``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.dml import Update

from ai_runner_client.escalation_release import EscalationReleaseOutcome
from ai_runner_client.escalation_timeout import TimeoutSessionState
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
    cancel_message_id: int | None = None
    escalation_activity_at: datetime | None = None
    escalation_expires_at: datetime | None = None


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

    async def get_session_by_user_id(self, user_id: int) -> SessionSnapshot | None: ...

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None: ...

    async def set_active_agent(self, *, user_id: int, agent: str, session_id: str) -> SessionSnapshot: ...

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None: ...

    async def mark_escalated(
        self,
        session_id: str,
        *,
        topic_id: int | None,
        escalation_id: int,
        timeout_minutes: int | None = None,
    ) -> datetime | None: ...

    async def clear_escalation(self, session_id: str) -> None: ...

    async def set_cancel_message_id(self, session_id: str, message_id: int | None) -> None: ...

    async def release_if_escalated(self, session_id: str) -> EscalationReleaseOutcome | None: ...

    async def touch_escalation(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None: ...

    async def set_escalation_expires_at(self, session_id: str, expires_at: datetime | None) -> None: ...

    async def get_timeout_state(self, session_id: str) -> TimeoutSessionState | None: ...

    async def get_escalated_sessions(self, *, service_code: str | None = None) -> list[SessionSnapshot]: ...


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
        cancel_message_id=row.cancel_message_id,
        escalation_activity_at=row.escalation_activity_at,
        escalation_expires_at=row.escalation_expires_at,
    )


def escalation_deadline(now: datetime, timeout_minutes: int | None) -> datetime | None:
    """Считает срок автовозврата (``None`` — автовозврат выключен)."""
    if timeout_minutes is None:
        return None
    return now + timedelta(minutes=timeout_minutes)


def build_release_statement(session_id: str) -> Update:
    """``UPDATE ... RETURNING`` со снимком сессии, снятым ДО обнуления топика.

    PostgreSQL отдаёт в ``RETURNING`` значения *после* обновления, поэтому
    ``topic_id``/``last_escalation_id`` читаются из CTE, вычисленного на момент
    начала запроса: иначе закрывать топик было бы нечем (``NULL``).
    Повторная проверка ``is_escalated`` в ``UPDATE`` сохраняет идемпотентность:
    проигравший гонку вызов не обновит строку и получит пустой результат.
    """
    snapshot = (
        select(
            UserSession.session_id.label("session_id"),
            UserSession.topic_id.label("topic_id"),
            UserSession.last_escalation_id.label("last_escalation_id"),
        )
        .where(UserSession.session_id == session_id, UserSession.is_escalated.is_(True))
        .cte("released_session")
    )
    return (
        update(UserSession)
        .where(UserSession.session_id == snapshot.c.session_id, UserSession.is_escalated.is_(True))
        .values(
            is_escalated=False,
            topic_id=None,
            escalation_activity_at=None,
            escalation_expires_at=None,
        )
        .returning(snapshot.c.topic_id, snapshot.c.last_escalation_id)
        .execution_options(synchronize_session=False)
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

    async def get_session_by_user_id(self, user_id: int) -> SessionSnapshot | None:
        async with self._sessions() as session:
            row = await session.get(UserSession, user_id)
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

    async def mark_escalated(
        self,
        session_id: str,
        *,
        topic_id: int | None,
        escalation_id: int,
        timeout_minutes: int | None = None,
    ) -> datetime | None:
        """Фиксирует открытый топик, точку отсчёта TTL и возвращает срок автовозврата."""
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.is_escalated = True
            row.topic_id = topic_id
            row.escalation_activity_at = now
            row.escalation_expires_at = expires_at
            if row.last_escalation_id is None or escalation_id >= row.last_escalation_id:
                row.last_escalation_id = escalation_id
            await session.commit()
        return expires_at

    async def clear_escalation(self, session_id: str) -> None:
        """Снимает эскалацию, сохраняя ``last_escalation_id`` (защита от дублей)."""
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.is_escalated = False
            row.topic_id = None
            row.escalation_activity_at = None
            row.escalation_expires_at = None
            await session.commit()

    async def set_cancel_message_id(self, session_id: str, message_id: int | None) -> None:
        """Запоминает (или сбрасывает) уведомление с кнопкой «Вернуться к ассистенту»."""
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.cancel_message_id = message_id
            await session.commit()

    async def touch_escalation(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        """Продлевает ожидание после ответа оператора и возвращает новый срок автовозврата."""
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        async with self._sessions() as session:
            result = await session.execute(
                update(UserSession)
                .where(UserSession.session_id == session_id, UserSession.is_escalated.is_(True))
                .values(escalation_activity_at=now, escalation_expires_at=expires_at)
                .returning(UserSession.session_id)
                .execution_options(synchronize_session=False)
            )
            updated = result.first()
            await session.commit()
        return expires_at if updated is not None else None

    async def set_escalation_expires_at(self, session_id: str, expires_at: datetime | None) -> None:
        """Перезаписывает срок автовозврата (``None`` — автовозврат выключен)."""
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.escalation_expires_at = expires_at
            await session.commit()

    async def get_timeout_state(self, session_id: str) -> TimeoutSessionState | None:
        """Минимальный срез сессии для решения по таймеру автовозврата."""
        async with self._sessions() as session:
            row = await self._select_one(session, UserSession.session_id == session_id)
            if row is None:
                return None
            return TimeoutSessionState(
                is_escalated=row.is_escalated,
                escalation_id=row.last_escalation_id,
                escalation_expires_at=row.escalation_expires_at,
            )

    async def get_escalated_sessions(self, *, service_code: str | None = None) -> list[SessionSnapshot]:
        """Все активные эскалированные сессии (для пересчёта таймеров после hot-reload)."""
        async with self._sessions() as session:
            stmt = select(UserSession).where(UserSession.is_escalated.is_(True))
            if service_code is not None:
                stmt = stmt.where(UserSession.service_code == service_code)
            result = await session.execute(stmt)
            return [to_snapshot(row) for row in result.scalars().all()]

    async def release_if_escalated(self, session_id: str) -> EscalationReleaseOutcome | None:
        """Атомарно возвращает сессию в AI-режим, если она всё ещё эскалирована.

        Условный ``UPDATE ... WHERE is_escalated`` гарантирует, что при
        одновременной отмене пользователем, возврате оператором и срабатывании
        таймера побочные эффекты (уведомление, закрытие топика) выполнит ровно
        один вызов — остальные получат ``None``.
        """
        async with self._sessions() as session:
            result = await session.execute(build_release_statement(session_id))
            row = result.first()
            await session.commit()
        if row is None:
            return None
        topic_id = row[0]
        return EscalationReleaseOutcome(
            status="released",
            session_id=session_id,
            external_thread_id=str(topic_id) if topic_id is not None else None,
            escalation_id=row[1],
        )

    @staticmethod
    async def _select_one(session: AsyncSession, condition: ColumnElement[bool]) -> UserSession | None:
        result = await session.execute(select(UserSession).where(condition))
        return result.scalar_one_or_none()

    async def _require(self, session: AsyncSession, session_id: str) -> UserSession:
        row = await self._select_one(session, UserSession.session_id == session_id)
        if row is None:
            raise LookupError(f"session {session_id!r} is not found")
        return row
