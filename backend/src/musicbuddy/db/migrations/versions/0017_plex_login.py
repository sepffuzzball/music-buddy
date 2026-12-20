"""Persist Plex login grants separately from profile and role state.

Revision ID: 0017_plex_login
Revises: 0016_m5_verify
Create Date: 2026-12-20 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0017_plex_login"
down_revision: str | None = "0016_m5_verify"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
        "plex_login_granted boolean NOT NULL DEFAULT false"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS plex_login_granted")
