"""Tests for listen persistence, dedupe merge, attribution and relay outbox (SCR-04)."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import (
    Listen,
    ListenObservation,
    NowPlaying,
    PlexAccount,
    RelayOutbox,
)
from musicbuddy.db.models import User
from musicbuddy.db.music import Link
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.listening.record import (
    ListenInput,
    attribute_account,
    lock_account,
    lock_owner,
    record_listen,
)

BASE_TIME = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def add_user(db: Session, name: str = "Listener") -> User:
    user = User(
        name=name,
        role="member",
        theme="system",
        auth_source="bootstrap",
        username=name.lower(),
    )
    db.add(user)
    db.flush()
    return user


def make_listen(**overrides: Any) -> ListenInput:
    base: dict[str, Any] = {
        "user_id": None,
        "server_account_id": None,
        "source": "plex_webhook",
        "client": "plexamp",
        "listened_at": BASE_TIME,
        "artist_name": "Artist",
        "track_name": "Track",
        "duration_ms": 200_000,
        "played_ms": None,
    }
    base.update(overrides)
    return ListenInput(**base)


def test_record_listen_skips_under_threshold(db: Session) -> None:
    user = add_user(db)
    result = record_listen(
        db,
        make_listen(
            user_id=user.id,
            duration_ms=200_000,
            played_ms=50_000,
        ),
    )
    assert result is None
    assert db.scalar(select(func.count(Listen.id))) == 0


def test_dedupe_merges_webhook_and_listenbrainz_within_window(db: Session) -> None:
    user = add_user(db)
    webhook = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            client="plexamp",
            artist_name="Plex Artist Name",
            track_name="Plex Track Name",
            plex_rating_key="9001",
            isrc="ISRC-1",
            duration_ms=200_000,
        ),
    )
    assert webhook is not None
    db.flush()

    merged = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            listened_at=BASE_TIME + timedelta(seconds=30),
            artist_name="Canonical Artist",
            track_name="Canonical Track",
            release_name="Canonical Release",
            duration_ms=200_000,
            recording_mbid="mbid-1",
            isrc="ISRC-1",
            tidal_id="tidal-1",
            artist_mbids=["artist-mbid-1"],
            plex_rating_key=None,
        ),
    )
    assert merged is not None
    assert merged.id == webhook.id
    assert db.scalar(select(func.count(Listen.id))) == 1

    row = db.get(Listen, merged.id)
    assert row is not None
    assert row.recording_mbid == "mbid-1"
    assert row.isrc == "ISRC-1"
    assert row.tidal_id == "tidal-1"
    assert row.plex_rating_key == "9001"
    assert row.artist_mbids == ["artist-mbid-1"]
    assert row.sources == ["plex_webhook", "listenbrainz"]
    assert row.artist_name == "Canonical Artist"
    assert row.track_name == "Canonical Track"
    assert row.release_name == "Canonical Release"
    assert row.listened_at == BASE_TIME + timedelta(seconds=30)


def test_dedupe_keeps_existing_names_when_new_has_fewer_ids(db: Session) -> None:
    user = add_user(db)
    first = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            artist_name="Canonical Artist",
            track_name="Canonical Track",
            recording_mbid="mbid-1",
            isrc="ISRC-1",
            tidal_id="tidal-1",
        ),
    )
    assert first is not None
    second = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            client="plexamp",
            artist_name="Other Artist",
            track_name="Other Track",
            recording_mbid="mbid-1",
            plex_rating_key="1234",
            listened_at=BASE_TIME + timedelta(seconds=10),
            duration_ms=200_000,
        ),
    )
    assert second is not None
    assert second.id == first.id
    row = db.get(Listen, first.id)
    assert row is not None
    assert row.artist_name == "Canonical Artist"
    assert row.track_name == "Canonical Track"
    assert row.plex_rating_key == "1234"
    assert row.isrc == "ISRC-1"
    assert row.sources == ["listenbrainz", "plex_webhook"]


def test_dedupe_outside_window_creates_two_rows(db: Session) -> None:
    user = add_user(db)
    first = record_listen(
        db,
        make_listen(
            user_id=user.id,
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
        ),
    )
    second = record_listen(
        db,
        make_listen(
            user_id=user.id,
            listened_at=BASE_TIME + timedelta(milliseconds=200_001),
            duration_ms=200_000,
            recording_mbid="mbid-1",
        ),
    )
    assert first is not None
    assert second is not None
    assert second.id != first.id
    assert db.scalar(select(func.count(Listen.id))) == 2

    # Unknown duration uses a point interval; overlap within the skew tolerance merges.
    third = record_listen(
        db,
        make_listen(
            user_id=user.id,
            listened_at=BASE_TIME + timedelta(minutes=20),
            duration_ms=None,
            recording_mbid="mbid-2",
        ),
    )
    fourth = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            listened_at=BASE_TIME + timedelta(minutes=20, seconds=100),
            duration_ms=None,
            recording_mbid="mbid-2",
        ),
    )
    assert third is not None and fourth is not None
    assert fourth.id == third.id


def test_dedupe_never_merges_different_users(db: Session) -> None:
    user_a = add_user(db, "Alice")
    user_b = add_user(db, "Bob")
    first = record_listen(
        db,
        make_listen(user_id=user_a.id, recording_mbid="mbid-1"),
    )
    second = record_listen(
        db,
        make_listen(
            user_id=user_b.id,
            listened_at=BASE_TIME + timedelta(seconds=5),
            recording_mbid="mbid-1",
        ),
    )
    assert first is not None and second is not None
    assert first.id != second.id
    assert db.scalar(select(func.count(Listen.id))) == 2


def test_unattributed_then_attribute_account_backfills(db: Session) -> None:
    user = add_user(db)
    db.add(PlexAccount(server_account_id=7, name="Guest", user_id=None))
    playing = NowPlaying(
        user_id=None,
        server_account_id=7,
        source="plex_webhook",
        player_key="7:player",
        client="plex",
        artist="Artist",
        track="Track",
        state="playing",
    )
    db.add(playing)
    listen = record_listen(
        db,
        make_listen(
            server_account_id=7,
            source="plex_webhook",
            recording_mbid="mbid-1",
        ),
    )
    assert listen is not None
    assert listen.user_id is None
    db.flush()

    updated = attribute_account(db, 7, user.id)
    db.flush()
    assert updated == 2
    account = db.scalar(
        select(PlexAccount).where(PlexAccount.server_account_id == 7)
    )
    assert account is not None
    assert account.user_id == user.id
    stored = db.get(Listen, listen.id)
    assert stored is not None
    assert stored.user_id == user.id
    stored_playing = db.scalar(select(NowPlaying).where(NowPlaying.player_key == "7:player"))
    assert stored_playing is not None
    assert stored_playing.user_id == user.id

    attributed = record_listen(
        db,
        make_listen(
            server_account_id=7,
            listened_at=BASE_TIME + timedelta(minutes=30),
            recording_mbid="mbid-2",
        ),
    )
    assert attributed is not None
    assert attributed.user_id == user.id


def test_relay_outbox_created_only_for_linked_targets(db: Session) -> None:
    user = add_user(db)
    db.add(Link(key=f"relay:listenbrainz:{user.id}", user_id=user.id, secret="tok"))
    db.flush()

    listen = record_listen(db, make_listen(user_id=user.id, recording_mbid="mbid-1"))
    assert listen is not None
    db.flush()
    targets = db.scalars(select(RelayOutbox.target)).all()
    assert targets == ["listenbrainz"]
    row = db.scalar(select(RelayOutbox))
    assert row is not None
    assert row.listen_id == listen.id
    assert row.user_id == user.id
    assert row.state == "pending"
    assert row.attempts == 0

    # A merged listen does not enqueue more relay rows.
    record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            listened_at=BASE_TIME + timedelta(seconds=5),
            recording_mbid="mbid-1",
        ),
    )
    db.flush()
    assert db.scalar(select(func.count(RelayOutbox.id))) == 1


def test_relay_outbox_none_without_links(db: Session) -> None:
    user = add_user(db)
    listen = record_listen(db, make_listen(user_id=user.id, recording_mbid="mbid-1"))
    assert listen is not None
    db.flush()
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0


def test_event_key_idempotency_merges_missing_fields_without_new_relay(
    db: Session,
) -> None:
    user = add_user(db)
    db.add(Link(key=f"relay:listenbrainz:{user.id}", user_id=user.id, secret="tok"))
    db.flush()

    first = record_listen(
        db,
        make_listen(
            user_id=user.id,
            recording_mbid="mbid-1",
            event_key="plex-playback-instance-1",
        ),
    )
    assert first is not None
    db.flush()

    second = record_listen(
        db,
        make_listen(
            user_id=user.id,
            recording_mbid="mbid-1",
            release_name="Filled Release",
            event_key="plex-playback-instance-1",
        ),
    )
    assert second is not None
    assert second.id == first.id
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(ListenObservation.id))) == 1
    assert db.scalar(select(func.count(RelayOutbox.id))) == 1
    row = db.get(Listen, first.id)
    assert row is not None
    assert row.release_name == "Filled Release"


def test_webhook_start_and_history_end_with_clock_offset_merge(db: Session) -> None:
    user = add_user(db)
    webhook = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            client="plexamp",
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="webhook-1",
        ),
    )
    assert webhook is not None
    db.flush()

    viewed_at = BASE_TIME + timedelta(seconds=200 + 90)
    history = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_history",
            client="plex",
            listened_at=viewed_at,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="history-1",
        ),
    )
    assert history is not None
    assert history.id == webhook.id
    assert db.scalar(select(func.count(Listen.id))) == 1
    row = db.get(Listen, webhook.id)
    assert row is not None
    assert row.listened_at == BASE_TIME
    assert row.extra.get("viewed_at") == viewed_at.isoformat()
    observations = db.scalars(select(ListenObservation)).all()
    assert len(observations) == 2
    assert {obs.source for obs in observations} == {"plex_webhook", "plex_history"}


def test_back_to_back_same_source_plays_stay_two_rows(db: Session) -> None:
    user = add_user(db)
    first = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="webhook-1",
        ),
    )
    second = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            listened_at=BASE_TIME + timedelta(seconds=200),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="webhook-2",
        ),
    )
    assert first is not None and second is not None
    assert first.id != second.id
    assert db.scalar(select(func.count(Listen.id))) == 2
    assert db.scalar(select(func.count(ListenObservation.id))) == 2


def test_three_way_merge_webhook_history_and_listenbrainz(db: Session) -> None:
    user = add_user(db)
    webhook = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            client="plexamp",
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="webhook-1",
        ),
    )
    assert webhook is not None
    db.flush()

    history = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_history",
            client="plex",
            listened_at=BASE_TIME + timedelta(seconds=200),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="history-1",
        ),
    )
    assert history is not None
    assert history.id == webhook.id

    lb = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            listened_at=BASE_TIME + timedelta(seconds=30),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="lb-1",
        ),
    )
    assert lb is not None
    assert lb.id == webhook.id
    assert db.scalar(select(func.count(Listen.id))) == 1
    observations = db.scalars(select(ListenObservation)).all()
    assert len(observations) == 3
    assert {obs.source for obs in observations} == {
        "plex_webhook",
        "plex_history",
        "listenbrainz",
    }
    row = db.get(Listen, webhook.id)
    assert row is not None
    assert set(row.sources) == {"plex_webhook", "plex_history", "listenbrainz"}


def test_candidate_query_filters_listened_at_range(db: Session) -> None:
    from sqlalchemy import event

    user = add_user(db)
    far = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            listened_at=BASE_TIME - timedelta(hours=5),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="far-1",
        ),
    )
    assert far is not None
    db.flush()

    statements: list[str] = []
    engine = db.get_bind()
    if hasattr(engine, "sync_engine"):
        engine = engine.sync_engine

    def _capture(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        near = record_listen(
            db,
            make_listen(
                user_id=user.id,
                source="listenbrainz",
                client="music_assistant",
                listened_at=BASE_TIME,
                duration_ms=200_000,
                recording_mbid="mbid-2",
                event_key="near-1",
            ),
        )
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    assert near is not None
    # Far-away candidate is excluded in SQL, and same-source back-to-back rows stay separate.
    assert near.id != far.id
    range_queries = [
        stmt
        for stmt in statements
        if "FROM listens" in stmt
        and "listens.listened_at >=" in stmt
        and "listens.listened_at <=" in stmt
    ]
    assert range_queries


def test_lb_import_first_then_live_webhook_enqueues_relay_once(db: Session) -> None:
    user = add_user(db)
    db.add(Link(key=f"relay:listenbrainz:{user.id}", user_id=user.id, secret="tok"))
    db.flush()

    imported = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="import_listenbrainz",
            client="music_assistant",
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="import-row-1",
        ),
    )
    assert imported is not None
    db.flush()
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0

    live = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            client="plexamp",
            listened_at=BASE_TIME + timedelta(seconds=10),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="webhook-1",
        ),
    )
    assert live is not None
    assert live.id == imported.id
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(ListenObservation.id))) == 2
    assert db.scalar(select(func.count(RelayOutbox.id))) == 1


def test_merge_of_two_live_sources_never_double_enqueues(db: Session) -> None:
    user = add_user(db)
    db.add(Link(key=f"relay:listenbrainz:{user.id}", user_id=user.id, secret="tok"))
    db.add(Link(key=f"relay:lastfm:{user.id}", user_id=user.id, secret="tok"))
    db.flush()

    first = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="webhook-1",
        ),
    )
    assert first is not None
    db.flush()
    assert db.scalar(select(func.count(RelayOutbox.id))) == 2

    merged = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            listened_at=BASE_TIME + timedelta(seconds=20),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="lb-1",
        ),
    )
    assert merged is not None
    assert merged.id == first.id
    assert db.scalar(select(func.count(RelayOutbox.id))) == 2


def test_attribution_merges_into_existing_user_row_and_keeps_relay_rows(
    db: Session,
) -> None:
    user = add_user(db)
    db.add(Link(key=f"relay:listenbrainz:{user.id}", user_id=user.id, secret="tok"))
    db.add(Link(key=f"relay:lastfm:{user.id}", user_id=user.id, secret="tok"))
    db.add(PlexAccount(server_account_id=8, name="Plex User", user_id=None))
    db.flush()

    existing = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="listenbrainz",
            client="music_assistant",
            artist_name="Canonical Artist",
            track_name="Canonical Track",
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="lb-1",
        ),
    )
    assert existing is not None
    db.flush()
    outbox_before = db.scalars(
        select(RelayOutbox).where(RelayOutbox.listen_id == existing.id).order_by(RelayOutbox.id)
    ).all()
    assert [row.target for row in outbox_before] == ["listenbrainz", "lastfm"]
    outbox_ids = [row.id for row in outbox_before]

    unattributed = record_listen(
        db,
        make_listen(
            user_id=None,
            server_account_id=8,
            source="plex_webhook",
            client="plexamp",
            artist_name="Plex Artist Name",
            track_name="Plex Track Name",
            listened_at=BASE_TIME + timedelta(seconds=30),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="webhook-1",
        ),
    )
    assert unattributed is not None
    assert unattributed.user_id is None
    db.flush()
    assert db.scalar(select(func.count(Listen.id))) == 2

    updated = attribute_account(db, 8, user.id)
    assert updated == 1
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(ListenObservation.id))) == 2
    stored = db.get(Listen, existing.id)
    assert stored is not None
    assert stored.user_id == user.id
    assert stored.artist_name == "Canonical Artist"
    assert stored.track_name == "Canonical Track"
    assert set(stored.sources) == {"listenbrainz", "plex_webhook"}
    observations = db.scalars(select(ListenObservation)).all()
    assert {obs.listen_id for obs in observations} == {existing.id}
    outbox_after = db.scalars(
        select(RelayOutbox).where(RelayOutbox.listen_id == existing.id).order_by(RelayOutbox.id)
    ).all()
    assert [row.id for row in outbox_after] == outbox_ids


def test_attribution_updates_now_playing_and_unmap_keeps_past_listens(
    db: Session,
) -> None:
    user_a = add_user(db, "Alice")
    user_b = add_user(db, "Bob")
    account = PlexAccount(server_account_id=9, name="Shared", user_id=None)
    db.add(account)
    db.add_all(
        [
            NowPlaying(
                user_id=None,
                server_account_id=9,
                source="plex_webhook",
                player_key="9:player-a",
                client="plex",
                artist="Artist",
                track="Track",
                state="playing",
            ),
            NowPlaying(
                user_id=user_a.id,
                server_account_id=9,
                source="plex_webhook",
                player_key="9:player-b",
                client="plex",
                artist="Artist",
                track="Track",
                state="playing",
            ),
        ]
    )
    db.flush()
    listen = record_listen(
        db,
        make_listen(
            user_id=None,
            server_account_id=9,
            listened_at=BASE_TIME,
            recording_mbid="mbid-1",
            event_key="webhook-1",
        ),
    )
    assert listen is not None
    db.flush()

    updated = attribute_account(db, 9, user_b.id)
    assert updated == 3
    playing = db.scalars(
        select(NowPlaying).where(NowPlaying.server_account_id == 9).order_by(NowPlaying.id)
    ).all()
    assert {row.user_id for row in playing} == {user_b.id}
    stored = db.get(Listen, listen.id)
    assert stored is not None
    assert stored.user_id == user_b.id

    attributed_again = attribute_account(db, 9, None)
    assert attributed_again == 2
    playing = db.scalars(
        select(NowPlaying).where(NowPlaying.server_account_id == 9).order_by(NowPlaying.id)
    ).all()
    assert {row.user_id for row in playing} == {None}
    stored = db.get(Listen, listen.id)
    assert stored is not None
    assert stored.user_id == user_b.id


def test_attribution_relay_cutoff_is_fourteen_days(db: Session) -> None:
    user = add_user(db)
    db.add(Link(key=f"relay:listenbrainz:{user.id}", user_id=user.id, secret="tok"))
    db.add(PlexAccount(server_account_id=10, name="Plex User", user_id=None))
    db.flush()

    now = utcnow()
    old = record_listen(
        db,
        make_listen(
            user_id=None,
            server_account_id=10,
            source="plex_webhook",
            listened_at=now - timedelta(days=15),
            duration_ms=200_000,
            recording_mbid="mbid-old",
            event_key="old-1",
        ),
    )
    recent = record_listen(
        db,
        make_listen(
            user_id=None,
            server_account_id=10,
            source="plex_webhook",
            listened_at=now - timedelta(days=2),
            duration_ms=200_000,
            recording_mbid="mbid-recent",
            event_key="recent-1",
        ),
    )
    assert old is not None and recent is not None
    db.flush()
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0

    attribute_account(db, 10, user.id)
    db.flush()
    rows = db.scalars(select(RelayOutbox)).all()
    assert len(rows) == 1
    assert rows[0].listen_id == recent.id


def test_long_event_key_is_hashed_and_idempotent(db: Session) -> None:
    user = add_user(db)
    raw_key = "scoped:" + ("x" * 400)
    expected = "h:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    first = record_listen(
        db,
        make_listen(
            user_id=user.id,
            recording_mbid="mbid-1",
            event_key=raw_key,
        ),
    )
    assert first is not None
    db.flush()
    stored = db.scalar(select(ListenObservation))
    assert stored is not None
    assert stored.event_key == expected
    assert len(stored.event_key) <= 200

    second = record_listen(
        db,
        make_listen(
            user_id=user.id,
            recording_mbid="mbid-1",
            event_key=raw_key,
        ),
    )
    assert second is not None
    assert second.id == first.id
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(ListenObservation.id))) == 1


def test_identical_raw_events_from_different_users_with_scoped_keys(
    db: Session,
) -> None:
    user_a = add_user(db, "Alice")
    user_b = add_user(db, "Bob")
    first = record_listen(
        db,
        make_listen(
            user_id=user_a.id,
            listened_at=BASE_TIME,
            recording_mbid="mbid-1",
            event_key=f"plex:{user_a.id}:evt-1",
        ),
    )
    second = record_listen(
        db,
        make_listen(
            user_id=user_b.id,
            listened_at=BASE_TIME,
            recording_mbid="mbid-1",
            event_key=f"plex:{user_b.id}:evt-1",
        ),
    )
    assert first is not None and second is not None
    assert first.id != second.id
    assert db.scalar(select(func.count(Listen.id))) == 2
    keys = set(db.scalars(select(ListenObservation.event_key)).all())
    assert keys == {f"plex:{user_a.id}:evt-1", f"plex:{user_b.id}:evt-1"}


def test_concurrent_event_key_retries_create_one_listen(
    db: Session, database_url: str
) -> None:
    user = add_user(db)
    db.commit()
    user_id = int(user.id)

    barrier = threading.Barrier(2)
    results: list[int | None] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def worker() -> None:
        engine = create_engine_from_url(database_url)
        try:
            factory = make_session_factory(engine)
            with factory() as session:
                barrier.wait()
                row = record_listen(
                    session,
                    make_listen(
                        user_id=user_id,
                        source="listenbrainz",
                        client="music_assistant",
                        listened_at=BASE_TIME,
                        recording_mbid="mbid-1",
                        event_key="concurrent-retry-key",
                    ),
                )
                session.commit()
                with results_lock:
                    results.append(row.id if row is not None else None)
        except BaseException as exc:  # pragma: no cover - assertion reports it
            with results_lock:
                errors.append(exc)
        finally:
            engine.dispose()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert len(results) == 2
    assert len(set(results)) == 1
    db.expire_all()
    assert db.scalar(select(func.count(Listen.id))) == 1
    assert db.scalar(select(func.count(ListenObservation.id))) == 1


def test_record_listen_uses_locked_account_mapping(db: Session) -> None:
    user_a = add_user(db, "Alice")
    user_b = add_user(db, "Bob")
    db.add(PlexAccount(server_account_id=11, name="Mapped", user_id=user_b.id))
    db.commit()

    # A stale caller-supplied user_id is replaced by the locked account row.
    listen = record_listen(
        db,
        make_listen(
            user_id=user_a.id,
            server_account_id=11,
            listened_at=BASE_TIME,
            recording_mbid="mbid-1",
            event_key="mapped-1",
        ),
    )
    assert listen is not None
    assert listen.user_id == user_b.id

    # Public lock helpers are re-entrant within the transaction.
    lock_account(db, 11)
    lock_account(db, 11)
    lock_owner(db, user_b.id, 11)
    lock_owner(db, None, 11)


def test_import_merging_into_existing_live_listen_never_enqueues(db: Session) -> None:
    user = add_user(db)
    live = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="plex_webhook",
            listened_at=BASE_TIME,
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="live-1",
        ),
    )
    assert live is not None
    db.flush()
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0

    # A link appears after the live listen was recorded; the later import merge
    # must not enqueue a relay because the incoming observation is not live.
    db.add(Link(key=f"relay:listenbrainz:{user.id}", user_id=user.id, secret="tok"))
    db.flush()
    merged = record_listen(
        db,
        make_listen(
            user_id=user.id,
            source="import_lastfm",
            client="other",
            listened_at=BASE_TIME + timedelta(seconds=20),
            duration_ms=200_000,
            recording_mbid="mbid-1",
            event_key="import-1",
        ),
    )
    assert merged is not None
    assert merged.id == live.id
    assert db.scalar(select(func.count(ListenObservation.id))) == 2
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0
