"""M5 stats indexes for listen matching and listening statistics.

Revision ID: 0015_m5_stats
Revises: 0014_m5_perf
Create Date: 2026-12-19 07:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0015_m5_stats"
down_revision: str | None = "0014_m5_perf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _drop_invalid_index(index_name: str) -> None:
    """Drop an INVALID index left behind by an interrupted concurrent build."""
    valid = (
        op.get_bind()
        .execute(
            text(
                "SELECT i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND c.relname = :name"
            ),
            {"name": index_name},
        )
        .scalar()
    )
    if valid is False:
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"')


def _create_expression_index(name: str, definition: str) -> None:
    _drop_invalid_index(name)
    op.execute(
        f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" {definition}'
    )


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # Plex rating key lookups in listen matching: exact key first, then the
        # alias array by JSONB containment.
        _create_expression_index(
            "ix_tracks_plex_rating_key",
            "ON tracks ((extra ->> 'plex_rating_key'))",
        )
        _create_expression_index(
            "ix_tracks_plex_rating_key_aliases",
            "ON tracks USING gin "
            "((extra -> 'plex_rating_key_aliases') jsonb_path_ops)",
        )
        # Narrower rollup indexes for listening stats: the stats query only
        # needs the key columns and listened_at for index-only scans, not
        # artist_id, which 0014 included.
        _create_expression_index(
            "ix_listens_stats_artist",
            "ON listens (artist_name, release_name, track_name, listened_at)",
        )
        _create_expression_index(
            "ix_listens_stats_user",
            "ON listens "
            "(user_id, artist_name, release_name, track_name, listened_at)",
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in (
            "ix_listens_stats_user",
            "ix_listens_stats_artist",
            "ix_tracks_plex_rating_key_aliases",
            "ix_tracks_plex_rating_key",
        ):
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
