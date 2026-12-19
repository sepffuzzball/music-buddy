"""Tests for the Plex webhook playback state machine (INT-06, SCR-03)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.db.listening import (
    Listen,
    NowPlaying,
    PlaybackSession,
    PlexAccount,
    RelayOutbox,
)
from musicbuddy.db.models import User
from musicbuddy.db.music import Link, Notification
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.listening.playback import PlexEvent, handle_plex_event
from musicbuddy.listening.record import attribute_account

T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def make_user(db: Session, account_id: int | None = 5) -> User:
    user = User(
        name="Listener",
        role="member",
        theme="system",
        auth_source="bootstrap",
        username="listener",
    )
    db.add(user)
    db.flush()
    if account_id is not None:
        db.add(
            PlexAccount(
                server_account_id=account_id,
                name="Listener",
                user_id=user.id,
            )
        )
        db.flush()
    return user


def metadata(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "type": "track",
        "ratingKey": "1001",
        "title": "Track",
        "parentTitle": "Album",
        "grandparentTitle": "Artist",
        "duration": 200_000,
        "Guid": [{"id": "mbid://recording-1"}, {"id": "isrc://ISRC-1"}],
    }
    base.update(overrides)
    return base


def event(
    name: str,
    at: datetime,
    *,
    server_account_id: int = 5,
    player_uuid: str = "player-1",
    player_title: str = "Plexamp",
    md: dict[str, Any] | None = None,
) -> PlexEvent:
    return PlexEvent(
        event=name,
        server_account_id=server_account_id,
        account_title="Listener",
        player_uuid=player_uuid,
        player_title=player_title,
        player_local=True,
        metadata=metadata() if md is None else md,
        received_at=at,
    )


def test_play_pause_resume_stop_over_threshold_counts_once(db: Session) -> None:
    user = make_user(db)
    handle_plex_event(db, event("media.play", T0))
    handle_plex_event(db, event("media.pause", T0 + timedelta(seconds=60)))
    handle_plex_event(db, event("media.resume", T0 + timedelta(seconds=70)))
    listen = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=120)))
    assert listen is not None
    assert listen.user_id == user.id
    assert listen.source == "plex_webhook"
    assert listen.client == "plexamp"
    assert listen.played_ms == 110_000
    assert listen.duration_ms == 200_000
    assert listen.recording_mbid == "recording-1"
    assert listen.isrc == "ISRC-1"
    assert listen.plex_rating_key == "1001"
    assert listen.listened_at == T0
    assert listen.sources == ["plex_webhook"]

    session = db.scalar(select(PlaybackSession))
    assert session is not None
    assert session.state == "stopped"
    assert session.scrobbled is False
    assert db.scalar(select(func.count(Listen.id))) == 1


def test_stop_under_threshold_records_nothing(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    listen = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=50)))
    assert listen is None
    assert db.scalar(select(func.count(Listen.id))) == 0
    session = db.scalar(select(PlaybackSession))
    assert session is not None
    assert session.state == "stopped"
    assert session.accumulated_ms == 50_000


def test_scrobble_then_stop_counts_once(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    scrobbled = handle_plex_event(db, event("media.scrobble", T0 + timedelta(seconds=150)))
    assert scrobbled is not None
    assert scrobbled.played_ms is None
    stopped = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=160)))
    assert stopped is None
    assert db.scalar(select(func.count(Listen.id))) == 1

    session = db.scalar(select(PlaybackSession))
    assert session is not None
    assert session.scrobbled is True
    assert session.listen_id == scrobbled.id
    assert session.state == "stopped"

    # A second scrobble in the same open session is ignored as well.
    handle_plex_event(db, event("media.play", T0 + timedelta(minutes=5)))
    handle_plex_event(db, event("media.scrobble", T0 + timedelta(minutes=7)))
    handle_plex_event(db, event("media.scrobble", T0 + timedelta(minutes=7, seconds=1)))
    assert db.scalar(select(func.count(Listen.id))) == 2


def test_seek_forward_via_view_offset_does_not_count(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    listen = handle_plex_event(
        db,
        event("media.stop", T0 + timedelta(seconds=110), md=metadata(viewOffset=190_000)),
    )
    assert listen is not None
    assert listen.played_ms == 110_000


def test_missing_play_stop_only_does_not_count(db: Session) -> None:
    make_user(db)
    result = handle_plex_event(
        db,
        event("media.stop", T0, md=metadata(viewOffset=150_000)),
    )
    assert result is None
    assert db.scalar(select(func.count(Listen.id))) == 0
    session = db.scalar(select(PlaybackSession))
    assert session is not None
    assert session.state == "stopped"
    assert session.accumulated_ms == 0


def test_missing_play_scrobble_only_counts_once(db: Session) -> None:
    make_user(db)
    listen = handle_plex_event(
        db,
        event("media.scrobble", T0, md=metadata(viewOffset=150_000)),
    )
    assert listen is not None
    assert listen.played_ms is None
    assert db.scalar(select(func.count(Listen.id))) == 1

    stopped = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=5)))
    assert stopped is None
    assert db.scalar(select(func.count(Listen.id))) == 1


def test_duplicate_stop_is_ignored(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    first = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=150)))
    assert first is not None
    duplicate = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=155)))
    assert duplicate is None
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(PlaybackSession.id))) == 1


def test_server_restart_stale_session_then_new_play(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    handle_plex_event(db, event("media.pause", T0 + timedelta(seconds=150)))
    later = T0 + timedelta(hours=2)
    other = metadata(ratingKey="1002", title="Other", Guid=[{"id": "mbid://recording-2"}])
    assert handle_plex_event(db, event("media.play", later, md=other)) is None

    sessions = db.scalars(select(PlaybackSession).order_by(PlaybackSession.id)).all()
    assert len(sessions) == 2
    stale, current = sessions
    assert stale.rating_key == "1001"
    assert stale.state == "stopped"
    assert stale.accumulated_ms == 150_000
    assert current.rating_key == "1002"
    assert current.state == "playing"

    listens = db.scalars(select(Listen)).all()
    assert len(listens) == 1
    assert listens[0].plex_rating_key == "1001"
    assert listens[0].played_ms == 150_000

    now_playing = db.scalar(select(NowPlaying))
    assert now_playing is not None
    assert now_playing.rating_key == "1002"


def test_stale_playing_session_does_not_count_elapsed(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    later = T0 + timedelta(hours=2)
    other = metadata(ratingKey="1002", title="Other", Guid=[{"id": "mbid://recording-2"}])
    handle_plex_event(db, event("media.play", later, md=other))

    stale = db.scalar(select(PlaybackSession).where(PlaybackSession.rating_key == "1001"))
    assert stale is not None
    assert stale.state == "stopped"
    assert stale.accumulated_ms == 0
    assert db.scalar(select(func.count(Listen.id))) == 0


def test_immediate_replay_after_stop_counts_twice(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    first = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=150)))
    assert first is not None

    handle_plex_event(db, event("media.play", T0 + timedelta(seconds=155)))
    second = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=310)))
    assert second is not None
    assert second.id != first.id
    assert second.played_ms == 155_000
    assert db.scalar(select(func.count(Listen.id))) == 2
    assert db.scalar(select(func.count(PlaybackSession.id))) == 2


def test_restart_after_track_reaches_end_counts_second_listen(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    handle_plex_event(
        db,
        event(
            "media.pause",
            T0 + timedelta(seconds=190),
            md=metadata(viewOffset=190_000),
        ),
    )
    handle_plex_event(
        db,
        event(
            "media.play",
            T0 + timedelta(seconds=200),
            md=metadata(viewOffset=3_000),
        ),
    )
    listen = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=310)))
    assert listen is not None
    assert listen.played_ms == 110_000
    assert db.scalar(select(func.count(Listen.id))) == 2
    assert db.scalar(select(func.count(PlaybackSession.id))) == 2


def test_short_track_scrobbled_then_resume_low_offset_keeps_instance(
    db: Session,
) -> None:
    make_user(db)
    short = metadata(duration=10_000)
    handle_plex_event(db, event("media.play", T0, md=short))
    listen = handle_plex_event(
        db,
        event(
            "media.scrobble",
            T0 + timedelta(seconds=5),
            md=metadata(duration=10_000, viewOffset=9_000),
        ),
    )
    assert listen is not None
    handle_plex_event(
        db,
        event(
            "media.pause",
            T0 + timedelta(seconds=6),
            md=metadata(duration=10_000, viewOffset=9_000),
        ),
    )
    handle_plex_event(
        db,
        event(
            "media.resume",
            T0 + timedelta(seconds=7),
            md=metadata(duration=10_000, viewOffset=3_000),
        ),
    )
    stopped = handle_plex_event(
        db,
        event("media.stop", T0 + timedelta(seconds=8), md=short),
    )
    assert stopped is None
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(PlaybackSession.id))) == 1
    session = db.scalar(select(PlaybackSession))
    assert session is not None
    assert session.state == "stopped"
    assert session.scrobbled is True


def test_seek_to_zero_then_pause_resume_keeps_instance(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    handle_plex_event(
        db,
        event(
            "media.pause",
            T0 + timedelta(seconds=60),
            md=metadata(viewOffset=60_000),
        ),
    )
    handle_plex_event(
        db,
        event(
            "media.play",
            T0 + timedelta(seconds=70),
            md=metadata(viewOffset=0),
        ),
    )
    handle_plex_event(
        db,
        event(
            "media.pause",
            T0 + timedelta(seconds=80),
            md=metadata(viewOffset=0),
        ),
    )
    handle_plex_event(
        db,
        event(
            "media.resume",
            T0 + timedelta(seconds=90),
            md=metadata(viewOffset=0),
        ),
    )
    listen = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=120)))
    assert listen is not None
    assert listen.played_ms == 100_000
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(PlaybackSession.id))) == 1


def test_two_players_same_account_are_independent(db: Session) -> None:
    make_user(db)
    other = metadata(
        ratingKey="1002",
        title="Other",
        grandparentTitle="Other Artist",
        Guid=[{"id": "mbid://recording-2"}],
    )
    handle_plex_event(db, event("media.play", T0, player_uuid="player-1"))
    handle_plex_event(
        db,
        event("media.play", T0 + timedelta(seconds=10), player_uuid="player-2", md=other),
    )
    assert db.scalar(select(func.count(NowPlaying.id))) == 2

    first = handle_plex_event(
        db, event("media.stop", T0 + timedelta(seconds=150), player_uuid="player-1")
    )
    assert first is not None
    remaining = db.scalar(select(NowPlaying))
    assert remaining is not None
    assert remaining.player_key == "5:player-2"

    second = handle_plex_event(
        db,
        event(
            "media.stop",
            T0 + timedelta(seconds=160),
            player_uuid="player-2",
            md=other,
        ),
    )
    assert second is not None
    assert second.id != first.id
    assert db.scalar(select(func.count(Listen.id))) == 2
    assert db.scalar(select(func.count(NowPlaying.id))) == 0


def test_late_stop_for_previous_track_keeps_now_playing(db: Session) -> None:
    make_user(db)
    other = metadata(ratingKey="1002", title="Other", Guid=[{"id": "mbid://recording-2"}])
    handle_plex_event(db, event("media.play", T0))
    handle_plex_event(db, event("media.play", T0 + timedelta(seconds=150), md=other))

    late = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=160)))
    assert late is None
    assert db.scalar(select(func.count(Listen.id))) == 1

    now_playing = db.scalar(select(NowPlaying))
    assert now_playing is not None
    assert now_playing.rating_key == "1002"


def test_account_zero_is_ignored_and_notifies_once(db: Session) -> None:
    first = event(
        "media.play",
        T0,
        server_account_id=0,
        md=metadata(),
    )
    second = event(
        "media.play",
        T0 + timedelta(seconds=5),
        server_account_id=0,
        md=metadata(),
    )
    assert handle_plex_event(db, first) is None
    assert handle_plex_event(db, second) is None

    assert db.scalar(select(func.count(PlexAccount.id))) == 0
    assert db.scalar(select(func.count(PlaybackSession.id))) == 0
    assert db.scalar(select(func.count(NowPlaying.id))) == 0
    notifications = db.scalars(select(Notification)).all()
    assert len(notifications) == 1
    assert notifications[0].kind == "plex_account_zero"
    assert notifications[0].dedupe_key == "plex_account_zero"


def test_now_playing_created_updated_and_removed(db: Session) -> None:
    user = make_user(db)
    handle_plex_event(db, event("media.play", T0))
    row = db.scalar(select(NowPlaying))
    assert row is not None
    assert row.user_id == user.id
    assert row.state == "playing"
    assert row.artist == "Artist"
    assert row.track == "Track"
    assert row.release == "Album"
    assert row.client == "plexamp"
    assert row.position_ms == 0

    handle_plex_event(db, event("media.pause", T0 + timedelta(seconds=30)))
    paused = db.scalar(select(NowPlaying))
    assert paused is not None
    assert paused.id == row.id
    assert paused.state == "paused"
    assert paused.position_ms == 30_000

    handle_plex_event(db, event("media.resume", T0 + timedelta(seconds=40)))
    resumed = db.scalar(select(NowPlaying))
    assert resumed is not None
    assert resumed.state == "playing"
    assert resumed.position_ms == 30_000

    handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=120)))
    assert db.scalar(select(func.count(NowPlaying.id))) == 0


def test_client_is_plex_when_not_plexamp(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0, player_title="Plex Web"))
    row = db.scalar(select(NowPlaying))
    assert row is not None
    assert row.client == "plex"


def test_non_track_events_ignored(db: Session) -> None:
    make_user(db)
    result = handle_plex_event(
        db,
        event("media.play", T0, server_account_id=0, md=metadata(type="album")),
    )
    assert result is None
    assert db.scalar(select(func.count(PlaybackSession.id))) == 0
    assert db.scalar(select(func.count(Notification.id))) == 0


def test_playback_creates_relay_outbox_only_for_linked_targets(db: Session) -> None:
    user = make_user(db)
    db.add(Link(key=f"relay:lastfm:{user.id}", user_id=user.id, secret="tok"))
    db.flush()
    handle_plex_event(db, event("media.play", T0))
    listen = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=150)))
    assert listen is not None
    db.flush()
    targets = db.scalars(select(RelayOutbox.target)).all()
    assert targets == ["lastfm"]


def test_resume_after_scrobble_keeps_single_listen(db: Session) -> None:
    make_user(db)
    handle_plex_event(db, event("media.play", T0))
    listen = handle_plex_event(db, event("media.scrobble", T0 + timedelta(seconds=150)))
    assert listen is not None

    handle_plex_event(db, event("media.pause", T0 + timedelta(seconds=155)))
    handle_plex_event(
        db,
        event(
            "media.resume",
            T0 + timedelta(seconds=160),
            md=metadata(viewOffset=160_000),
        ),
    )
    handle_plex_event(
        db,
        event(
            "media.play",
            T0 + timedelta(seconds=180),
            md=metadata(viewOffset=180_000),
        ),
    )
    stopped = handle_plex_event(db, event("media.stop", T0 + timedelta(seconds=200)))
    assert stopped is None

    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(PlaybackSession.id))) == 1
    session = db.scalar(select(PlaybackSession))
    assert session is not None
    assert session.state == "stopped"
    assert session.scrobbled is True
    assert session.listen_id == listen.id


def test_concurrent_remap_applies_to_listen_and_now_playing(
    db: Session,
    database_url: str,
) -> None:
    make_user(db)
    new_user = User(
        name="New Listener",
        role="member",
        theme="system",
        auth_source="bootstrap",
        username="new-listener",
    )
    db.add(new_user)
    db.flush()
    new_user_id = int(new_user.id)
    db.commit()

    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    thread: threading.Thread | None = None

    def run_handler() -> None:
        with factory() as handler_db:
            handle_plex_event(handler_db, event("media.scrobble", T0))
            handle_plex_event(
                handler_db,
                event("media.play", T0 + timedelta(seconds=1)),
            )
            handler_db.commit()

    try:
        with factory() as remap_db:
            attribute_account(remap_db, 5, new_user_id)
            thread = threading.Thread(target=run_handler)
            thread.start()
            time.sleep(0.3)
            assert thread.is_alive()
            remap_db.commit()
        thread.join(timeout=10)
        assert not thread.is_alive()

        with factory() as check_db:
            listen = check_db.scalar(select(Listen))
            assert listen is not None
            assert listen.user_id == new_user_id
            playing = check_db.scalar(select(NowPlaying))
            assert playing is not None
            assert playing.user_id == new_user_id
    finally:
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)
        engine.dispose()
