"""Интеграционный тест схемы ``tg_bot`` и репозитория сессий на реальном PostgreSQL.

Запускается только через ``make test-integration``: параметры подключения берутся из
``.env.test`` (тестовый стек ``ai-runner``), миграции применяются перед прогоном.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from ai_runner_client.db.base import create_session_factory
from tg_universal_bot.repository import TgSessionRepository

DATABASE_URL = os.getenv("DATABASE_URL")

pytestmark = pytest.mark.skipif(DATABASE_URL is None, reason="DATABASE_URL is not set")


async def test_user_sessions_roundtrip_in_tg_bot_schema() -> None:
    assert DATABASE_URL is not None
    engine, session_factory = create_session_factory(DATABASE_URL)
    user_id = uuid.uuid4().int % 10**12
    session_id = f"tg:itest:{user_id}:dental-support"
    try:
        async with engine.connect() as connection:
            exists = await connection.scalar(text("SELECT to_regclass('tg_bot.user_sessions')"))
            agent_sessions_exists = await connection.scalar(text("SELECT to_regclass('tg_bot.user_agent_sessions')"))
        assert exists == "tg_bot.user_sessions"
        assert agent_sessions_exists == "tg_bot.user_agent_sessions"

        await _roundtrip(session_factory, user_id, session_id)
    finally:
        await _cleanup(engine)


async def test_agent_id_columns_are_nullable_and_backfilled_lazily() -> None:
    """Expand-фаза: ``agent_id``/``active_agent_id`` nullable и заполняются лениво."""
    assert DATABASE_URL is not None
    engine, session_factory = create_session_factory(DATABASE_URL)
    user_id = uuid.uuid4().int % 10**12
    legacy_session_id = f"tg:itest:{user_id}:dental-support"
    agent_id = 4242
    try:
        repository = TgSessionRepository(session_factory)
        created = await repository.get_or_create_session(
            user_id=user_id,
            chat_id=user_id,
            service_code="tg_itest",
            default_agent="Dental Support",
            session_id=legacy_session_id,
        )
        # Старый конфиг: привязки по agent_id нет, session_id остаётся slug-формата.
        assert created.agent_id is None
        assert created.active_agent_id is None
        assert created.session_id == legacy_session_id

        refreshed = await repository.ensure_agent_id(session_id=legacy_session_id, agent_id=agent_id)
        assert refreshed is not None
        assert refreshed.agent_id == agent_id
        assert refreshed.active_agent_id == agent_id
        assert refreshed.session_id == f"tg:itest:{user_id}:{agent_id}"

        # Повторный вызов идемпотентен: привязка не теряется и не переписывается.
        again = await repository.ensure_agent_id(session_id=refreshed.session_id, agent_id=agent_id)
        assert again is not None
        assert again.agent_id == agent_id
        assert again.session_id == refreshed.session_id
    finally:
        await _cleanup(engine)


async def _roundtrip(session_factory: Any, user_id: int, session_id: str) -> None:
    repository = TgSessionRepository(session_factory)
    created = await repository.get_or_create_session(
        user_id=user_id,
        chat_id=user_id,
        service_code="tg_itest",
        default_agent="Dental Support",
        session_id=session_id,
    )
    assert created.is_escalated is False
    assert created.last_escalation_id is None

    await repository.mark_escalated(session_id, topic_id=user_id, escalation_id=7)
    escalated = await repository.get_session_by_topic_id(user_id)
    assert escalated is not None
    assert escalated.session_id == session_id
    assert escalated.is_escalated is True
    assert escalated.last_escalation_id == 7

    await repository.clear_escalation(session_id)
    released = await repository.get_session_by_session_id(session_id)
    assert released is not None
    assert released.is_escalated is False
    assert released.topic_id is None
    # last_escalation_id сохраняется и после release (защита от дублей at-least-once).
    assert released.last_escalation_id == 7


async def _cleanup(engine: Any) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text("DELETE FROM tg_bot.user_sessions WHERE service_code = 'tg_itest'"),
        )
    await engine.dispose()
