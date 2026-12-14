"""escalation ttl fields

Revision ID: ef6274257fac
Revises: ca2c7c5be9f8
Create Date: 2026-12-14 13:45:47.303057

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ef6274257fac"
down_revision: str | Sequence[str] | None = "ca2c7c5be9f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_sessions",
        sa.Column("escalation_activity_at", sa.DateTime(timezone=True), nullable=True),
        schema="tg_bot",
    )
    op.add_column(
        "user_sessions",
        sa.Column("escalation_expires_at", sa.DateTime(timezone=True), nullable=True),
        schema="tg_bot",
    )


def downgrade() -> None:
    op.drop_column("user_sessions", "escalation_expires_at", schema="tg_bot")
    op.drop_column("user_sessions", "escalation_activity_at", schema="tg_bot")
