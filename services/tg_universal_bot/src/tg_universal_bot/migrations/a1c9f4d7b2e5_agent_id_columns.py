"""agent id columns

Revision ID: a1c9f4d7b2e5
Revises: d4a7e9c1b2f3
Create Date: 2026-12-27 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c9f4d7b2e5"
down_revision: str | Sequence[str] | None = "d4a7e9c1b2f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "tg_bot"


def upgrade() -> None:
    """Expand-фаза: nullable-колонки без backfill, существующие привязки по имени сохраняются."""
    op.add_column(
        "user_sessions",
        sa.Column("active_agent_id", sa.Integer(), nullable=True),
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_sessions_active_agent_id"),
        "user_sessions",
        ["active_agent_id"],
        unique=False,
        schema=SCHEMA,
    )
    op.add_column(
        "user_agent_sessions",
        sa.Column("agent_id", sa.Integer(), nullable=True),
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_user_agent_sessions_agent_id"),
        "user_agent_sessions",
        ["agent_id"],
        unique=False,
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_user_agent_sessions_agent_id"), table_name="user_agent_sessions", schema=SCHEMA)
    op.drop_column("user_agent_sessions", "agent_id", schema=SCHEMA)
    op.drop_index(op.f("ix_user_sessions_active_agent_id"), table_name="user_sessions", schema=SCHEMA)
    op.drop_column("user_sessions", "active_agent_id", schema=SCHEMA)
