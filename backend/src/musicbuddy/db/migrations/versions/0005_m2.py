"""M2 schema: monitoring, releases, notifications, rate limiting and settings.

Revision ID: 0005_m2
Revises: 0004_job_claims
Create Date: 2026-12-17 00:05:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_m2"
down_revision: str | None = "0004_job_claims"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "needs_approval",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column("users", sa.Column("quota_artists_week", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("quota_gb_week", sa.Integer(), nullable=True))

    op.add_column(
        "artists",
        sa.Column(
            "release_types",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[\"album\", \"ep\", \"single\"]'::jsonb"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE artists SET policy = 'all' "
        "WHERE policy NOT IN ('all', 'albums', 'albums_eps', 'future')"
    )
    op.create_check_constraint(
        "ck_artists_policy",
        "artists",
        "policy IN ('all', 'albums', 'albums_eps', 'future')",
    )

    op.add_column(
        "jobs",
        sa.Column(
            "extra",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_jobs_status",
        "jobs",
        "status IN ('pending_approval', 'queued', 'running', 'paused', "
        "'cancelled', 'done', 'failed')",
    )

    op.create_table(
        "releases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("artist_id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("kind", sa.String(length=32), server_default=sa.text("'album'"), nullable=False),
        sa.Column("release_date", sa.Date(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("mbid", sa.String(length=64), nullable=True),
        sa.Column("tidal_id", sa.String(length=64), nullable=True),
        sa.Column(
            "status", sa.String(length=32), server_default=sa.text("'announced'"), nullable=False
        ),
        sa.Column("first_check", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_check", sa.DateTime(timezone=True), nullable=True),
        sa.Column("album_id", sa.Integer(), nullable=True),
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
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('album', 'ep', 'single', 'live', 'compilation', 'remix', 'other')",
            name="ck_releases_kind",
        ),
        sa.CheckConstraint(
            "source IN ('musicbrainz', 'tidal', 'listenbrainz')",
            name="ck_releases_source",
        ),
        sa.CheckConstraint(
            "status IN ('announced', 'available', 'queued', 'downloaded', "
            "'not_on_tidal', 'skipped', 'superseded')",
            name="ck_releases_status",
        ),
        sa.ForeignKeyConstraint(["artist_id"], ["artists.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["album_id"], ["albums.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_releases_artist_id", "releases", ["artist_id"])
    op.create_index(
        "uq_releases_mbid",
        "releases",
        ["mbid"],
        unique=True,
        postgresql_where=sa.text("mbid IS NOT NULL"),
    )
    op.create_index(
        "uq_releases_tidal_id",
        "releases",
        ["tidal_id"],
        unique=True,
        postgresql_where=sa.text("tidal_id IS NOT NULL"),
    )
    op.create_index("ix_releases_status_next_check", "releases", ["status", "next_check"])
    op.create_index("ix_releases_release_date", "releases", ["release_date"])

    op.create_table(
        "notifications",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_notifications_user_id_read_at", "notifications", ["user_id", "read_at"])

    op.create_table(
        "rate_buckets",
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column("tokens", sa.Float(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("host"),
    )

    op.create_table(
        "provider_state",
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("consecutive_429", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("backoff_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("provider"),
    )

    op.create_table(
        "usage_daily",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("tracks", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.PrimaryKeyConstraint("day", "provider"),
    )

    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column(
            "value",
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
        sa.PrimaryKeyConstraint("key"),
    )

    op.create_table(
        "scheduler_runs",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("last_run", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_run", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("name"),
    )


def downgrade() -> None:
    op.drop_table("scheduler_runs")
    op.drop_table("app_settings")
    op.drop_table("usage_daily")
    op.drop_table("provider_state")
    op.drop_table("rate_buckets")
    op.drop_index("ix_notifications_user_id_read_at", table_name="notifications")
    op.drop_table("notifications")
    op.drop_index("ix_releases_release_date", table_name="releases")
    op.drop_index("ix_releases_status_next_check", table_name="releases")
    op.drop_index("uq_releases_tidal_id", table_name="releases")
    op.drop_index("uq_releases_mbid", table_name="releases")
    op.drop_index("ix_releases_artist_id", table_name="releases")
    op.drop_table("releases")

    op.drop_constraint("ck_jobs_status", "jobs", type_="check")
    op.drop_column("jobs", "extra")
    op.drop_constraint("ck_artists_policy", "artists", type_="check")
    op.drop_column("artists", "release_types")
    op.drop_column("users", "quota_gb_week")
    op.drop_column("users", "quota_artists_week")
    op.drop_column("users", "needs_approval")
