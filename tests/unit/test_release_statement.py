"""Регрессия: ``release_if_escalated`` обязан вернуть тред/топик ДО обнуления колонки.

PostgreSQL отдаёт в ``RETURNING`` значения *после* обновления, поэтому прежний
вариант ``... .values(external_thread_id=None).returning(external_thread_id)``
возвращал ``NULL`` и мост никогда не закрывал карточку/топик.
"""

from __future__ import annotations

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.dml import Update

from tg_universal_bot.repository import build_release_statement as tg_release_statement
from web_chat_widget.repository import build_release_statement as web_release_statement


def compile_sql(statement: Update) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def returning_clause(sql: str) -> str:
    return sql.split("RETURNING", 1)[1]


def test_web_release_statement_returns_pre_update_thread_id() -> None:
    sql = compile_sql(web_release_statement("web:test:session"))

    assert "SET is_escalated" in sql
    assert "FROM released_session" in sql
    returning = returning_clause(sql)
    assert "released_session.external_thread_id" in returning
    # Значение колонки после обновления всегда NULL — читать его нельзя.
    assert "chat_sessions.external_thread_id" not in returning


def test_tg_release_statement_returns_pre_update_topic_id() -> None:
    sql = compile_sql(tg_release_statement("tg:test:session"))

    assert "SET is_escalated" in sql
    assert "FROM released_session" in sql
    returning = returning_clause(sql)
    assert "released_session.topic_id" in returning
    assert "user_agent_sessions.topic_id" not in returning
