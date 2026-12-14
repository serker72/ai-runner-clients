"""cancel message id

Revision ID: b7d1c4e2a9f0
Revises: ef6274257fac
Create Date: 2026-12-14 15:10:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d1c4e2a9f0"
down_revision: str | Sequence[str] | None = "ef6274257fac"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_sessions",
        sa.Column("cancel_message_id", sa.BigInteger(), nullable=True),
        schema="tg_bot",
    )


def downgrade() -> None:
    op.drop_column("user_sessions", "cancel_message_id", schema="tg_bot")
