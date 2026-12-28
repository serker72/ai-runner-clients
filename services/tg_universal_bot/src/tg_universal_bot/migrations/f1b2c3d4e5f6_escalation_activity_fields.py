"""escalation activity fields

Revision ID: f1b2c3d4e5f6
Revises: a1c9f4d7b2e5
Create Date: 2026-12-28 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "a1c9f4d7b2e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "tg_bot"


def upgrade() -> None:
    op.add_column(
        "user_agent_sessions",
        sa.Column("operator_replied_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "user_agent_sessions",
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.execute(
        sa.text(
            """
            UPDATE tg_bot.user_agent_sessions
            SET last_activity_at = escalation_activity_at
            WHERE last_activity_at IS NULL
            """
        )
    )


def downgrade() -> None:
    op.drop_column("user_agent_sessions", "last_activity_at", schema=SCHEMA)
    op.drop_column("user_agent_sessions", "operator_replied_at", schema=SCHEMA)
