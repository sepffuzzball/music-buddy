"""M3 listening schema: Plex accounts, listens, playback sessions, now playing, relay.

Revision ID: 0009_m3
Revises: 0008_outbox_dest
Create Date: 2026-12-18 02:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_m3"
down_revision: str | None = "0008_outbox_dest"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "plex_accounts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("server_account_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("plex_account_id", sa.BigInteger(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("server_account_id", name="uq_plex_accounts_server_account_id"),
    )

    op.create_table(
        "listens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("server_account_id", sa.Integer(), nullable=True),
        sa.Column("listened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("played_ms", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("client", sa.String(length=16), nullable=False),
        sa.Column("artist_name", sa.String(length=512), nullable=False),
        sa.Column("track_name", sa.String(length=512), nullable=False),
        sa.Column("release_name", sa.String(length=512), nullable=True),
        sa.Column("recording_mbid", sa.String(length=64), nullable=True),
        sa.Column(
            "artist_mbids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("release_mbid", sa.String(length=64), nullable=True),
        sa.Column("isrc", sa.String(length=32), nullable=True),
        sa.Column("tidal_id", sa.String(length=64), nullable=True),
        sa.Column("plex_rating_key", sa.String(length=64), nullable=True),
        sa.Column("track_id", sa.Integer(), nullable=True),
        sa.Column("artist_id", sa.Integer(), nullable=True),
        sa.Column(
            "match_status",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "sources",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "extra",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('plex_webhook', 'plex_history', 'listenbrainz', "
            "'import_listenbrainz', 'import_lastfm')",
            name="ck_listens_source",
        ),
        sa.CheckConstraint(
            "client IN ('plexamp', 'plex', 'music_assistant', 'other')",
            name="ck_listens_client",
        ),
        sa.CheckConstraint(
            "match_status IN ('pending', 'matched', 'unmatched')",
            name="ck_listens_match_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["track_id"], ["tracks.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["artist_id"], ["artists.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_listens_user_id_listened_at", "listens", ["user_id", "listened_at"])
    op.create_index("ix_listens_match_status", "listens", ["match_status"])
    op.create_index("ix_listens_plex_rating_key", "listens", ["plex_rating_key"])
    op.create_index("ix_listens_recording_mbid", "listens", ["recording_mbid"])
    op.create_index(
        "ix_listens_unattributed_server_account_id",
        "listens",
        ["server_account_id"],
        postgresql_where=sa.text("user_id IS NULL"),
    )

    op.create_table(
        "playback_sessions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("server_account_id", sa.Integer(), nullable=False),
        sa.Column("player_uuid", sa.String(length=255), nullable=False),
        sa.Column("rating_key", sa.String(length=64), nullable=False),
        sa.Column(
            "state",
            sa.String(length=16),
            server_default=sa.text("'playing'"),
            nullable=False,
        ),
        sa.Column(
            "accumulated_ms",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_offset_ms", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "scrobbled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("listen_id", sa.Integer(), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('playing', 'paused', 'stopped')",
            name="ck_playback_sessions_state",
        ),
        sa.ForeignKeyConstraint(["listen_id"], ["listens.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_playback_sessions_open",
        "playback_sessions",
        ["server_account_id", "player_uuid", "rating_key"],
        unique=True,
        postgresql_where=sa.text("state != 'stopped'"),
    )

    op.create_table(
        "now_playing",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("server_account_id", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("player_key", sa.String(length=255), nullable=False),
        sa.Column("client", sa.String(length=32), nullable=False),
        sa.Column("artist", sa.String(length=512), nullable=False),
        sa.Column("track", sa.String(length=512), nullable=False),
        sa.Column("release", sa.String(length=512), nullable=True),
        sa.Column("rating_key", sa.String(length=64), nullable=True),
        sa.Column("cover", sa.String(length=512), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("position_ms", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("state IN ('playing', 'paused')", name="ck_now_playing_state"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source", "player_key", name="uq_now_playing_source_player_key"
        ),
    )

    op.create_table(
        "relay_outbox",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("listen_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("target", sa.String(length=16), nullable=False),
        sa.Column(
            "state",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=200), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "target IN ('listenbrainz', 'lastfm')", name="ck_relay_outbox_target"
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'sent', 'failed')", name="ck_relay_outbox_state"
        ),
        sa.ForeignKeyConstraint(["listen_id"], ["listens.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "listen_id", "target", name="uq_relay_outbox_listen_target"
        ),
    )


def downgrade() -> None:
    op.drop_table("relay_outbox")
    op.drop_table("now_playing")
    op.drop_index("uq_playback_sessions_open", table_name="playback_sessions")
    op.drop_table("playback_sessions")
    op.drop_index("ix_listens_unattributed_server_account_id", table_name="listens")
    op.drop_index("ix_listens_recording_mbid", table_name="listens")
    op.drop_index("ix_listens_plex_rating_key", table_name="listens")
    op.drop_index("ix_listens_match_status", table_name="listens")
    op.drop_index("ix_listens_user_id_listened_at", table_name="listens")
    op.drop_table("listens")
    op.drop_table("plex_accounts")
