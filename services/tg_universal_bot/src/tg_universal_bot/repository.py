"""Async CRUD-операции над ``tg_bot.user_sessions``."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.dml import Update

from ai_runner_client.escalation_release import EscalationReleaseOutcome
from ai_runner_client.escalation_timeout import TimeoutSessionState
from ai_runner_client.scenario_engine import ScenarioState
from tg_universal_bot.bot_config import agent_slug
from tg_universal_bot.models import UserAgentSession, UserSession

logger = logging.getLogger(__name__)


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
    operator_replied_at: datetime | None = None
    last_activity_at: datetime | None = None
    # Устойчивая привязка к агенту (``None`` — запись создана до Expand-фазы).
    agent_id: int | None = None
    active_agent_id: int | None = None
    # Активное состояние YAML-сценария (``None`` — обычный AI-чат).
    scenario_state: ScenarioState | None = None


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
        default_agent_id: int | None = None,
    ) -> SessionSnapshot: ...

    async def get_session_by_session_id(self, session_id: str) -> SessionSnapshot | None: ...

    async def get_session_by_user_id(self, user_id: int) -> SessionSnapshot | None: ...

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None: ...

    async def get_escalated_session_by_escalation_id(self, escalation_id: int) -> SessionSnapshot | None: ...

    async def set_active_agent(
        self,
        *,
        user_id: int,
        agent: str,
        session_id: str,
        agent_id: int | None = None,
    ) -> SessionSnapshot: ...

    async def ensure_agent_id(
        self,
        *,
        session_id: str,
        agent_id: int,
        agent_name: str | None = None,
    ) -> SessionSnapshot | None: ...

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None: ...

    async def set_scenario_state(self, session_id: str, state: ScenarioState | None) -> None: ...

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

    async def touch_activity(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None: ...

    async def set_escalation_expires_at(self, session_id: str, expires_at: datetime | None) -> None: ...

    async def get_timeout_state(self, session_id: str) -> TimeoutSessionState | None: ...

    async def get_escalated_sessions(self, *, service_code: str | None = None) -> list[SessionSnapshot]: ...


def build_session_id(
    service_code: str,
    user_id: int,
    agent: str,
    agent_id: int | None = None,
) -> str:
    """``session_id`` в формате ``tg:<service_code>:<user_id>:<agent_id>``.

    ``agent_slug`` в суффиксе — только для ещё не заполненных ``agent_id``
    записей, созданных до Contract-фазы: такие ``session_id`` приводятся к
    виду ``:{agent_id}`` при ленивом backfill.
    """
    suffix = str(agent_id) if agent_id is not None else agent_slug(agent)
    return f"tg:{service_code}:{user_id}:{suffix}"


def parse_scenario_state(raw: str | None) -> ScenarioState | None:
    """Восстанавливает ``ScenarioState`` из JSON-строки БД (битые данные не роняют диалог)."""
    if not raw:
        return None
    try:
        return ScenarioState.model_validate_json(raw)
    except ValueError:
        logger.warning("invalid scenario_state in session ignored")
        return None


def to_snapshot(user: UserSession, agent_session: UserAgentSession) -> SessionSnapshot:
    """Преобразует пару ORM-строк (пользователь + агент) в снимок."""
    return SessionSnapshot(
        user_id=user.user_id,
        chat_id=user.chat_id,
        service_code=user.service_code,
        active_agent=agent_session.agent_name,
        session_id=agent_session.session_id,
        is_escalated=agent_session.is_escalated,
        topic_id=agent_session.topic_id,
        last_escalation_id=agent_session.last_escalation_id,
        cancel_message_id=agent_session.cancel_message_id,
        escalation_activity_at=agent_session.escalation_activity_at,
        escalation_expires_at=agent_session.escalation_expires_at,
        operator_replied_at=agent_session.operator_replied_at,
        last_activity_at=agent_session.last_activity_at,
        agent_id=agent_session.agent_id,
        active_agent_id=user.active_agent_id,
        scenario_state=parse_scenario_state(agent_session.scenario_state),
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
            UserAgentSession.session_id.label("session_id"),
            UserAgentSession.topic_id.label("topic_id"),
            UserAgentSession.last_escalation_id.label("last_escalation_id"),
            UserAgentSession.operator_replied_at.label("operator_replied_at"),
        )
        .where(UserAgentSession.session_id == session_id, UserAgentSession.is_escalated.is_(True))
        .cte("released_session")
    )
    return (
        update(UserAgentSession)
        .where(UserAgentSession.session_id == snapshot.c.session_id, UserAgentSession.is_escalated.is_(True))
        .values(
            is_escalated=False,
            topic_id=None,
            escalation_activity_at=None,
            escalation_expires_at=None,
            operator_replied_at=None,
            last_activity_at=None,
        )
        .returning(snapshot.c.topic_id, snapshot.c.last_escalation_id, snapshot.c.operator_replied_at)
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
        default_agent_id: int | None = None,
    ) -> SessionSnapshot:
        async with self._sessions() as session:
            user = await session.get(UserSession, user_id)
            if user is None:
                user = UserSession(
                    user_id=user_id,
                    chat_id=chat_id,
                    service_code=service_code,
                    active_agent=default_agent,
                    active_agent_id=default_agent_id,
                )
                session.add(user)
                await session.flush()
                active_agent = default_agent
                active_session_id = session_id
            else:
                if user.chat_id != chat_id:
                    user.chat_id = chat_id
                active_agent = user.active_agent
                # Ленивое заполнение: запись создана по старому конфигу, а новый уже знает agent_id.
                if user.active_agent_id is None and default_agent_id is not None and active_agent == default_agent:
                    user.active_agent_id = default_agent_id
                active_session_id = build_session_id(
                    user.service_code,
                    user.user_id,
                    active_agent,
                    user.active_agent_id,
                )

            agent_session = await self._select_agent_by_user_identity(
                session,
                user_id,
                active_agent,
                user.active_agent_id,
            )
            if agent_session is None:
                agent_session = UserAgentSession(
                    user_id=user_id,
                    agent_name=active_agent,
                    agent_id=user.active_agent_id,
                    session_id=active_session_id,
                    is_escalated=False,
                )
                session.add(agent_session)
                await session.flush()
            else:
                await self._backfill_agent_identity(
                    session,
                    agent_session,
                    agent_id=user.active_agent_id,
                    agent_name=active_agent,
                    service_code=user.service_code,
                )
            await session.commit()
            return to_snapshot(user, agent_session)

    async def get_session_by_session_id(self, session_id: str) -> SessionSnapshot | None:
        async with self._sessions() as session:
            agent_session = await self._select_agent(session, UserAgentSession.session_id == session_id)
            return await self._load_snapshot(session, agent_session)

    async def get_session_by_topic_id(self, topic_id: int) -> SessionSnapshot | None:
        async with self._sessions() as session:
            agent_session = await self._select_agent(session, UserAgentSession.topic_id == topic_id)
            return await self._load_snapshot(session, agent_session)

    async def get_escalated_session_by_escalation_id(self, escalation_id: int) -> SessionSnapshot | None:
        """Активная (не закрытая) сессия, эскалированная именно этим тикетом."""
        async with self._sessions() as session:
            result = await session.execute(
                select(UserAgentSession)
                .where(
                    UserAgentSession.last_escalation_id == escalation_id,
                    UserAgentSession.is_escalated.is_(True),
                )
                .limit(1)
            )
            agent_session = result.scalars().first()
            return await self._load_snapshot(session, agent_session)

    async def get_session_by_user_id(self, user_id: int) -> SessionSnapshot | None:
        async with self._sessions() as session:
            user = await session.get(UserSession, user_id)
            if user is None:
                return None
            agent_session = await self._select_agent_by_user_identity(
                session,
                user_id,
                user.active_agent,
                user.active_agent_id,
            )
            if agent_session is None:
                return None
            return to_snapshot(user, agent_session)

    async def set_active_agent(
        self,
        *,
        user_id: int,
        agent: str,
        session_id: str,
        agent_id: int | None = None,
    ) -> SessionSnapshot:
        async with self._sessions() as session:
            user = await session.get(UserSession, user_id)
            if user is None:
                raise LookupError(f"session for user {user_id} is not initialized")
            user.active_agent = agent
            # Привязка всегда отражает выбранного агента: старый конфиг сбрасывает её в NULL.
            user.active_agent_id = agent_id
            agent_session = await self._select_agent_by_user_identity(session, user_id, agent, agent_id)
            if agent_session is None:
                agent_session = UserAgentSession(
                    user_id=user_id,
                    agent_name=agent,
                    agent_id=agent_id,
                    session_id=session_id,
                    is_escalated=False,
                )
                session.add(agent_session)
                await session.flush()
            else:
                await self._backfill_agent_identity(
                    session,
                    agent_session,
                    agent_id=agent_id,
                    agent_name=agent,
                    service_code=user.service_code,
                )
            await session.commit()
            return to_snapshot(user, agent_session)

    async def ensure_agent_id(
        self,
        *,
        session_id: str,
        agent_id: int,
        agent_name: str | None = None,
    ) -> SessionSnapshot | None:
        """Ленивое заполнение ``agent_id`` у существующей записи (``NULL`` -> ``agent_id``).

        Для ``tg_universal_bot`` заодно приводит ``session_id`` к формату с
        ``:{agent_id}`` и обновляет ``agent_name``, если агент переименован в
        ``ai-runner`` (``agent_name`` из свежего конфига). Уже заполненная
        привязка по ``agent_id`` не перезаписывается.
        """
        async with self._sessions() as session:
            agent_session = await self._select_agent(session, UserAgentSession.session_id == session_id)
            if agent_session is None:
                return None
            user = await session.get(UserSession, agent_session.user_id)
            if user is None:
                return None
            previous_name = agent_session.agent_name
            await self._backfill_agent_identity(
                session,
                agent_session,
                agent_id=agent_id,
                agent_name=agent_name,
                service_code=user.service_code,
            )
            if (
                agent_name is not None
                and agent_session.agent_name != previous_name
                and user.active_agent == previous_name
            ):
                user.active_agent = agent_name
            if user.active_agent == agent_session.agent_name and user.active_agent_id is None:
                user.active_agent_id = agent_id
            await session.commit()
            return to_snapshot(user, agent_session)

    async def set_escalated(self, session_id: str, *, is_escalated: bool) -> None:
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.is_escalated = is_escalated
            await session.commit()

    async def set_scenario_state(self, session_id: str, state: ScenarioState | None) -> None:
        """Сохраняет (или очищает) состояние активного YAML-сценария сессии."""
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.scenario_state = state.model_dump_json() if state is not None else None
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
            row.operator_replied_at = None
            row.last_activity_at = now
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
            row.operator_replied_at = None
            row.last_activity_at = None
            await session.commit()

    async def set_cancel_message_id(self, session_id: str, message_id: int | None) -> None:
        """Запоминает (или сбрасывает) уведомление с кнопкой «Вернуться к ассистенту»."""
        async with self._sessions() as session:
            row = await self._require(session, session_id)
            row.cancel_message_id = message_id
            await session.commit()

    async def touch_escalation(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        """Фиксирует ответ оператора, продлевает ожидание и возвращает новый срок автовозврата."""
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        async with self._sessions() as session:
            result = await session.execute(
                update(UserAgentSession)
                .where(UserAgentSession.session_id == session_id, UserAgentSession.is_escalated.is_(True))
                .values(
                    operator_replied_at=now,
                    last_activity_at=now,
                    escalation_activity_at=now,
                    escalation_expires_at=expires_at,
                )
                .returning(UserAgentSession.session_id)
                .execution_options(synchronize_session=False)
            )
            updated = result.first()
            await session.commit()
        return expires_at if updated is not None else None

    async def touch_activity(self, session_id: str, *, timeout_minutes: int | None) -> datetime | None:
        """Продлевает ожидание при активности пользователя (без отметки ответа оператора)."""
        now = datetime.now(UTC)
        expires_at = escalation_deadline(now, timeout_minutes)
        async with self._sessions() as session:
            result = await session.execute(
                update(UserAgentSession)
                .where(UserAgentSession.session_id == session_id, UserAgentSession.is_escalated.is_(True))
                .values(
                    last_activity_at=now,
                    escalation_activity_at=now,
                    escalation_expires_at=expires_at,
                )
                .returning(UserAgentSession.session_id)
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
            row = await self._select_agent(session, UserAgentSession.session_id == session_id)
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
            stmt = select(UserAgentSession).where(UserAgentSession.is_escalated.is_(True))
            if service_code is not None:
                stmt = stmt.join(
                    UserSession,
                    UserAgentSession.user_id == UserSession.user_id,
                ).where(UserSession.service_code == service_code)
            result = await session.execute(stmt)
            snapshots: list[SessionSnapshot] = []
            for agent_session in result.scalars().all():
                snapshot = await self._load_snapshot(session, agent_session)
                if snapshot is not None:
                    snapshots.append(snapshot)
            return snapshots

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
            operator_replied=row[2] is not None,
        )

    @staticmethod
    async def _select_agent(session: AsyncSession, condition: ColumnElement[bool]) -> UserAgentSession | None:
        result = await session.execute(select(UserAgentSession).where(condition))
        return result.scalar_one_or_none()

    @staticmethod
    async def _backfill_agent_identity(
        session: AsyncSession,
        row: UserAgentSession,
        *,
        agent_id: int | None,
        service_code: str,
        agent_name: str | None = None,
    ) -> None:
        """Ленивое заполнение ``agent_id``, синхронизация имени и ``session_id``.

        Заполняется только ``NULL``: запись, уже привязанная по ``agent_id``, не
        перезаписывается. Переименование ``agent_name``/``session_id``
        пропускается, если целевое значение занято другой строкой (уникальный
        индекс).
        """
        if agent_name is not None and row.agent_name != agent_name:
            conflict = await session.scalar(
                select(UserAgentSession.id).where(
                    UserAgentSession.user_id == row.user_id,
                    UserAgentSession.agent_name == agent_name,
                    UserAgentSession.id != row.id,
                )
            )
            if conflict is None:
                row.agent_name = agent_name
        if agent_id is None or row.agent_id is not None:
            return
        row.agent_id = agent_id
        previous_session_id = row.session_id
        target_session_id = build_session_id(service_code, row.user_id, row.agent_name, agent_id)
        if target_session_id == previous_session_id:
            return
        taken = await session.scalar(
            select(UserAgentSession.id).where(
                UserAgentSession.session_id == target_session_id,
                UserAgentSession.id != row.id,
            )
        )
        if taken is not None:
            logger.warning(
                "session_id migration skipped: target is already taken",
                extra={
                    "service_code": service_code,
                    "session_id": previous_session_id,
                    "target_session_id": target_session_id,
                    "agent_id": agent_id,
                },
            )
            return
        row.session_id = target_session_id
        logger.info(
            "session_id migrated to agent_id format",
            extra={
                "service_code": service_code,
                "session_id": target_session_id,
                "previous_session_id": previous_session_id,
                "agent_id": agent_id,
            },
        )

    @staticmethod
    async def _select_agent_by_user_identity(
        session: AsyncSession,
        user_id: int,
        agent_name: str,
        agent_id: int | None = None,
    ) -> UserAgentSession | None:
        """Ищет поагентную сессию пользователя: сначала по ``agent_id``, затем по имени.

        Приоритет ``agent_id`` сохраняет связь после переименования агента в
        ``ai-runner``; fallback по ``agent_name`` работает для старых конфигов.
        """
        if agent_id is not None:
            result = await session.execute(
                select(UserAgentSession).where(
                    UserAgentSession.user_id == user_id,
                    UserAgentSession.agent_id == agent_id,
                )
            )
            row = result.scalar_one_or_none()
            if row is not None:
                return row
        result = await session.execute(
            select(UserAgentSession).where(
                UserAgentSession.user_id == user_id,
                UserAgentSession.agent_name == agent_name,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def _load_snapshot(
        session: AsyncSession,
        agent_session: UserAgentSession | None,
    ) -> SessionSnapshot | None:
        if agent_session is None:
            return None
        user = await session.get(UserSession, agent_session.user_id)
        if user is None:
            return None
        return to_snapshot(user, agent_session)

    async def _require(self, session: AsyncSession, session_id: str) -> UserAgentSession:
        row = await self._select_agent(session, UserAgentSession.session_id == session_id)
        if row is None:
            raise LookupError(f"session {session_id!r} is not found")
        return row
