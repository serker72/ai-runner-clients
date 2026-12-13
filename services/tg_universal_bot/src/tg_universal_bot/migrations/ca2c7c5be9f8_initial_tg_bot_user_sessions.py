"""initial tg_bot user_sessions

Revision ID: ca2c7c5be9f8
Revises:
Create Date: 2026-12-13 14:49:35.462868

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ca2c7c5be9f8"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "tg_bot"


def upgrade() -> None:
    op.create_table(
        "user_sessions",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("service_code", sa.String(length=128), nullable=False),
        sa.Column("active_agent", sa.String(length=255), nullable=False),
        sa.Column("session_id", sa.String(length=255), nullable=False),
        sa.Column("is_escalated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("topic_id", sa.BigInteger(), nullable=True),
        sa.Column("last_escalation_id", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_sessions")),
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_sessions_service_code"),
        "user_sessions",
        ["service_code"],
        unique=False,
        schema=SCHEMA,
    )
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


def downgrade() -> None:
    op.drop_index(op.f("ix_user_sessions_last_escalation_id"), table_name="user_sessions", schema=SCHEMA)
    op.drop_index(op.f("ix_user_sessions_topic_id"), table_name="user_sessions", schema=SCHEMA)
    op.drop_index(op.f("ix_user_sessions_session_id"), table_name="user_sessions", schema=SCHEMA)
    op.drop_index(op.f("ix_user_sessions_service_code"), table_name="user_sessions", schema=SCHEMA)
    op.drop_table("user_sessions", schema=SCHEMA)
