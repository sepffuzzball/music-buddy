"""M5 schema: review items, album verification timestamp and theme presets.

Revision ID: 0013_m5
Revises: 0012_m4_aliases
Create Date: 2026-12-18 06:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013_m5"
down_revision: str | None = "0012_m4_aliases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_THEMES = "theme IN ('dark', 'light', 'system')"
_NEW_THEMES = (
    "theme IN ('system', 'light', 'dark', 'tokyo-night', 'tokyo-night-storm', "
    "'tokyo-night-day', 'catppuccin-latte', 'catppuccin-frappe', "
    "'catppuccin-macchiato', 'catppuccin-mocha')"
)


def upgrade() -> None:
    op.create_table(
        "review_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'open'"),
            nullable=False,
        ),
        sa.Column("album_id", sa.Integer(), nullable=True),
        sa.Column("track_id", sa.Integer(), nullable=True),
        sa.Column("field", sa.String(length=64), nullable=True),
        sa.Column("current", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("proposed", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=True),
        sa.Column(
            "candidates",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("recommended_track_id", sa.Integer(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=300), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.Integer(), nullable=True),
        sa.CheckConstraint("kind IN ('drift', 'duplicate')", name="ck_review_items_kind"),
        sa.CheckConstraint(
            "status IN ('open', 'applied', 'dismissed')",
            name="ck_review_items_status",
        ),
        sa.CheckConstraint(
            "source IS NULL OR source IN ('musicbrainz', 'tidal', 'coverartarchive')",
            name="ck_review_items_source",
        ),
        sa.ForeignKeyConstraint(["album_id"], ["albums.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["track_id"], ["tracks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["resolved_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_review_items_open_dedupe",
        "review_items",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.create_index(
        "ix_review_items_status_kind_created",
        "review_items",
        ["status", "kind", "created_at"],
    )

    op.add_column(
        "albums",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_albums_verified_at", "albums", ["verified_at"])

    op.alter_column("users", "theme", type_=sa.String(length=32))
    op.drop_constraint("ck_users_theme", "users", type_="check")
    op.create_check_constraint("ck_users_theme", "users", _NEW_THEMES)


def downgrade() -> None:
    op.drop_constraint("ck_users_theme", "users", type_="check")
    op.execute(
        "UPDATE users SET theme = 'light' "
        "WHERE theme IN ('tokyo-night-day', 'catppuccin-latte')"
    )
    op.execute(
        "UPDATE users SET theme = 'dark' "
        "WHERE theme IN ('tokyo-night', 'tokyo-night-storm', 'catppuccin-frappe', "
        "'catppuccin-macchiato', 'catppuccin-mocha')"
    )
    op.create_check_constraint("ck_users_theme", "users", _OLD_THEMES)
    op.alter_column("users", "theme", type_=sa.String(length=16))

    op.drop_index("ix_albums_verified_at", table_name="albums")
    op.drop_column("albums", "verified_at")

    op.drop_index("ix_review_items_status_kind_created", table_name="review_items")
    op.drop_index("uq_review_items_open_dedupe", table_name="review_items")
    op.drop_table("review_items")
