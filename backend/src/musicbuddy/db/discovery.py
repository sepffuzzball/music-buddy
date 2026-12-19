"""Discovery feed, feedback, preferences, auto-adds and similar cache models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from musicbuddy.core.security import utcnow
from musicbuddy.db.models import Base
from musicbuddy.db.music import UTCDateTime


class Recommendation(Base):
    __tablename__ = "recommendations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    artist_key: Mapped[str] = mapped_column(String(300), nullable=False)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    artist_mbid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tidal_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    aliases: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    image: Mapped[str | None] = mapped_column(Text, nullable=True)
    genres: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    top_tracks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    tidal_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_score: Mapped[float] = mapped_column(Float, nullable=False)
    sources: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    reasons: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    explanation: Mapped[str] = mapped_column(
        String(500), nullable=False, default="", server_default=text("''")
    )
    computed_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index(
            "uq_recommendations_user_artist",
            "user_id",
            "artist_key",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
        Index(
            "uq_recommendations_household_artist",
            "artist_key",
            unique=True,
            postgresql_where=text("user_id IS NULL"),
        ),
        Index("ix_recommendations_user_score", "user_id", text("score DESC")),
        CheckConstraint("score BETWEEN 0 AND 100", name="ck_recommendations_score"),
    )


class DiscoveryFeedback(Base):
    __tablename__ = "discovery_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    artist_key: Mapped[str] = mapped_column(String(300), nullable=False)
    artist_mbid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id", "artist_key", name="uq_discovery_feedback_user_artist"
        ),
        Index("ix_discovery_feedback_user_id", "user_id"),
        CheckConstraint(
            "kind IN ('dismissed', 'snoozed')", name="ck_discovery_feedback_kind"
        ),
    )


class DiscoveryPrefs(Base):
    __tablename__ = "discovery_prefs"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    auto_add: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    min_score: Mapped[int] = mapped_column(
        Integer, nullable=False, default=70, server_default=text("70")
    )
    weekly_cap: Mapped[int] = mapped_column(
        Integer, nullable=False, default=2, server_default=text("2")
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=utcnow,
        server_default=func.now(),
        onupdate=utcnow,
    )

    __table_args__ = (
        CheckConstraint(
            "min_score BETWEEN 0 AND 100", name="ck_discovery_prefs_min_score"
        ),
        CheckConstraint(
            "weekly_cap BETWEEN 0 AND 20", name="ck_discovery_prefs_weekly_cap"
        ),
    )


class DiscoveryAutoAdd(Base):
    __tablename__ = "discovery_auto_adds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    artist_id: Mapped[int | None] = mapped_column(
        ForeignKey("artists.id", ondelete="SET NULL"), nullable=True
    )
    artist_key: Mapped[str] = mapped_column(String(300), nullable=False)
    album_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True
    )
    promoted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_discovery_auto_adds_user_created", "user_id", "created_at"),
    )


class SimilarCache(Base):
    __tablename__ = "similar_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    seed_key: Mapped[str] = mapped_column(String(300), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    fetched_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("source", "seed_key", name="uq_similar_cache_source_seed"),
        CheckConstraint(
            "source IN ('listenbrainz', 'lastfm', 'tidal')",
            name="ck_similar_cache_source",
        ),
    )


__all__ = [
    "DiscoveryAutoAdd",
    "DiscoveryFeedback",
    "DiscoveryPrefs",
    "Recommendation",
    "SimilarCache",
]
