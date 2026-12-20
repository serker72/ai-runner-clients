"""Интеграционный тест схемы ``tg_bot`` и репозитория сессий на реальном PostgreSQL.

Запускается только через ``make test-integration``: параметры подключения берутся из
``.env.test`` (тестовый стек ``ai-runner``), миграции применяются перед прогоном.
"""

from __future__ import annotations

import os
import uuid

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
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM tg_bot.user_sessions WHERE service_code = 'tg_itest'"),
            )
        await engine.dispose()
