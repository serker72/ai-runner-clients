"""chat session agent id

Revision ID: c3f81ab5d942
Revises: 4f88135a71fa
Create Date: 2026-12-27 10:05:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f81ab5d942"
down_revision: str | Sequence[str] | None = "4f88135a71fa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "web_widget"


def upgrade() -> None:
    """Expand-фаза: nullable ``agent_id`` без backfill, привязка по имени сохраняется."""
    op.add_column(
        "chat_sessions",
        sa.Column("agent_id", sa.Integer(), nullable=True),
        schema=SCHEMA,
    )
    op.create_index(
        op.f("ix_chat_sessions_agent_id"),
        "chat_sessions",
        ["agent_id"],
        unique=False,
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_chat_sessions_agent_id"), table_name="chat_sessions", schema=SCHEMA)
    op.drop_column("chat_sessions", "agent_id", schema=SCHEMA)
