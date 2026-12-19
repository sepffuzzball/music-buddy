"""Listening history, Plex playback state, now-playing and relay outbox ORM models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from musicbuddy.core.security import utcnow
from musicbuddy.db.models import Base
from musicbuddy.db.music import UTCDateTime


class PlexAccount(Base):
    __tablename__ = "plex_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    server_account_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    plex_account_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    mapping: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="auto",
        server_default=text("'auto'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now(), onupdate=utcnow
    )

    __table_args__ = (
        CheckConstraint("mapping IN ('auto', 'manual')", name="ck_plex_accounts_mapping"),
    )


class Listen(Base):
    __tablename__ = "listens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    server_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    listened_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    played_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    client: Mapped[str] = mapped_column(String(16), nullable=False)
    artist_name: Mapped[str] = mapped_column(String(512), nullable=False)
    track_name: Mapped[str] = mapped_column(String(512), nullable=False)
    release_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    recording_mbid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artist_mbids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    release_mbid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    isrc: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tidal_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plex_rating_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    track_id: Mapped[int | None] = mapped_column(
        ForeignKey("tracks.id", ondelete="SET NULL"), nullable=True
    )
    artist_id: Mapped[int | None] = mapped_column(
        ForeignKey("artists.id", ondelete="SET NULL"), nullable=True
    )
    match_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    sources: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    extra: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_listens_user_id_listened_at", "user_id", "listened_at"),
        Index("ix_listens_listened_at_id", "listened_at", "id"),
        Index("ix_listens_match_status", "match_status"),
        Index("ix_listens_plex_rating_key", "plex_rating_key"),
        Index("ix_listens_recording_mbid", "recording_mbid"),
        Index(
            "ix_listens_unattributed_server_account_listened_at",
            "server_account_id",
            "listened_at",
            postgresql_where=text("user_id IS NULL"),
        ),
        CheckConstraint(
            "source IN ('plex_webhook', 'plex_history', 'listenbrainz', "
            "'import_listenbrainz', 'import_lastfm')",
            name="ck_listens_source",
        ),
        CheckConstraint(
            "client IN ('plexamp', 'plex', 'music_assistant', 'other')",
            name="ck_listens_client",
        ),
        CheckConstraint(
            "match_status IN ('pending', 'matched', 'unmatched')",
            name="ck_listens_match_status",
        ),
    )


class ListenObservation(Base):
    __tablename__ = "listen_observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    listen_id: Mapped[int] = mapped_column(
        ForeignKey("listens.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    event_key: Mapped[str] = mapped_column(String(300), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "source", "event_key", name="uq_listen_observations_source_event_key"
        ),
        Index("ix_listen_observations_listen_id", "listen_id"),
        CheckConstraint(
            "source IN ('plex_webhook', 'plex_history', 'listenbrainz', "
            "'import_listenbrainz', 'import_lastfm')",
            name="ck_listen_observations_source",
        ),
    )


class PlaybackSession(Base):
    __tablename__ = "playback_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    server_account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    player_uuid: Mapped[str] = mapped_column(String(255), nullable=False)
    rating_key: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="playing", server_default=text("'playing'")
    )
    accumulated_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_event_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_offset_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scrobbled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    listen_id: Mapped[int | None] = mapped_column(
        ForeignKey("listens.id", ondelete="SET NULL"), nullable=True
    )
    session_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now(), onupdate=utcnow
    )

    __table_args__ = (
        Index(
            "uq_playback_sessions_open",
            "server_account_id",
            "player_uuid",
            "rating_key",
            unique=True,
            postgresql_where=text("state != 'stopped'"),
        ),
        CheckConstraint(
            "state IN ('playing', 'paused', 'stopped')",
            name="ck_playback_sessions_state",
        ),
    )


class NowPlaying(Base):
    __tablename__ = "now_playing"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    server_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    player_key: Mapped[str] = mapped_column(String(255), nullable=False)
    client: Mapped[str] = mapped_column(String(32), nullable=False)
    artist: Mapped[str] = mapped_column(String(512), nullable=False)
    track: Mapped[str] = mapped_column(String(512), nullable=False)
    release: Mapped[str | None] = mapped_column(String(512), nullable=True)
    rating_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cover: Mapped[str | None] = mapped_column(String(512), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    position_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now(), onupdate=utcnow
    )

    __table_args__ = (
        UniqueConstraint("source", "player_key", name="uq_now_playing_source_player_key"),
        CheckConstraint("state IN ('playing', 'paused')", name="ck_now_playing_state"),
    )


class RelayOutbox(Base):
    __tablename__ = "relay_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    listen_id: Mapped[int] = mapped_column(
        ForeignKey("listens.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("listen_id", "target", name="uq_relay_outbox_listen_target"),
        CheckConstraint(
            "target IN ('listenbrainz', 'lastfm')",
            name="ck_relay_outbox_target",
        ),
        CheckConstraint(
            "state IN ('pending', 'sent', 'failed')",
            name="ck_relay_outbox_state",
        ),
    )


__all__ = [
    "Listen",
    "ListenObservation",
    "NowPlaying",
    "PlaybackSession",
    "PlexAccount",
    "RelayOutbox",
]
