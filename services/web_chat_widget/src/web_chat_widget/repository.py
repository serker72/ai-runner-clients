"""Async CRUD-операции над схемой ``web_widget``."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from sqlalchemy import ColumnElement, desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.dml import Update

from ai_runner_client.escalation_release import EscalationReleaseOutcome
from ai_runner_client.escalation_timeout import TimeoutSessionState
from ai_runner_client.scenario_engine import ScenarioState
from web_chat_widget.models import ChatMessage, ChatSession

logger = logging.getLogger(__name__)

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
    escalation_activity_at: datetime | None = None
    escalation_expires_at: datetime | None = None
    operator_replied_at: datetime | None = None
    last_activity_at: datetime | None = None
    # Устойчивая привязка к агенту (``None`` — запись создана до Expand-фазы).
    agent_id: int | None = None
    # Активное состояние YAML-сценария (``None`` — обычный AI-чат).
    scenario_state: ScenarioState | None = None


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
        timeout_minutes: int | None = None,
    ) -> datetime | None: ...

    async def touch_activity(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None: ...


def parse_scenario_state(raw: str | None) -> ScenarioState | None:
    """Восстанавливает ``ScenarioState`` из JSON-строки БД (битые данные не роняют диалог)."""
    if not raw:
        return None
    try:
        return ScenarioState.model_validate_json(raw)
    except ValueError:
        logger.warning("invalid scenario_state in session ignored")
        return None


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
        escalation_activity_at=row.escalation_activity_at,
        escalation_expires_at=row.escalation_expires_at,
        operator_replied_at=row.operator_replied_at,
        last_activity_at=row.last_activity_at,
        agent_id=row.agent_id,
        scenario_state=parse_scenario_state(row.scenario_state),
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


def escalation_deadline(now: datetime, timeout_minutes: int | None) -> datetime | None:
    """Считает срок автовозврата (``None`` — автовозврат выключен)."""
    if timeout_minutes is None:
        return None
    return now + timedelta(minutes=timeout_minutes)


def build_release_statement(session_id: str) -> Update:
    """``UPDATE ... RETURNING`` со снимком сессии, снятым ДО обнуления треда.

    PostgreSQL отдаёт в ``RETURNING`` значения *после* обновления, поэтому
    ``external_thread_id``/``last_escalation_id`` читаются из CTE, вычисленного
    на момент начала запроса: иначе закрывать было бы нечего (``NULL``).
    Повторная проверка ``is_escalated`` в ``UPDATE`` сохраняет идемпотентность:
    проигравший гонку вызов не обновит строку и получит пустой результат.
    """
    snapshot = (
        select(
            ChatSession.session_id.label("session_id"),
            ChatSession.external_thread_id.label("external_thread_id"),
            ChatSession.last_escalation_id.label("last_escalation_id"),
            ChatSession.operator_replied_at.label("operator_replied_at"),
        )
        .where(ChatSession.session_id == session_id, ChatSession.is_escalated.is_(True))
        .cte("released_session")
    )
    return (
        update(ChatSession)
        .where(ChatSession.session_id == snapshot.c.session_id, ChatSession.is_escalated.is_(True))
        .values(
            is_escalated=False,
            external_thread_id=None,
            escalation_activity_at=None,
            escalation_expires_at=None,
            operator_replied_at=None,
            last_activity_at=None,
        )
        .returning(
            snapshot.c.external_thread_id,
            snapshot.c.last_escalation_id,
            snapshot.c.operator_replied_at,
        )
        .execution_options(synchronize_session=False)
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
        agent_id: int | None = None,
    ) -> SessionSnapshot:
        """Возвращает сессию, создавая её при первом обращении и обновляя контекст визита.

        ``agent_id`` заполняется только если в записи он ещё ``NULL`` (ленивый
        backfill при переходе на устойчивую привязку к агенту).
        """
        async with self._sessions() as session:
            row = await session.get(ChatSession, session_id)
            if row is None:
                row = ChatSession(
                    session_id=session_id,
                    service_code=service_code,
                    agent_id=agent_id,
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
                if row.agent_id is None and agent_id is not None:
                    row.agent_id = agent_id
            await session.commit()
            return to_session_snapshot(row)

    async def ensure_agent_id(self, session_id: str, agent_id: int) -> SessionSnapshot | None:
        """Ленивое заполнение ``agent_id`` у существующей сессии (``NULL`` -> ``agent_id``)."""
        async with self._sessions() as session:
            row = await self._select_session(session, ChatSession.session_id == session_id)
            if row is None:
                return None
            if row.agent_id is None:
                row.agent_id = agent_id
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

    async def get_timeout_state(self, session_id: str) -> TimeoutSessionState | None:
        """Минимальный срез сессии для решения по таймеру автовозврата."""
        async with self._sessions() as session:
            row = await self._select_session(session, ChatSession.session_id == session_id)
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
            stmt = select(ChatSession).where(ChatSession.is_escalated.is_(True))
            if service_code is not None:
                stmt = stmt.where(ChatSession.service_code == service_code)
            result = await session.execute(stmt)
            return [to_session_snapshot(row) for row in result.scalars().all()]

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

    async def set_scenario_state(self, session_id: str, state: ScenarioState | None) -> None:
        """Сохраняет (или очищает) состояние активного YAML-сценария сессии."""
        async with self._sessions() as session:
            row = await self._require_session(session, session_id)
            row.scenario_state = state.model_dump_json() if state is not None else None
            await session.commit()

    async def mark_escalated(
        self,
        session_id: str,
        *,
        bridge_type: str | None,
        external_thread_id: str | None,
        escalation_id: int,
        timeout_minutes: int | None = None,
    ) -> datetime | None:
        """Фиксирует открытый тикет, точку отсчёта TTL и возвращает срок автовозврата."""
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        async with self._sessions() as session:
            row = await self._require_session(session, session_id)
            row.is_escalated = True
            row.bridge_type = bridge_type
            row.external_thread_id = external_thread_id
            row.escalation_activity_at = now
            row.escalation_expires_at = expires_at
            row.operator_replied_at = None
            row.last_activity_at = now
            if row.last_escalation_id is None or escalation_id >= row.last_escalation_id:
                row.last_escalation_id = escalation_id
            await session.commit()
        return expires_at

    async def touch_escalation(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        """Фиксирует ответ оператора, продлевает ожидание и возвращает новый срок автовозврата."""
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        async with self._sessions() as session:
            result = await session.execute(
                update(ChatSession)
                .where(ChatSession.session_id == session_id, ChatSession.is_escalated.is_(True))
                .values(
                    operator_replied_at=now,
                    last_activity_at=now,
                    escalation_activity_at=now,
                    escalation_expires_at=expires_at,
                )
                .returning(ChatSession.session_id)
                .execution_options(synchronize_session=False)
            )
            updated = result.first()
            await session.commit()
        return expires_at if updated is not None else None

    async def touch_activity(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        """Продлевает ожидание при активности посетителя (без отметки ответа оператора)."""
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        async with self._sessions() as session:
            result = await session.execute(
                update(ChatSession)
                .where(ChatSession.session_id == session_id, ChatSession.is_escalated.is_(True))
                .values(
                    last_activity_at=now,
                    escalation_activity_at=now,
                    escalation_expires_at=expires_at,
                )
                .returning(ChatSession.session_id)
                .execution_options(synchronize_session=False)
            )
            updated = result.first()
            await session.commit()
        return expires_at if updated is not None else None

    async def set_escalation_expires_at(self, session_id: str, expires_at: datetime | None) -> None:
        """Перезаписывает срок автовозврата (``None`` — автовозврат выключен)."""
        async with self._sessions() as session:
            row = await self._require_session(session, session_id)
            row.escalation_expires_at = expires_at
            await session.commit()

    async def release_if_escalated(self, session_id: str) -> EscalationReleaseOutcome | None:
        """Атомарно возвращает сессию в AI-режим, если она всё ещё эскалирована.

        Условный ``UPDATE ... WHERE is_escalated`` гарантирует, что при
        одновременной отмене пользователем, возврате оператором и срабатывании
        таймера побочные эффекты (уведомление, закрытие тикета) выполнит ровно
        один вызов — остальные получат ``None``.
        """
        async with self._sessions() as session:
            result = await session.execute(build_release_statement(session_id))
            row = result.first()
            await session.commit()
        if row is None:
            return None
        return EscalationReleaseOutcome(
            status="released",
            session_id=session_id,
            external_thread_id=row[0],
            escalation_id=row[1],
            operator_replied=row[2] is not None,
        )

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
