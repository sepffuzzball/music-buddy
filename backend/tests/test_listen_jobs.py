"""Tests for Plex history, account sync, library mapping and listen matching jobs."""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen, ListenObservation, PlexAccount
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist, Job, SchedulerRun, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import listening, registry
from musicbuddy.listening import record
from musicbuddy.listening.record import ListenInput, record_listen
from musicbuddy.providers.plex.fake_history import FakePlexHistoryProvider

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


def listening_settings(settings_factory: Any, **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "plex_url": "http://plex.test:32400",
        "plex_token": "secret-token",
        "plex_section": "1",
        "library_path": "/library",
        "plex_library_path": "/data/media",
    }
    values.update(overrides)
    return settings_factory(**values)


def make_job(db: Session, kind: str, payload: dict[str, Any] | None = None) -> Job:
    job = Job(
        kind=kind,
        user_id=None,
        status="running",
        priority=0,
        payload=dict(payload or {}),
        extra={},
        progress=0,
        attempts=1,
        claim_token="test-token",
    )
    db.add(job)
    db.commit()
    return job


def add_user(
    db: Session,
    name: str,
    *,
    username: str | None = None,
    plex_account_id: int | None = None,
    role: str = "member",
) -> User:
    user = User(
        name=name,
        role=role,
        theme="system",
        auth_source="plex" if plex_account_id is not None else "bootstrap",
        username=username or name.lower(),
        plex_account_id=plex_account_id,
    )
    db.add(user)
    db.flush()
    return user


def add_listen(db: Session, **overrides: Any) -> Listen:
    fields: dict[str, Any] = {
        "user_id": None,
        "server_account_id": 1,
        "listened_at": BASE_TIME,
        "source": "plex_history",
        "client": "plex",
        "artist_name": "Artist",
        "track_name": "Track",
        "release_name": None,
        "recording_mbid": None,
        "artist_mbids": [],
        "release_mbid": None,
        "isrc": None,
        "tidal_id": None,
        "plex_rating_key": None,
        "track_id": None,
        "artist_id": None,
        "match_status": "pending",
        "sources": ["plex_history"],
        "extra": {},
    }
    fields.update(overrides)
    row = Listen(**fields)
    db.add(row)
    db.flush()
    return row


