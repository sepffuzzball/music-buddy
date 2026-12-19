"""Track nightly metadata verification attempts to avoid starvation.

Revision ID: 0016_m5_verify
Revises: 0015_m5_stats
Create Date: 2026-12-19 08:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0016_m5_verify"
down_revision: str | None = "0015_m5_stats"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE albums ADD COLUMN IF NOT EXISTS "
        "verify_attempted_at timestamptz"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE albums DROP COLUMN IF EXISTS verify_attempted_at")
