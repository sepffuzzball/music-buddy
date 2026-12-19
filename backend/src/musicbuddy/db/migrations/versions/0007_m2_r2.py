"""M2 second-round fixes: outbox retries and usage ledger dedupe keys.

Revision ID: 0007_m2_r2
Revises: 0006_m2_fixes
Create Date: 2026-12-18 00:10:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_m2_r2"
down_revision: str | None = "0006_m2_fixes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "notifications",
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "notifications",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "notifications",
        sa.Column("last_error", sa.String(length=200), nullable=True),
    )

    op.add_column(
        "usage_ledger",
        sa.Column("dedupe_key", sa.String(length=200), nullable=True),
    )
    op.create_unique_constraint(
        "uq_usage_ledger_dedupe_key", "usage_ledger", ["dedupe_key"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_usage_ledger_dedupe_key", "usage_ledger", type_="unique")
    op.drop_column("usage_ledger", "dedupe_key")

    op.drop_column("notifications", "last_error")
    op.drop_column("notifications", "next_attempt_at")
    op.drop_column("notifications", "attempts")