def add_track(
    db: Session,
    path: str,
    *,
    title: str = "Track",
    album: Album | None = None,
    artist: Artist | None = None,
    mbid: str | None = None,
    isrc: str | None = None,
    extra: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> Track:
    if artist is None:
        artist = Artist(name="Library Artist", extra={})
        db.add(artist)
        db.flush()
    if album is None:
        album = Album(artist_id=artist.id, title="Library Album", extra={})
        db.add(album)
        db.flush()
    fields: dict[str, Any] = {
        "album_id": album.id,
        "title": title,
        "path": path,
        "mbid": mbid,
        "isrc": isrc,
        "confidence": 1.0,
        "extra": dict(extra or {}),
    }
    if created_at is not None:
        fields["created_at"] = created_at
    track = Track(**fields)
    db.add(track)
    db.flush()
    return track


def test_plex_poll_records_history_listens_and_advances_cursor(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_history(
        account_id=1,
        viewed_at=BASE_TIME,
        rating_key="9001",
        title="Song One",
        album="Album One",
        artist="Artist One",
        duration_ms=200_000,
        guids=["mbid://rec-1", "isrc://USAAA2600001"],
        library_section_id=1,
    )
    fake.add_history(
        account_id=2,
        viewed_at=BASE_TIME + timedelta(minutes=5),
        rating_key="9002",
        title="Song Two",
        album="Album Two",
        artist="Artist Two",
        duration_ms=210_000,
        guids=[],
        library_section_id=1,
    )
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_poll")

    listening.handle(db, job, settings)

    rows = db.scalars(select(Listen).order_by(Listen.id)).all()
    assert len(rows) == 2
    first, second = rows
    assert first.source == "plex_history"
    assert first.client == "plex"
    assert first.server_account_id == 1
    assert first.user_id is None
    assert first.listened_at == BASE_TIME - timedelta(milliseconds=200_000)
    assert first.artist_name == "Artist One"
    assert first.track_name == "Song One"
    assert first.release_name == "Album One"
    assert first.duration_ms == 200_000
    assert first.played_ms is None
    assert first.recording_mbid == "rec-1"
    assert first.isrc == "USAAA2600001"
    assert first.plex_rating_key == "9001"
    assert second.server_account_id == 2
    assert second.plex_rating_key == "9002"
    assert fake.history_calls == [None]

    cursor = db.get(SchedulerRun, "plex_history_cursor")
    assert cursor is not None
    assert cursor.last_run == BASE_TIME + timedelta(minutes=5)
    match_jobs = db.scalars(select(Job).where(Job.kind == "listen_match")).all()
    assert len(match_jobs) == 1
    assert match_jobs[0].payload == {}
    assert match_jobs[0].status == "queued"


def test_plex_poll_overlap_dedupes_and_cursor_never_moves_back(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_history(
        viewed_at=BASE_TIME,
        rating_key="9001",
        title="Song One",
        artist="Artist One",
        history_key="hist-9001",
    )
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_poll")

    listening.handle(db, job, settings)
    assert db.scalar(select(Listen.id).limit(1)) is not None
    observations = db.scalars(select(ListenObservation)).all()
    assert [item.event_key for item in observations] == ["plexhist:hist-9001"]
    first_cursor = db.get(SchedulerRun, "plex_history_cursor")
    assert first_cursor is not None
    assert first_cursor.last_run == BASE_TIME

    second_time = BASE_TIME + timedelta(minutes=5)
    fake.add_history(
        viewed_at=second_time,
        rating_key="9002",
        title="Song Two",
        artist="Artist Two",
        history_key="hist-9002",
    )
    listening.handle(db, job, settings)
    assert fake.history_calls[-1] == BASE_TIME - timedelta(hours=1)
    rows = db.scalars(select(Listen).order_by(Listen.id)).all()
    assert [row.plex_rating_key for row in rows] == ["9001", "9002"]
    cursor = db.get(SchedulerRun, "plex_history_cursor")
    assert cursor is not None
    assert cursor.last_run == second_time

    listening.handle(db, job, settings)
    assert fake.history_calls[-1] == second_time - timedelta(hours=1)
    rows = db.scalars(select(Listen).order_by(Listen.id)).all()
    assert [row.plex_rating_key for row in rows] == ["9001", "9002"]
    cursor = db.get(SchedulerRun, "plex_history_cursor")
    assert cursor is not None
    assert cursor.last_run == second_time
    observations = db.scalars(
        select(ListenObservation).order_by(ListenObservation.id)
    ).all()
    assert [item.event_key for item in observations] == [
        "plexhist:hist-9001",
        "plexhist:hist-9002",
    ]


def test_plex_poll_falls_back_to_rating_key_event_key(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_history(
        viewed_at=BASE_TIME,
        rating_key="9001",
        title="Song One",
        artist="Artist One",
        history_key="",
    )
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_poll")

    listening.handle(db, job, settings)

    observations = db.scalars(select(ListenObservation)).all()
    assert [item.event_key for item in observations] == [
        f"plexhist:1:9001:{int(BASE_TIME.timestamp())}"
    ]


def test_plex_poll_prefixes_primary_history_key_with_machine_identifier(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_history(
        viewed_at=BASE_TIME,
        rating_key="9001",
        title="Song One",
        artist="Artist One",
        history_key="/status/sessions/history/123",
        machine_identifier="server-abc",
    )
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_poll")

    listening.handle(db, job, settings)

    observations = db.scalars(select(ListenObservation)).all()
    assert [item.event_key for item in observations] == [
        "plexhist:server-abc:/status/sessions/history/123"
    ]


def test_webhook_and_history_same_play_merge(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    webhook = record_listen(
        db,
        ListenInput(
            user_id=None,
            server_account_id=1,
            source="plex_webhook",
            client="plexamp",
            listened_at=BASE_TIME,
            played_ms=None,
            artist_name="Artist One",
            track_name="Song One",
            release_name="Album One",
            duration_ms=200_000,
            plex_rating_key="9001",
        ),
    )
    assert webhook is not None
    db.flush()

    fake = FakePlexHistoryProvider()
    fake.add_history(
        account_id=1,
        viewed_at=BASE_TIME + timedelta(seconds=10),
        rating_key="9001",
        title="Song One",
        artist="Artist One",
        album="Album One",
        duration_ms=200_000,
    )
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_poll")

    listening.handle(db, job, settings)

    rows = db.scalars(select(Listen)).all()
    assert len(rows) == 1
    assert set(rows[0].sources) == {"plex_webhook", "plex_history"}
    assert rows[0].plex_rating_key == "9001"


def test_plex_jobs_noop_with_warning_when_unconfigured_or_blocked(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    unconfigured = settings_factory()
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: None)
    job = make_job(db, "plex_poll")
    listening.handle(db, job, unconfigured)
    assert db.scalars(select(Listen)).all() == []
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert any("not configured" in text for text in warnings)

    class BlockedProvider:
        def history(self, since: datetime | None) -> list[dict[str, Any]]:
            del since
            raise ProviderBlocked("plex", datetime(2026, 12, 19, tzinfo=UTC))

        def system_accounts(self) -> list[dict[str, Any]]:
            return []

        def home_users(self) -> list[dict[str, Any]]:
            return []

        def owner(self) -> dict[str, Any] | None:
            return None

    monkeypatch.setattr(
        listening,
        "history_provider_for",
        lambda settings_arg: BlockedProvider(),
    )
    blocked_job = make_job(db, "plex_poll")
    listening.handle(
        db, blocked_job, listening_settings(settings_factory)
    )
    assert db.scalars(select(Listen)).all() == []
    blocked_warnings = blocked_job.extra.get("warnings")
    assert isinstance(blocked_warnings, list)
    assert any("blocked" in text for text in blocked_warnings)

    unconfigured_map = make_job(db, "plex_library_map")
    monkeypatch.setattr(listening, "library_provider_for", lambda settings_arg: None)
    listening.handle(db, unconfigured_map, unconfigured)
    map_warnings = unconfigured_map.extra.get("warnings")
    assert isinstance(map_warnings, list)
    assert any("not configured" in text for text in map_warnings)


def test_plex_accounts_sync_maps_owner_home_users_and_respects_manual_mapping(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    owner_user = add_user(db, "Owner", plex_account_id=10)
    alice_user = add_user(db, "Alice", plex_account_id=20)
    bob_user = add_user(db, "Bob", plex_account_id=30)
    manual_user = add_user(db, "Manual", username="manual")
    manual_account = PlexAccount(
        server_account_id=3,
        name="Bob",
        plex_account_id=999,
        user_id=manual_user.id,
        mapping="manual",
    )
    manual_unmapped = PlexAccount(
        server_account_id=5,
        name="Alice",
        plex_account_id=None,
        user_id=None,
        mapping="manual",
    )
    db.add_all([manual_account, manual_unmapped])
    owner_listen = add_listen(db, server_account_id=1, listened_at=BASE_TIME)
    alice_listen = add_listen(
        db, server_account_id=2, listened_at=BASE_TIME + timedelta(minutes=1)
    )
    manual_listen = add_listen(
        db, server_account_id=5, listened_at=BASE_TIME + timedelta(minutes=2)
    )
    db.commit()

    fake = FakePlexHistoryProvider()
    for account_id, name in (
        (1, "Server Owner"),
        (2, "alice"),
        (3, "Bob"),
        (4, "Extra"),
        (5, "Alice"),
    ):
        fake.add_account(account_id, name)
    for plex_id, name, username in (
        (10, "Owner", "owner"),
        (20, "Alice", "alice"),
        (30, "Bob", "bob"),
    ):
        fake.add_home_user(plex_id, name, username=username)
    fake.set_owner(10, "Owner")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_accounts_sync")

    listening.handle(db, job, settings)

    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert set(accounts) == {1, 2, 3, 4, 5}
    assert accounts[1].plex_account_id == 10
    assert accounts[1].name == "Server Owner"
    assert accounts[1].user_id == owner_user.id
    assert accounts[1].mapping == "auto"
    assert accounts[2].plex_account_id == 20
    assert accounts[2].user_id == alice_user.id
    assert accounts[3].plex_account_id == 999
    assert accounts[3].user_id == manual_user.id
    assert accounts[3].user_id != bob_user.id
    assert accounts[3].mapping == "manual"
    assert accounts[4].plex_account_id is None
    assert accounts[4].user_id is None
    assert accounts[5].mapping == "manual"
    assert accounts[5].plex_account_id is None
    assert accounts[5].user_id is None

    db.refresh(owner_listen)
    db.refresh(alice_listen)
    db.refresh(manual_listen)
    assert owner_listen.user_id == owner_user.id
    assert alice_listen.user_id == alice_user.id
    assert manual_listen.user_id is None


def test_plex_accounts_sync_leaves_ambiguous_names_unmapped(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    first_dup = add_user(db, "Duplicate One", username="dup", plex_account_id=21)
    second_dup = add_user(db, "DUP", username="dup-two", plex_account_id=22)
    ambiguous_user = add_user(db, "Other", username="dup-b", plex_account_id=99)
    assert first_dup.id != second_dup.id
    ambiguous_listen = add_listen(db, server_account_id=2, listened_at=BASE_TIME)
    db.commit()

    fake = FakePlexHistoryProvider()
    fake.add_account(1, "Owner")
    fake.add_account(2, "Dup")
    fake.add_account(3, "dup-b")
    fake.add_home_user(21, "Alice", username="dup")
    fake.add_home_user(22, "Bob", username="DUP")
    fake.add_home_user(99, "Other", username="dup-b")
    fake.set_owner(None)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_accounts_sync")

    listening.handle(db, job, settings)

    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert accounts[1].plex_account_id is None
    assert accounts[1].user_id is None
    assert accounts[2].plex_account_id is None
    assert accounts[2].user_id is None
    assert accounts[3].plex_account_id == 99
    assert accounts[3].user_id == ambiguous_user.id
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert any("Ambiguous" in text for text in warnings)
    db.refresh(ambiguous_listen)
    assert ambiguous_listen.user_id is None


def test_plex_accounts_sync_preserves_manual_unmap_committed_during_provider_fetch(
    db: Session,
    database_url: str,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = listening_settings(settings_factory)
    alice_user = add_user(db, "Alice", plex_account_id=20)
    db.add(
        PlexAccount(
            server_account_id=2,
            name="Old Alice",
            plex_account_id=20,
            user_id=alice_user.id,
            mapping="auto",
        )
    )
    listen = add_listen(
        db, server_account_id=2, listened_at=BASE_TIME + timedelta(minutes=1)
    )
    db.commit()
    cached_account = db.scalar(
        select(PlexAccount).where(PlexAccount.server_account_id == 2)
    )
    assert cached_account is not None
    assert cached_account.mapping == "auto"

    fake = FakePlexHistoryProvider()
    fake.add_account(1, "Owner")
    fake.add_account(2, "Alice")
    fake.add_home_user(20, "Alice", username="alice")
    fake.set_owner(10, "Owner")
    original_system_accounts = fake.system_accounts

    def system_accounts_with_concurrent_unmap() -> list[dict[str, Any]]:
        engine = create_engine_from_url(database_url)
        try:
            with make_session_factory(engine)() as other:
                other_account = other.scalar(
                    select(PlexAccount).where(PlexAccount.server_account_id == 2)
                )
                assert other_account is not None
                record.lock_account(other, 2)
                other_account.mapping = "manual"
                other_account.user_id = None
                other.commit()
        finally:
            engine.dispose()
        return original_system_accounts()

    monkeypatch.setattr(fake, "system_accounts", system_accounts_with_concurrent_unmap)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db, "plex_accounts_sync")

    listening.handle(db, job, settings)

    db.refresh(cached_account)
    assert cached_account.mapping == "manual"
    assert cached_account.user_id is None
    assert cached_account.name == "Old Alice"
    db.refresh(listen)
    assert listen.user_id is None


def test_plex_accounts_sync_commits_and_releases_lock_between_accounts(
    db: Session,
    database_url: str,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = listening_settings(settings_factory)
    alice_user = add_user(db, "Alice", plex_account_id=20)
    bob_user = add_user(db, "Bob", plex_account_id=30)
    db.commit()

    fake = FakePlexHistoryProvider()
    fake.add_account(2, "Alice")
    fake.add_account(3, "Bob")
    fake.add_home_user(20, "Alice", username="alice")
    fake.add_home_user(30, "Bob", username="bob")
    fake.set_owner(None)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)

    order: list[int] = []
    original_attribute = listening.attribute_account

    def checking_attribute(
        db_arg: Session, server_account_id: int, user_id: int
    ) -> int:
        if order:
            first_id = order[0]
            engine = create_engine_from_url(database_url)
            try:
                with make_session_factory(engine)() as other:
                    first = other.scalar(
                        select(PlexAccount).where(
                            PlexAccount.server_account_id == first_id
                        )
                    )
                    assert first is not None
                    assert first.user_id is not None
                    lock_free = other.execute(
                        text(
                            "SELECT pg_try_advisory_xact_lock("
                            "hashtext('listens'), :owner)"
                        ),
                        {"owner": -first_id},
                    ).scalar_one()
                    assert lock_free is True
            finally:
                engine.dispose()
        order.append(server_account_id)
        return original_attribute(db_arg, server_account_id, user_id)

    monkeypatch.setattr(listening, "attribute_account", checking_attribute)
    job = make_job(db, "plex_accounts_sync")

    listening.handle(db, job, settings)

    assert order == [2, 3]
    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert accounts[2].user_id == alice_user.id
    assert accounts[3].user_id == bob_user.id


def test_plex_library_map_translates_paths_and_sets_rating_key(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    artist = Artist(name="Map Artist", extra={})
    db.add(artist)
    db.flush()
    album = Album(artist_id=artist.id, title="Map Album (2021)", extra={})
    db.add(album)
    db.flush()
    first = add_track(
        db,
        "Map Artist/Map Album (2021)/01 - One.flac",
        title="One",
        album=album,
        artist=artist,
    )
    second = add_track(
        db,
        "Map Artist/Map Album (2021)/02 - Two.flac",
        title="Two",
        album=album,
        artist=artist,
    )
    third = add_track(
        db,
        "Map Artist/Library Root/03 - Three.flac",
        title="Three",
        album=album,
        artist=artist,
    )
    db.commit()

    monkeypatch.setattr(listening, "library_provider_for", lambda settings_arg: object())
    entries = [
        {
            "rating_key": "777",
            "file": "/data/media/Map Artist/Map Album (2021)/01 - One.flac",
        },
        {"rating_key": "778", "file": "/data/media/Not In Library/Unknown.flac"},
        {
            "rating_key": "779",
            "file": "/library/Map Artist/Library Root/03 - Three.flac",
        },
    ]
    monkeypatch.setattr(listening, "list_tracks", lambda settings_arg: iter(entries))
    job = make_job(db, "plex_library_map")

    listening.handle(db, job, settings)

    db.refresh(first)
    db.refresh(second)
    db.refresh(third)
    assert first.extra.get("plex_rating_key") == "777"
    assert "plex_rating_key" not in second.extra
    assert third.extra.get("plex_rating_key") == "779"


def test_listen_match_matches_each_key_artist_only_and_unmatched_after_attempts(
    db: Session, settings_factory: Any
) -> None:
    settings = listening_settings(settings_factory)
    library_artist = Artist(name="Library Artist", extra={})
    db.add(library_artist)
    db.flush()
    library_album = Album(artist_id=library_artist.id, title="Library Album", extra={})
    db.add(library_album)
    db.flush()
    plex_track = add_track(
        db,
        "Library Artist/Library Album/01 - Plex.flac",
        title="Plex Key Song",
        album=library_album,
        artist=library_artist,
        extra={"plex_rating_key": "rk-1"},
    )
    mbid_track = add_track(
        db,
        "Library Artist/Library Album/02 - MBID.flac",
        title="MBID Song",
        album=library_album,
        artist=library_artist,
        mbid="rec-mbid-2",
    )
    isrc_track = add_track(
        db,
        "Library Artist/Library Album/03 - ISRC.flac",
        title="ISRC Song",
        album=library_album,
        artist=library_artist,
        isrc="USABC1234567",
    )
    name_artist = Artist(name="Name Artist", extra={})
    db.add(name_artist)
    db.flush()
    name_album = Album(artist_id=name_artist.id, title="Name Album", extra={})
    db.add(name_album)
    db.flush()
    name_track = add_track(
        db,
        "Name Artist/Name Album/01 - Name Song.flac",
        title="Name Song",
        album=name_album,
        artist=name_artist,
    )
    by_plex = add_listen(
        db,
        listened_at=BASE_TIME,
        artist_name="Unknown",
        track_name="Unknown",
        plex_rating_key="rk-1",
    )
    by_mbid = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=1),
        artist_name="Unknown",
        track_name="Unknown",
        recording_mbid="rec-mbid-2",
    )
    by_isrc = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=2),
        artist_name="Unknown",
        track_name="Unknown",
        isrc="USABC1234567",
    )
    by_name_album = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=3),
        artist_name="name artist!",
        track_name="name song!",
        release_name="name album!",
    )
    by_name_no_album = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=4),
        artist_name="Name Artist",
        track_name="Name Song",
    )
    wrong_album = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=5),
        artist_name="Name Artist",
        track_name="Name Song",
        release_name="Other Album",
    )
    artist_only = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=6),
        artist_name="Name Artist",
        track_name="Missing Song",
    )
    no_match = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=7),
        artist_name="Nobody",
        track_name="Nothing",
    )
    db.commit()
    job = make_job(db, "listen_match")

    listening.handle(db, job, settings)

    for listen, track in (
        (by_plex, plex_track),
        (by_mbid, mbid_track),
        (by_isrc, isrc_track),
        (by_name_album, name_track),
        (by_name_no_album, name_track),
    ):
        db.refresh(listen)
        assert listen.match_status == "matched"
        assert listen.track_id == track.id
        assert listen.artist_id is not None

    db.refresh(by_plex)
    db.refresh(by_mbid)
    db.refresh(by_isrc)
    db.refresh(by_name_album)
    db.refresh(by_name_no_album)
    assert by_plex.artist_id == library_artist.id
    assert by_mbid.artist_id == library_artist.id
    assert by_isrc.artist_id == library_artist.id
    assert by_name_album.artist_id == name_artist.id
    assert by_name_no_album.artist_id == name_artist.id

    for pending in (wrong_album, artist_only, no_match):
        db.refresh(pending)
        assert pending.match_status == "pending"
        assert pending.track_id is None
        assert pending.extra.get("match_attempts") == 1
    db.refresh(wrong_album)
    db.refresh(artist_only)
    db.refresh(no_match)
    assert wrong_album.artist_id == name_artist.id
    assert artist_only.artist_id == name_artist.id
    assert no_match.artist_id is None

    listening.handle(db, job, settings)
    for pending in (wrong_album, artist_only, no_match):
        db.refresh(pending)
        assert pending.match_status == "pending"
        assert pending.extra.get("match_attempts") == 2

    listening.handle(db, job, settings)
    for pending in (wrong_album, artist_only, no_match):
        db.refresh(pending)
        assert pending.match_status == "unmatched"
        assert pending.extra.get("match_attempts") == 3
    db.refresh(artist_only)
    assert artist_only.artist_id == name_artist.id


