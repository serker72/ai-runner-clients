"""initial web_widget tables

Revision ID: 6ade61480583
Revises:
Create Date: 2026-12-13 16:49:23.629080

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6ade61480583"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "web_widget"


def upgrade() -> None:
    op.create_table(
        "chat_sessions",
        sa.Column("session_id", sa.String(length=255), nullable=False),
        sa.Column("service_code", sa.String(length=128), nullable=False),
        sa.Column("visitor_name", sa.String(length=255), nullable=True),
        sa.Column("page_url", sa.Text(), nullable=True),
        sa.Column("is_escalated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("bridge_type", sa.String(length=32), nullable=True),
        sa.Column("external_thread_id", sa.String(length=255), nullable=True),
        sa.Column("last_escalation_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("session_id", name=op.f("pk_chat_sessions")),
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_web_widget_chat_sessions_external_thread_id"),
        "chat_sessions",
        ["external_thread_id"],
        unique=False,
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_web_widget_chat_sessions_last_escalation_id"),
        "chat_sessions",
        ["last_escalation_id"],
        unique=False,
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_web_widget_chat_sessions_service_code"),
        "chat_sessions",
        ["service_code"],
        unique=False,
        schema=SCHEMA,
    )
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"],
            [f"{SCHEMA}.chat_sessions.session_id"],
            name=op.f("fk_chat_messages_session_id_chat_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_messages")),
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_web_widget_chat_messages_created_at"),
        "chat_messages",
        ["created_at"],
        unique=False,
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_web_widget_chat_messages_session_id"),
        "chat_messages",
        ["session_id"],
        unique=False,
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_web_widget_chat_messages_session_id"),
        table_name="chat_messages",
        schema=SCHEMA,
    )
    op.drop_index(
        op.f("ix_web_widget_chat_messages_created_at"),
        table_name="chat_messages",
        schema=SCHEMA,
    )
    op.drop_table("chat_messages", schema=SCHEMA)
    op.drop_index(
        op.f("ix_web_widget_chat_sessions_service_code"),
        table_name="chat_sessions",
        schema=SCHEMA,
    )
    op.drop_index(
        op.f("ix_web_widget_chat_sessions_last_escalation_id"),
        table_name="chat_sessions",
        schema=SCHEMA,
    )
    op.drop_index(
        op.f("ix_web_widget_chat_sessions_external_thread_id"),
        table_name="chat_sessions",
        schema=SCHEMA,
    )
    op.drop_table("chat_sessions", schema=SCHEMA)
