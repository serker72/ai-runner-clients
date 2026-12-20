"""per-agent sessions

Revision ID: d4a7e9c1b2f3
Revises: b7d1c4e2a9f0
Create Date: 2026-12-20 18:45:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4a7e9c1b2f3"
down_revision: str | Sequence[str] | None = "b7d1c4e2a9f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "tg_bot"


def upgrade() -> None:
    op.create_table(
        "user_agent_sessions",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("agent_name", sa.String(length=255), nullable=False),
        sa.Column("session_id", sa.String(length=255), nullable=False),
        sa.Column("is_escalated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("topic_id", sa.BigInteger(), nullable=True),
        sa.Column("last_escalation_id", sa.BigInteger(), nullable=True),
        sa.Column("cancel_message_id", sa.BigInteger(), nullable=True),
        sa.Column("escalation_activity_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("escalation_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["tg_bot.user_sessions.user_id"],
            name=op.f("fk_user_agent_sessions_user_id_user_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_user_agent_sessions")),
        sa.UniqueConstraint(
            "user_id",
            "agent_name",
            name="uq_user_agent_sessions_user_id_agent_name",
        ),
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_agent_sessions_session_id"),
        "user_agent_sessions",
        ["session_id"],
        unique=True,
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_agent_sessions_topic_id"),
        "user_agent_sessions",
        ["topic_id"],
        unique=False,
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_agent_sessions_last_escalation_id"),
        "user_agent_sessions",
        ["last_escalation_id"],
        unique=False,
        schema=SCHEMA,
    )

    # Переносим существующее поагентное состояние (у пользователя был один агент).
    op.execute(
        sa.text(
            """
            INSERT INTO tg_bot.user_agent_sessions (
                user_id,
                agent_name,
                session_id,
                is_escalated,
                topic_id,
                last_escalation_id,
                cancel_message_id,
                escalation_activity_at,
                escalation_expires_at,
                updated_at
            )
            SELECT
                user_id,
                active_agent,
                session_id,
                is_escalated,
                topic_id,
                last_escalation_id,
                cancel_message_id,
                escalation_activity_at,
                escalation_expires_at,
                updated_at
            FROM tg_bot.user_sessions
            """
        )
    )

    op.drop_index(op.f("ix_user_sessions_last_escalation_id"), table_name="user_sessions", schema=SCHEMA)
    op.drop_index(op.f("ix_user_sessions_topic_id"), table_name="user_sessions", schema=SCHEMA)
    op.drop_index(op.f("ix_user_sessions_session_id"), table_name="user_sessions", schema=SCHEMA)
    op.drop_column("user_sessions", "escalation_expires_at", schema=SCHEMA)
    op.drop_column("user_sessions", "escalation_activity_at", schema=SCHEMA)
    op.drop_column("user_sessions", "cancel_message_id", schema=SCHEMA)
    op.drop_column("user_sessions", "last_escalation_id", schema=SCHEMA)
    op.drop_column("user_sessions", "topic_id", schema=SCHEMA)
    op.drop_column("user_sessions", "is_escalated", schema=SCHEMA)
    op.drop_column("user_sessions", "session_id", schema=SCHEMA)


def downgrade() -> None:
    op.add_column("user_sessions", sa.Column("session_id", sa.String(length=255), nullable=True), schema=SCHEMA)
    op.add_column(
        "user_sessions",
        sa.Column("is_escalated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        schema=SCHEMA,
    )
    op.add_column("user_sessions", sa.Column("topic_id", sa.BigInteger(), nullable=True), schema=SCHEMA)
    op.add_column("user_sessions", sa.Column("last_escalation_id", sa.BigInteger(), nullable=True), schema=SCHEMA)
    op.add_column("user_sessions", sa.Column("cancel_message_id", sa.BigInteger(), nullable=True), schema=SCHEMA)
    op.add_column(
        "user_sessions",
        sa.Column("escalation_activity_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "user_sessions",
        sa.Column("escalation_expires_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.execute(
        sa.text(
            """
            UPDATE tg_bot.user_sessions AS us
            SET
                session_id = uas.session_id,
                is_escalated = uas.is_escalated,
                topic_id = uas.topic_id,
                last_escalation_id = uas.last_escalation_id,
                cancel_message_id = uas.cancel_message_id,
                escalation_activity_at = uas.escalation_activity_at,
                escalation_expires_at = uas.escalation_expires_at
            FROM tg_bot.user_agent_sessions AS uas
            WHERE uas.user_id = us.user_id AND uas.agent_name = us.active_agent
            """
        )
    )
    op.alter_column("user_sessions", "session_id", nullable=False, schema=SCHEMA)
    op.create_index(
        op.f("ix_user_sessions_session_id"),
        "user_sessions",
        ["session_id"],
        unique=True,
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_sessions_topic_id"),
        "user_sessions",
        ["topic_id"],
        unique=False,
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_sessions_last_escalation_id"),
        "user_sessions",
        ["last_escalation_id"],
        unique=False,
        schema=SCHEMA,
    )
    op.drop_index(op.f("ix_user_agent_sessions_last_escalation_id"), table_name="user_agent_sessions", schema=SCHEMA)
    op.drop_index(op.f("ix_user_agent_sessions_topic_id"), table_name="user_agent_sessions", schema=SCHEMA)
    op.drop_index(op.f("ix_user_agent_sessions_session_id"), table_name="user_agent_sessions", schema=SCHEMA)
    op.drop_table("user_agent_sessions", schema=SCHEMA)