def test_listen_match_uses_plex_rating_key_aliases_and_prefers_exact_key(
    db: Session, settings_factory: Any
) -> None:
    settings = listening_settings(settings_factory)
    artist = Artist(name="Alias Artist", extra={})
    db.add(artist)
    db.flush()
    album = Album(artist_id=artist.id, title="Alias Album", extra={})
    db.add(album)
    db.flush()
    alias_track = add_track(
        db,
        "Alias Artist/Alias Album/01 - Alias.flac",
        title="Alias Song",
        album=album,
        artist=artist,
        extra={
            "plex_rating_key": "rk-new",
            "plex_rating_key_aliases": ["rk-old", "rk-alias-only"],
        },
    )
    exact_track = add_track(
        db,
        "Alias Artist/Alias Album/02 - Exact.flac",
        title="Exact Song",
        album=album,
        artist=artist,
        extra={"plex_rating_key": "rk-old"},
    )
    exact_listen = add_listen(
        db,
        listened_at=BASE_TIME,
        artist_name="Unknown",
        track_name="Unknown",
        plex_rating_key="rk-old",
    )
    alias_listen = add_listen(
        db,
        listened_at=BASE_TIME + timedelta(seconds=1),
        artist_name="Unknown",
        track_name="Unknown",
        plex_rating_key="rk-alias-only",
    )
    db.commit()
    job = make_job(db, "listen_match")

    listening.handle(db, job, settings)

    db.refresh(exact_listen)
    db.refresh(alias_listen)
    assert exact_listen.match_status == "matched"
    assert exact_listen.track_id == exact_track.id
    assert exact_listen.artist_id == artist.id
    assert alias_listen.match_status == "matched"
    assert alias_listen.track_id == alias_track.id
    assert alias_listen.artist_id == artist.id


