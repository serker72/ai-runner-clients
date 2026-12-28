"""escalation activity fields

Revision ID: d7e8f9a0b1c2
Revises: c3f81ab5d942
Create Date: 2026-12-28 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7e8f9a0b1c2"
down_revision: str | Sequence[str] | None = "c3f81ab5d942"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "web_widget"


def upgrade() -> None:
    op.add_column(
        "chat_sessions",
        sa.Column("operator_replied_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "chat_sessions",
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.execute(
        sa.text(
            """
            UPDATE web_widget.chat_sessions
            SET last_activity_at = escalation_activity_at
            WHERE last_activity_at IS NULL
            """
        )
    )


def downgrade() -> None:
    op.drop_column("chat_sessions", "last_activity_at", schema=SCHEMA)
    op.drop_column("chat_sessions", "operator_replied_at", schema=SCHEMA)
