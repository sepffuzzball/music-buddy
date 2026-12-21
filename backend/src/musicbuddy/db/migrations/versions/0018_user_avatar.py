"""Store the Plex avatar thumbnail URL on users.

Revision ID: 0018_user_avatar
Revises: 0017_plex_login
Create Date: 2026-12-21 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0018_user_avatar"
down_revision: str | None = "0017_plex_login"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS plex_thumb text")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS plex_thumb")