def test_listen_match_reconsiders_unmatched_after_new_track_arrives(
    db: Session, settings_factory: Any
) -> None:
    settings = listening_settings(settings_factory)
    listen = add_listen(
        db,
        listened_at=BASE_TIME,
        artist_name="New Artist",
        track_name="New Song",
    )
    db.commit()
    job = make_job(db, "listen_match")

    for _ in range(3):
        listening.handle(db, job, settings)
    db.refresh(listen)
    assert listen.match_status == "unmatched"
    assert listen.extra.get("match_attempts") == 3
    assert listen.extra.get("match_catalog_rev") is None
    previous_last_match_at = listen.extra.get("last_match_at")
    assert isinstance(previous_last_match_at, str)

    # No new track means the unmatched listen is not reconsidered.
    listening.handle(db, job, settings)
    db.refresh(listen)
    assert listen.match_status == "unmatched"
    assert listen.extra.get("match_attempts") == 3
    assert listen.extra.get("match_catalog_rev") is None
    assert listen.extra.get("last_match_at") == previous_last_match_at

    artist = Artist(name="New Artist", extra={})
    db.add(artist)
    db.flush()
    track = add_track(
        db,
        "New Artist/New Album/01 - New Song.flac",
        title="New Song",
        artist=artist,
        created_at=utcnow() + timedelta(seconds=5),
    )
    db.commit()

    listening.handle(db, job, settings)

    db.refresh(listen)
    assert listen.match_status == "matched"
    assert listen.track_id == track.id
    assert listen.artist_id == artist.id
    assert listen.extra.get("match_attempts") == 0
    assert listen.extra.get("match_catalog_rev") == track.created_at.astimezone(
        UTC
    ).isoformat()


