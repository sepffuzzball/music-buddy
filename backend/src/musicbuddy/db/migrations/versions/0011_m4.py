"""M4 discovery schema: recommendations, feedback, prefs, auto-adds, similar cache.

Revision ID: 0011_m4
Revises: 0010_m3_fixes
Create Date: 2026-12-18 04:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_m4"
down_revision: str | None = "0010_m3_fixes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "recommendations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("artist_key", sa.String(length=300), nullable=False),
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("artist_mbid", sa.String(length=64), nullable=True),
        sa.Column("tidal_id", sa.String(length=64), nullable=True),
        sa.Column("image", sa.Text(), nullable=True),
        sa.Column(
            "genres",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "top_tracks",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("tidal_url", sa.Text(), nullable=True),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("raw_score", sa.Float(), nullable=False),
        sa.Column(
            "sources",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "explanation",
            sa.String(length=500),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("score BETWEEN 0 AND 100", name="ck_recommendations_score"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_recommendations_user_artist",
        "recommendations",
        ["user_id", "artist_key"],
        unique=True,
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    op.create_index(
        "uq_recommendations_household_artist",
        "recommendations",
        ["artist_key"],
        unique=True,
        postgresql_where=sa.text("user_id IS NULL"),
    )
    op.create_index(
        "ix_recommendations_user_score",
        "recommendations",
        ["user_id", sa.text("score DESC")],
    )

    op.create_table(
        "discovery_feedback",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("artist_key", sa.String(length=300), nullable=False),
        sa.Column("artist_mbid", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('dismissed', 'snoozed')", name="ck_discovery_feedback_kind"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "artist_key", name="uq_discovery_feedback_user_artist"
        ),
    )
    op.create_index(
        "ix_discovery_feedback_user_id", "discovery_feedback", ["user_id"]
    )

    op.create_table(
        "discovery_prefs",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column(
            "auto_add",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "min_score",
            sa.Integer(),
            server_default=sa.text("70"),
            nullable=False,
        ),
        sa.Column(
            "weekly_cap",
            sa.Integer(),
            server_default=sa.text("2"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "min_score BETWEEN 0 AND 100", name="ck_discovery_prefs_min_score"
        ),
        sa.CheckConstraint(
            "weekly_cap BETWEEN 0 AND 20", name="ck_discovery_prefs_weekly_cap"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )

    op.create_table(
        "discovery_auto_adds",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("artist_id", sa.Integer(), nullable=True),
        sa.Column("artist_key", sa.String(length=300), nullable=False),
        sa.Column("album_job_id", sa.Integer(), nullable=True),
        sa.Column("promoted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["album_job_id"], ["jobs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["artist_id"], ["artists.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_discovery_auto_adds_user_created",
        "discovery_auto_adds",
        ["user_id", "created_at"],
    )

    op.create_table(
        "similar_cache",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("seed_key", sa.String(length=300), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('listenbrainz', 'lastfm', 'tidal')",
            name="ck_similar_cache_source",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source", "seed_key", name="uq_similar_cache_source_seed"
        ),
    )


def downgrade() -> None:
    op.drop_table("similar_cache")
    op.drop_index(
        "ix_discovery_auto_adds_user_created", table_name="discovery_auto_adds"
    )
    op.drop_table("discovery_auto_adds")
    op.drop_table("discovery_prefs")
    op.drop_index("ix_discovery_feedback_user_id", table_name="discovery_feedback")
    op.drop_table("discovery_feedback")
    op.drop_table("recommendations")
