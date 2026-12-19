"""M3 listen dedupe, attribution and relay eligibility fixes.

Revision ID: 0010_m3_fixes
Revises: 0009_m3
Create Date: 2026-12-18 03:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_m3_fixes"
down_revision: str | None = "0009_m3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SOURCE_CHECK = (
    "source IN ('plex_webhook', 'plex_history', 'listenbrainz', "
    "'import_listenbrainz', 'import_lastfm')"
)


def upgrade() -> None:
    op.create_table(
        "listen_observations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("listen_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("event_key", sa.String(length=300), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(_SOURCE_CHECK, name="ck_listen_observations_source"),
        sa.ForeignKeyConstraint(["listen_id"], ["listens.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source", "event_key", name="uq_listen_observations_source_event_key"
        ),
    )
    op.create_index(
        "ix_listen_observations_listen_id", "listen_observations", ["listen_id"]
    )

    op.add_column(
        "plex_accounts",
        sa.Column(
            "mapping",
            sa.String(length=16),
            server_default=sa.text("'auto'"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_plex_accounts_mapping",
        "plex_accounts",
        "mapping IN ('auto', 'manual')",
    )

    op.create_index("ix_listens_listened_at_id", "listens", ["listened_at", "id"])
    op.execute("DROP INDEX IF EXISTS ix_listens_unattributed_server_account_id")
    op.create_index(
        "ix_listens_unattributed_server_account_listened_at",
        "listens",
        ["server_account_id", "listened_at"],
        postgresql_where=sa.text("user_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_listens_unattributed_server_account_listened_at", table_name="listens"
    )
    op.create_index(
        "ix_listens_unattributed_server_account_id",
        "listens",
        ["server_account_id"],
        postgresql_where=sa.text("user_id IS NULL"),
    )
    op.drop_index("ix_listens_listened_at_id", table_name="listens")
    op.drop_constraint("ck_plex_accounts_mapping", "plex_accounts", type_="check")
    op.drop_column("plex_accounts", "mapping")
    op.drop_index(
        "ix_listen_observations_listen_id", table_name="listen_observations"
    )
    op.drop_table("listen_observations")
