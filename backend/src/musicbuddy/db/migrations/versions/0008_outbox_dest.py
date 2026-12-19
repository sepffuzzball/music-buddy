"""M2 third-round fixes: per-destination notification delivery state.

Revision ID: 0008_outbox_dest
Revises: 0007_m2_r2
Create Date: 2026-12-18 01:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_outbox_dest"
down_revision: str | None = "0007_m2_r2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "notifications",
        sa.Column(
            "state",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
    )
    op.add_column(
        "notifications",
        sa.Column(
            "deliveries",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_notifications_state",
        "notifications",
        "state IN ('pending', 'delivered', 'failed', 'skipped')",
    )
    op.execute("UPDATE notifications SET state = 'delivered' WHERE delivered_at IS NOT NULL")


def downgrade() -> None:
    op.drop_constraint("ck_notifications_state", "notifications", type_="check")
    op.drop_column("notifications", "deliveries")
    op.drop_column("notifications", "state")
