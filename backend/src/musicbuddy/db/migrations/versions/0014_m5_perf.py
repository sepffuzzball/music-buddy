"""PERF-01 indexes for wanted downloads and listening statistics.

Revision ID: 0014_m5_perf
Revises: 0013_m5
Create Date: 2026-12-18 07:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from alembic import op
from sqlalchemy import text

revision: str = "0014_m5_perf"
down_revision: str | None = "0013_m5"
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


def _create_index(
    name: str,
    table: str,
    columns: Sequence[Any],
    **kwargs: Any,
) -> None:
    _drop_invalid_index(name)
    op.create_index(
        name,
        table,
        columns,
        postgresql_concurrently=True,
        if_not_exists=True,
        **kwargs,
    )


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _create_index(
            "ix_jobs_pending_download_tidal_id",
            "jobs",
            [text("jsonb_extract_path_text(payload, 'tidal_id')")],
            postgresql_where=text(
                "kind = 'download' AND status = 'pending_approval'"
            ),
        )
        _create_index(
            "ix_listens_rollup_artist",
            "listens",
            ["artist_name", "release_name", "track_name", "listened_at"],
            postgresql_include=["artist_id"],
        )
        _create_index(
            "ix_listens_rollup_user",
            "listens",
            ["user_id", "artist_name", "release_name", "track_name", "listened_at"],
            postgresql_include=["artist_id"],
        )
        _create_index(
            "ix_listens_hour_weekday_utc",
            "listens",
            [
                text(
                    "((extract(hour FROM timezone('UTC', listened_at)))::smallint)"
                ),
                text(
                    "((extract(isodow FROM timezone('UTC', listened_at)))::smallint)"
                ),
            ],
            postgresql_include=["listened_at", "duration_ms", "user_id"],
        )
        _create_index(
            "ix_listens_artist_user_listened_at",
            "listens",
            ["artist_name", "user_id", "listened_at"],
        )
        _create_index(
            "ix_listens_artist_listened_at",
            "listens",
            ["artist_name", "listened_at"],
        )
        _create_index(
            "ix_listens_listened_at_artist",
            "listens",
            ["listened_at"],
            postgresql_include=["artist_name", "user_id"],
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in (
            "ix_listens_listened_at_artist",
            "ix_listens_artist_listened_at",
            "ix_listens_artist_user_listened_at",
            "ix_listens_hour_weekday_utc",
            "ix_listens_rollup_user",
            "ix_listens_rollup_artist",
            "ix_jobs_pending_download_tidal_id",
        ):
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