def test_listen_match_picks_up_track_inserted_after_catalog_snapshot(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    artist = Artist(name="Late Artist", extra={})
    db.add(artist)
    db.flush()
    add_track(
        db,
        "Late Artist/Base Album/01 - Base Song.flac",
        title="Base Song",
        artist=artist,
        created_at=BASE_TIME,
    )
    listen = add_listen(
        db,
        listened_at=BASE_TIME,
        artist_name="Late Artist",
        track_name="Late Song",
        extra={"match_attempts": 2},
    )
    db.commit()
    job = make_job(db, "listen_match")
    late_created_at = BASE_TIME + timedelta(hours=1)
    original_match = listening._match_listen
    inserted = {"done": False}

    def match_with_late_track(
        db_arg: Session,
        listen_arg: Listen,
        track_index: dict[tuple[str, str], tuple[int, int]],
        album_track_index: dict[tuple[str, str, str], tuple[int, int]],
        artist_index: dict[str, int],
        catalog_rev: str | None,
    ) -> None:
        if not inserted["done"]:
            inserted["done"] = True
            add_track(
                db_arg,
                "Late Artist/Late Album/01 - Late Song.flac",
                title="Late Song",
                artist=artist,
                created_at=late_created_at,
            )
        original_match(
            db_arg,
            listen_arg,
            track_index,
            album_track_index,
            artist_index,
            catalog_rev,
        )

    monkeypatch.setattr(listening, "_match_listen", match_with_late_track)

    listening.handle(db, job, settings)

    db.refresh(listen)
    assert listen.match_status == "unmatched"
    assert listen.track_id is None
    assert listen.extra.get("match_attempts") == 3
    assert listen.extra.get("match_catalog_rev") == BASE_TIME.isoformat()

    monkeypatch.setattr(listening, "_match_listen", original_match)
    listening.handle(db, job, settings)

    db.refresh(listen)
    assert listen.match_status == "matched"
    assert listen.track_id is not None
    assert listen.extra.get("match_attempts") == 0
    assert listen.extra.get("match_catalog_rev") == late_created_at.isoformat()


def test_listen_match_retries_stale_unmatched_with_current_catalog_rev(
    db: Session, settings_factory: Any
) -> None:
    settings = listening_settings(settings_factory)
    artist = Artist(name="Stale Artist", extra={})
    db.add(artist)
    db.flush()
    track = add_track(
        db,
        "Stale Artist/Stale Album/01 - Stale Song.flac",
        title="Stale Song",
        artist=artist,
        created_at=BASE_TIME,
    )
    stale_last_match_at = (utcnow() - timedelta(hours=25)).isoformat()
    listen = add_listen(
        db,
        listened_at=BASE_TIME,
        artist_name="Stale Artist",
        track_name="Stale Song",
        match_status="unmatched",
        extra={
            "match_attempts": 3,
            "last_match_at": stale_last_match_at,
            "match_catalog_rev": BASE_TIME.isoformat(),
        },
    )
    db.commit()
    job = make_job(db, "listen_match")

    listening.handle(db, job, settings)

    db.refresh(listen)
    assert listen.match_status == "matched"
    assert listen.track_id == track.id
    assert listen.extra.get("match_attempts") == 0


def test_registry_maps_listening_and_relay_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for kind in (
        "plex_poll",
        "plex_accounts_sync",
        "plex_library_map",
        "listen_match",
    ):
        assert registry.handler_for(kind) is listening.handle

    relay_module = types.ModuleType("musicbuddy.jobs.relay")

    def relay_handle(db: Session, job: Job, settings: Any) -> None:
        del db, job, settings

    relay_module.handle = relay_handle  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "musicbuddy.jobs.relay", relay_module)
    assert registry.handler_for("relay_listens") is relay_handle
    assert registry.handler_for("listen_import") is relay_handle
    with pytest.raises(ValueError):
        registry.handler_for("not_a_kind")
