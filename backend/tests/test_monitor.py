"""Tests for monitoring, release availability, recycle purge and link health."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from musicbuddy.core import recycle, settings_store
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Album, Artist, Job, Notification, Release
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import monitor
from musicbuddy.jobs.control import JobStopped
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.listenbrainz import FakeListenBrainzProvider
from musicbuddy.providers.musicbrainz import FakeMusicBrainzProvider, MusicBrainzClient
from musicbuddy.providers.tidal import (
    FakeSourceProvider,
    TidalNotLinkedError,
    TidalProviderError,
)
from musicbuddy.providers.tidal.matching import ArtistNameMatch


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def _album(
    album_id: str,
    title: str,
    *,
    artist_id: str = "1001",
    artist: str = "Test Artist",
    date: str = "2026-06-01",
    kind: str = "album",
    cover: str | None = None,
    tracks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": album_id,
        "title": title,
        "artist": artist,
        "artist_id": artist_id,
        "cover": cover,
        "date": date,
        "kind": kind,
        "year": int(date[:4]),
        "barcode": None,
        "explicit": False,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "tracks": tracks
        if tracks is not None
        else [
            {
                "id": f"track-{album_id}",
                "title": "Track",
                "artist": artist,
                "artists": [artist],
                "disc": 1,
                "discs": 1,
                "track": 1,
                "isrc": f"USAAA{int(album_id) if album_id.isdigit() else 1:07d}",
            }
        ],
    }


class _NoPageSource(FakeSourceProvider):
    """Fake source that ignores the discography pagination callback."""

    def discography(
        self, artist_id: str, *, on_page: Callable[[], None] | None = None
    ) -> list[dict[str, Any]]:
        del on_page
        return super().discography(artist_id)


class _PagedSource(FakeSourceProvider):
    """Fake source that invokes the discography pagination callback per page."""

    def __init__(self, *, albums: list[dict[str, Any]], page_size: int) -> None:
        super().__init__(albums=albums)
        self._page_size = page_size

    def discography(
        self, artist_id: str, *, on_page: Callable[[], None] | None = None
    ) -> list[dict[str, Any]]:
        summaries = super().discography(artist_id)
        collected: list[dict[str, Any]] = []
        for start in range(0, len(summaries), self._page_size):
            collected.extend(summaries[start : start + self._page_size])
            if on_page is not None:
                on_page()
        return collected


def test_availability_check_enqueues_download_and_notification(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(
        name="Availability Artist",
        tidal_id="1001",
        monitored=True,
        owner_id=None,
        extra={},
        created_at=now,
    )
    db.add(artist)
    db.flush()
    release = Release(
        artist_id=artist.id,
        title="Northern Lights",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        status="announced",
        first_check=now - timedelta(days=1),
        next_check=now - timedelta(hours=1),
        extra={},
    )
    db.add(release)
    db.flush()
    job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token",
        payload={"release_id": release.id},
    )
    db.add(job)
    db.commit()

    fake_tidal = FakeSourceProvider()
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake_tidal)
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )

    monitor.handle(db, job, settings)
    db.refresh(release)
    assert release.status == "available"
    assert release.tidal_id == "2001"
    assert release.next_check is None

    downloads = db.scalars(select(Job).where(Job.kind == "download")).all()
    assert len(downloads) == 1
    assert downloads[0].priority == PRIORITY["new_release"]
    assert downloads[0].payload == {"tidal_id": "2001"}
    assert downloads[0].user_id == artist.owner_id
    assert downloads[0].extra.get("release_id") == release.id

    albums = db.scalars(select(Album).where(Album.tidal_id == "2001")).all()
    assert len(albums) == 1
    assert albums[0].status == "wanted"
    assert albums[0].cover == (
        "https://resources.tidal.com/images/11111111-1111-1111-1111-111111111111/640x640.jpg"
    )

    notifications = db.scalars(
        select(Notification).where(Notification.kind == "new_release")
    ).all()
    assert len(notifications) == 1
    assert notifications[0].dedupe_key == f"release:{release.id}:available"
    assert notifications[0].delivered_at is None


def test_availability_check_preserves_existing_album_cover(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(
        name="Cover Keep Artist", tidal_id="1001", monitored=True, extra={}
    )
    db.add(artist)
    db.flush()
    existing = Album(
        artist_id=artist.id,
        title="Northern Lights",
        tidal_id="2001",
        kind="album",
        status="wanted",
        cover="https://existing.test/keep.jpg",
        extra={},
    )
    db.add(existing)
    release = Release(
        artist_id=artist.id,
        title="Northern Lights",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        tidal_id="2001",
        status="announced",
        first_check=now - timedelta(days=1),
        next_check=now - timedelta(hours=1),
        extra={},
    )
    db.add(release)
    db.flush()
    job = Job(
        kind="availability_check",
        status="running",
        claim_token="cover-token",
        payload={"release_id": release.id},
    )
    db.add(job)
    db.commit()

    fake_tidal = FakeSourceProvider()
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake_tidal)
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    monitor.handle(db, job, settings)
    db.refresh(existing)
    assert existing.cover == "https://existing.test/keep.jpg"


def test_availability_check_preserves_existing_download_release_id_extra(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(name="Existing Extra Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    release = Release(
        artist_id=artist.id,
        title="Northern Lights",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        tidal_id="2001",
        status="announced",
        first_check=now - timedelta(days=1),
        next_check=now - timedelta(hours=1),
        extra={},
    )
    db.add(release)
    db.flush()
    existing = Job(
        kind="download",
        user_id=None,
        status="queued",
        priority=PRIORITY["new_release"],
        payload={"tidal_id": "2001"},
        extra={"release_id": 777},
    )
    job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token",
        payload={"release_id": release.id},
    )
    db.add_all([existing, job])
    db.commit()

    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(),
    )
    monitor.handle(db, job, settings)

    downloads = db.scalars(select(Job).where(Job.kind == "download")).all()
    assert len(downloads) == 1
    assert downloads[0].payload == {"tidal_id": "2001"}
    assert downloads[0].extra.get("release_id") == 777


@pytest.mark.parametrize(
    "case", ["empty_tracks", "not_streamable", "streamable_none", "incomplete"]
)
def test_availability_requires_complete_streamable_tracks(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(
        name="Incomplete Artist",
        tidal_id="1001",
        monitored=True,
        extra={},
        created_at=now,
    )
    db.add(artist)
    db.flush()
    release = Release(
        artist_id=artist.id,
        title="Incomplete Album",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        status="announced",
        first_check=now - timedelta(days=1),
        next_check=now - timedelta(minutes=1),
        extra={},
    )
    db.add(release)
    db.flush()
    job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token",
        payload={"release_id": release.id},
    )
    db.add(job)
    db.commit()

    album = _album("9001", "Incomplete Album", date=now.date().isoformat())
    if case == "empty_tracks":
        album["tracks"] = []
        fake: FakeSourceProvider = FakeSourceProvider(albums=[album])
    elif case == "not_streamable":
        album["tracks"][0]["streamable"] = False
        fake = FakeSourceProvider(albums=[album])
    elif case == "streamable_none":
        album["tracks"][0]["streamable"] = None
        fake = FakeSourceProvider(albums=[album])
    else:
        base = FakeSourceProvider(albums=[album])

        class IncompleteProvider(FakeSourceProvider):
            def album(self, album_id: str) -> dict[str, Any]:
                detail = copy.deepcopy(base.album(album_id))
                detail["complete"] = False
                return detail

        fake = IncompleteProvider(albums=[album])

    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    monitor.handle(db, job, settings)
    db.refresh(release)
    assert release.status == "announced"
    assert release.next_check is not None
    assert release.next_check > now
    assert db.scalars(select(Job).where(Job.kind == "download")).all() == []
    assert (
        db.scalars(select(Notification).where(Notification.kind == "new_release")).all()
        == []
    )


def test_availability_notification_and_download_dedupe_on_rerun(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(
        name="Dedupe Artist",
        tidal_id="1001",
        monitored=True,
        extra={},
        created_at=now,
    )
    db.add(artist)
    db.flush()
    release = Release(
        artist_id=artist.id,
        title="Northern Lights",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        status="announced",
        first_check=now - timedelta(days=1),
        next_check=now - timedelta(minutes=1),
        extra={},
    )
    db.add(release)
    db.flush()
    first_job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token-1",
        payload={"release_id": release.id},
    )
    db.add(first_job)
    db.commit()

    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    monitor.handle(db, first_job, settings)
    db.refresh(release)
    assert release.status == "available"
    release.status = "announced"
    release.next_check = now - timedelta(minutes=1)
    second_job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token-2",
        payload={"release_id": release.id},
    )
    db.add(second_job)
    db.commit()
    monitor.handle(db, second_job, settings)
    db.refresh(release)
    assert release.status == "available"

    notifications = db.scalars(
        select(Notification).where(
            Notification.dedupe_key == f"release:{release.id}:available"
        )
    ).all()
    assert len(notifications) == 1
    downloads = db.scalars(select(Job).where(Job.kind == "download")).all()
    assert len(downloads) == 1


def test_provider_blocked_propagates_from_availability(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(name="Blocked Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    release = Release(
        artist_id=artist.id,
        title="Blocked Album",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        status="announced",
        tidal_id="2001",
        next_check=now,
        extra={},
    )
    db.add(release)
    db.flush()
    job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token",
        payload={"release_id": release.id},
    )
    db.add(job)
    db.commit()

    class BlockedTidal(FakeSourceProvider):
        def album(self, album_id: str) -> dict[str, Any]:
            raise ProviderBlocked("tidal", now + timedelta(hours=1))

    monkeypatch.setattr(
        monitor, "source_for", lambda db_arg, settings_arg: BlockedTidal()
    )
    original_next_check = release.next_check
    with pytest.raises(ProviderBlocked):
        monitor.handle(db, job, settings)
    db.expire_all()
    stored_release = db.get(Release, release.id)
    assert stored_release is not None
    assert stored_release.status == "announced"
    assert stored_release.tidal_id == "2001"
    assert stored_release.first_check is None
    assert stored_release.next_check == original_next_check
    assert stored_release.extra == {}
    assert db.scalars(select(Job).where(Job.kind == "download")).all() == []
    assert db.scalars(select(Notification)).all() == []


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: TidalNotLinkedError("TIDAL download account is not linked"),
        lambda: TidalProviderError("Unable to load TIDAL session"),
    ],
    ids=["not_linked", "invalid_account"],
)
def test_availability_unlinked_account_parks_release_and_notifies_once(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Any,
) -> None:
    settings = settings_factory()
    fixed_now = utcnow()
    monkeypatch.setattr(monitor, "utcnow", lambda: fixed_now)
    artist = Artist(name="Unlinked Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    releases: list[Release] = []
    jobs: list[Job] = []
    for index in range(2):
        release = Release(
            artist_id=artist.id,
            title=f"Unlinked Album {index}",
            kind="album",
            release_date=fixed_now.date(),
            source="musicbrainz",
            status="announced",
            first_check=fixed_now - timedelta(days=1),
            next_check=fixed_now - timedelta(minutes=1),
            extra={},
        )
        db.add(release)
        db.flush()
        job = Job(
            kind="availability_check",
            status="running",
            claim_token=f"availability-token-{index}",
            payload={"release_id": release.id},
        )
        db.add(job)
        releases.append(release)
        jobs.append(job)
    db.commit()

    def unlinked(db_arg: Session, settings_arg: Any) -> Any:
        del db_arg, settings_arg
        raise error_factory()

    monkeypatch.setattr(monitor, "source_for", unlinked)
    for job in jobs:
        monitor.handle(db, job, settings)

    notifications = db.scalars(
        select(Notification).where(Notification.dedupe_key == "tidal_unlinked")
    ).all()
    assert len(notifications) == 1
    assert notifications[0].kind == "tidal_unlinked"
    assert notifications[0].user_id is None
    for release in releases:
        db.refresh(release)
        assert release.status == "announced"
        assert release.next_check == fixed_now + timedelta(hours=6)
        assert release.extra.get("blocked_reason") == "tidal_unlinked"
    assert db.scalars(select(Job).where(Job.kind == "download")).all() == []


def test_release_check_rolls_back_batch_when_claim_is_lost(
    db: Session,
    database_url: str,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    future = (utcnow() + timedelta(days=10)).date().isoformat()
    artist = Artist(name="Claim Artist", mbid="mbid-claim", monitored=True, extra={})
    db.add(artist)
    db.flush()
    job = Job(
        kind="release_check",
        status="running",
        claim_token="claim-token",
        payload={},
        extra={},
    )
    db.add(job)
    db.commit()
    job_id = job.id
    steal_engine = create_engine_from_url(database_url)

    class StealingProvider(FakeMusicBrainzProvider):
        def release_groups(self, artist_mbid: str) -> list[dict[str, Any]]:
            with make_session_factory(steal_engine)() as other:
                row = other.get(Job, job_id)
                assert row is not None
                row.claim_token = "stolen"
                other.commit()
            return super().release_groups(artist_mbid)

    provider = StealingProvider(
        release_groups_by_artist={
            "mbid-claim": [
                {
                    "id": "rg-claim",
                    "title": "Claim Album",
                    "primary-type": "Album",
                    "secondary-types": [],
                    "first-release-date": future,
                }
            ]
        }
    )
    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monkeypatch.setattr(
        monitor, "musicbrainz_provider_for", lambda db_arg, settings_arg: provider
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    try:
        with pytest.raises(JobStopped):
            monitor.handle(db, job, settings)
    finally:
        steal_engine.dispose()
    db.expire_all()
    assert db.scalars(select(Release)).all() == []
    stored = db.get(Job, job_id)
    assert stored is not None
    assert stored.claim_token == "stolen"
    assert stored.extra.get("cursor") is None


def test_availability_check_rolls_back_when_claim_is_lost(
    db: Session,
    database_url: str,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(name="Claim Availability Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    release = Release(
        artist_id=artist.id,
        title="Northern Lights",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        tidal_id="2001",
        status="announced",
        first_check=now - timedelta(days=1),
        next_check=now - timedelta(hours=1),
        extra={},
    )
    db.add(release)
    db.flush()
    job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token",
        payload={"release_id": release.id},
    )
    db.add(job)
    db.commit()
    job_id = job.id
    release_id = release.id
    original_next_check = release.next_check
    steal_engine = create_engine_from_url(database_url)

    class StealingSource(FakeSourceProvider):
        def album(self, album_id: str) -> dict[str, Any]:
            with make_session_factory(steal_engine)() as other:
                row = other.get(Job, job_id)
                assert row is not None
                row.claim_token = "stolen"
                other.commit()
            return super().album(album_id)

    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: StealingSource(),
    )
    try:
        with pytest.raises(JobStopped):
            monitor.handle(db, job, settings)
    finally:
        steal_engine.dispose()
    db.expire_all()
    stored_release = db.get(Release, release_id)
    assert stored_release is not None
    assert stored_release.status == "announced"
    assert stored_release.tidal_id == "2001"
    assert stored_release.next_check == original_next_check
    assert stored_release.extra == {}
    assert db.scalars(select(Album)).all() == []
    assert db.scalars(select(Job).where(Job.kind == "download")).all() == []
    assert db.scalars(select(Notification)).all() == []
    stored_job = db.get(Job, job_id)
    assert stored_job is not None
    assert stored_job.claim_token == "stolen"


def test_lock_running_job_rejects_job_without_claim_token(db: Session) -> None:
    job = Job(kind="release_check", status="running", claim_token=None, payload={})
    db.add(job)
    db.commit()
    with pytest.raises(JobStopped):
        monitor._lock_running_job(db, job)


def test_discography_sync_checkpoints_every_n_albums(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(name="Checkpoint Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = _NoPageSource(
        albums=[
            _album(str(4000 + index), f"Checkpoint Album {index}", date=today.isoformat())
            for index in range(5)
        ]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monkeypatch.setattr(monitor, "DISCOGRAPHY_CHECKPOINT_EVERY", 2)
    calls: list[int] = []
    original = monitor.control.checkpoint

    def spy(db_arg: Session, job_arg: Job) -> None:
        calls.append(int(job_arg.id))
        original(db_arg, job_arg)

    monkeypatch.setattr(monitor.control, "checkpoint", spy)
    monitor.handle(db, job, settings)
    assert len(calls) == 2
    releases = db.scalars(select(Release).where(Release.artist_id == artist.id)).all()
    assert len(releases) == 5


def test_discography_sync_queues_download_with_origin_release_id(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(name="Origin Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = _NoPageSource(
        albums=[_album("4200", "Origin Album", date=today.isoformat())]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monitor.handle(db, job, settings)

    releases = db.scalars(select(Release).where(Release.artist_id == artist.id)).all()
    assert len(releases) == 1
    downloads = db.scalars(select(Job).where(Job.kind == "download")).all()
    assert len(downloads) == 1
    assert downloads[0].payload == {"tidal_id": "4200"}
    assert downloads[0].extra.get("release_id") == releases[0].id


def test_discography_sync_sets_new_cover_and_preserves_existing_cover(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(name="Cover Sync Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    existing = Album(
        artist_id=artist.id,
        title="Existing Cover Album",
        tidal_id="4400",
        kind="album",
        status="wanted",
        cover="https://existing.test/cover.jpg",
        extra={},
    )
    db.add(existing)
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    new_cover = "https://resources.tidal.com/images/new-album.jpg"
    fake = _NoPageSource(
        albums=[
            _album(
                "4400",
                "Existing Cover Album",
                date=today.isoformat(),
                cover="https://resources.tidal.com/replace.jpg",
            ),
            _album(
                "4401",
                "New Cover Album",
                date=today.isoformat(),
                cover=new_cover,
            ),
        ]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monitor.handle(db, job, settings)

    existing_after = db.scalar(select(Album).where(Album.tidal_id == "4400"))
    new_album = db.scalar(select(Album).where(Album.tidal_id == "4401"))
    assert existing_after is not None
    assert existing_after.cover == "https://existing.test/cover.jpg"
    assert new_album is not None
    assert new_album.cover == new_cover


def test_discography_sync_heartbeats_on_each_fetched_page(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(name="Paged Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = _PagedSource(
        albums=[
            _album(str(4300 + index), f"Paged Album {index}", date=today.isoformat())
            for index in range(4)
        ],
        page_size=2,
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    calls: list[int] = []
    original = monitor.control.checkpoint

    def spy(db_arg: Session, job_arg: Job) -> None:
        calls.append(int(job_arg.id))
        original(db_arg, job_arg)

    monkeypatch.setattr(monitor.control, "checkpoint", spy)
    monitor.handle(db, job, settings)
    assert calls == [int(job.id), int(job.id)]
    releases = db.scalars(select(Release).where(Release.artist_id == artist.id)).all()
    assert len(releases) == 4


def test_discography_sync_rolls_back_when_claim_is_lost(
    db: Session,
    database_url: str,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(name="Stolen Sync Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    job_id = job.id
    steal_engine = create_engine_from_url(database_url)

    class StealingSource(FakeSourceProvider):
        def discography(
            self, artist_id: str, *, on_page: Callable[[], None] | None = None
        ) -> list[dict[str, Any]]:
            del on_page
            with make_session_factory(steal_engine)() as other:
                row = other.get(Job, job_id)
                assert row is not None
                row.claim_token = "stolen"
                other.commit()
            return super().discography(artist_id)

    fake = StealingSource(
        albums=[_album("4100", "Stolen Album", date=today.isoformat())]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    try:
        with pytest.raises(JobStopped):
            monitor.handle(db, job, settings)
    finally:
        steal_engine.dispose()
    db.expire_all()
    assert db.scalars(select(Release)).all() == []
    assert db.scalars(select(Album)).all() == []
    assert db.scalars(select(Job).where(Job.kind == "download")).all() == []


def test_release_check_announces_new_future_release_and_notifies(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    future = (utcnow() + timedelta(days=30)).date()
    artist = Artist(name="Future Artist", mbid="mbid-future", monitored=True, extra={})
    db.add(artist)
    db.commit()

    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(
            release_groups_by_artist={
                "mbid-future": [
                    {
                        "id": "rg-future",
                        "title": "Future Album",
                        "primary-type": "Album",
                        "secondary-types": [],
                        "first-release-date": future.isoformat(),
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    job = Job(kind="release_check", status="running", claim_token="release-token", payload={})
    db.add(job)
    db.commit()

    monitor.handle(db, job, settings)
    releases = db.scalars(select(Release)).all()
    assert len(releases) == 1
    assert releases[0].title == "Future Album"
    assert releases[0].status == "announced"
    assert releases[0].mbid == "rg-future"
    assert releases[0].release_date == future
    assert releases[0].next_check is not None
    notifications = db.scalars(
        select(Notification).where(Notification.kind == "new_release")
    ).all()
    assert len(notifications) == 1


def test_release_check_notification_dedupe_on_rerun(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    future = (utcnow() + timedelta(days=20)).date()
    artist = Artist(name="Rerun Artist", mbid="mbid-rerun", monitored=True, extra={})
    db.add(artist)
    db.commit()
    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(
            release_groups_by_artist={
                "mbid-rerun": [
                    {
                        "id": "rg-rerun",
                        "title": "Rerun Album",
                        "primary-type": "Album",
                        "secondary-types": [],
                        "first-release-date": future.isoformat(),
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    first = Job(
        kind="release_check",
        status="running",
        claim_token="release-token-1",
        payload={},
    )
    db.add(first)
    db.commit()
    monitor.handle(db, first, settings)
    second = Job(
        kind="release_check",
        status="running",
        claim_token="release-token-2",
        payload={},
    )
    db.add(second)
    db.commit()
    monitor.handle(db, second, settings)
    assert len(db.scalars(select(Release)).all()) == 1
    notifications = db.scalars(
        select(Notification).where(Notification.kind == "new_release")
    ).all()
    assert len(notifications) == 1
    release = db.scalars(select(Release)).one()
    assert notifications[0].dedupe_key == f"release:{release.id}:announced"


def test_release_check_fetches_listenbrainz_once_and_filters_by_mbid(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    future = (utcnow() + timedelta(days=15)).date().isoformat()

    class CountingListenBrainz(FakeListenBrainzProvider):
        def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
            super().__init__(rows)
            self.calls: list[str | None] = []

        def fresh_releases(
            self, artist_mbid: str | None = None
        ) -> list[dict[str, Any]]:
            self.calls.append(artist_mbid)
            return super().fresh_releases(artist_mbid)

    lb = CountingListenBrainz(
        {
            "mbid-one": [
                {
                    "mbid": "rg-lb-one",
                    "title": "LB One",
                    "release_date": future,
                    "kind": "album",
                }
            ],
            "mbid-two": [
                {
                    "mbid": "rg-lb-two",
                    "title": "LB Two",
                    "release_date": future,
                    "kind": "album",
                }
            ],
        }
    )
    for name, mbid in (("One", "mbid-one"), ("Two", "mbid-two")):
        db.add(Artist(name=f"LB {name}", mbid=mbid, monitored=True, extra={}))
    db.commit()
    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg, db_arg=None: lb,
    )
    job = Job(kind="release_check", status="running", claim_token="release-token", payload={})
    db.add(job)
    db.commit()
    monitor.handle(db, job, settings)
    assert lb.calls == [None]
    titles = sorted(release.title for release in db.scalars(select(Release)).all())
    assert titles == ["LB One", "LB Two"]


def test_release_check_exact_id_match_precedes_conflicting_title_fallback(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(name="Conflict Artist", mbid="mbid-conflict", monitored=True, extra={})
    db.add(artist)
    db.flush()
    existing = Release(
        artist_id=artist.id,
        title="Same Album",
        kind="album",
        release_date=today,
        source="musicbrainz",
        mbid="old-mbid",
        status="announced",
        extra={},
    )
    db.add(existing)
    db.commit()
    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(
            release_groups_by_artist={
                "mbid-conflict": [
                    {
                        "id": "new-mbid",
                        "title": "Same Album",
                        "primary-type": "Album",
                        "secondary-types": [],
                        "first-release-date": today.isoformat(),
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    job = Job(kind="release_check", status="running", claim_token="release-token", payload={})
    db.add(job)
    db.commit()
    monitor.handle(db, job, settings)
    mbids = sorted(release.mbid for release in db.scalars(select(Release)).all())
    assert mbids == ["new-mbid", "old-mbid"]


def test_release_check_merges_title_date_fallback_without_id_conflict(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(name="Merge Artist", mbid="mbid-merge", monitored=True, extra={})
    db.add(artist)
    db.flush()
    existing = Release(
        artist_id=artist.id,
        title="Merge Album",
        kind="album",
        release_date=today,
        source="musicbrainz",
        mbid=None,
        tidal_id=None,
        status="announced",
        extra={},
    )
    db.add(existing)
    db.commit()
    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(
            release_groups_by_artist={
                "mbid-merge": [
                    {
                        "id": "merge-mbid",
                        "title": "Merge Album",
                        "primary-type": "Album",
                        "secondary-types": [],
                        "first-release-date": today.isoformat(),
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    job = Job(kind="release_check", status="running", claim_token="release-token", payload={})
    db.add(job)
    db.commit()
    monitor.handle(db, job, settings)
    releases = db.scalars(select(Release)).all()
    assert len(releases) == 1
    assert releases[0].mbid == "merge-mbid"


def test_release_check_resumes_from_cursor_after_job_stopped(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    future = (utcnow() + timedelta(days=10)).date().isoformat()
    artists: list[Artist] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    for index in range(1, 4):
        mbid = f"mbid-cursor-{index}"
        artist = Artist(name=f"Cursor Artist {index}", mbid=mbid, monitored=True, extra={})
        db.add(artist)
        artists.append(artist)
        groups[mbid] = [
            {
                "id": f"rg-cursor-{index}",
                "title": f"Cursor Album {index}",
                "primary-type": "Album",
                "secondary-types": [],
                "first-release-date": future,
            }
        ]
    db.flush()
    job = Job(
        kind="release_check",
        status="running",
        claim_token="cursor-token",
        payload={},
        extra={},
    )
    db.add(job)
    db.commit()

    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(
            release_groups_by_artist=groups
        ),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )

    calls: list[int] = []
    real_checkpoint = monitor.control.checkpoint

    def stop_before_second(db_arg: Session, job_arg: Job) -> None:
        calls.append(len(calls) + 1)
        if len(calls) >= 2:
            raise JobStopped("shutdown")
        real_checkpoint(db_arg, job_arg)

    monkeypatch.setattr(monitor.control, "checkpoint", stop_before_second)
    with pytest.raises(JobStopped):
        monitor.handle(db, job, settings)
    db.expire_all()
    stored_job = db.get(Job, job.id)
    assert stored_job is not None
    assert stored_job.extra.get("cursor") == artists[0].id
    assert len(db.scalars(select(Release)).all()) == 1
    assert len(calls) == 2

    monkeypatch.setattr(monitor.control, "checkpoint", lambda db_arg, job_arg: None)
    monitor.handle(db, stored_job, settings)
    releases = db.scalars(select(Release).order_by(Release.id)).all()
    assert [release.title for release in releases] == [
        "Cursor Album 1",
        "Cursor Album 2",
        "Cursor Album 3",
    ]
    db.refresh(stored_job)
    assert stored_job.extra.get("cursor") == artists[-1].id


def test_discography_sync_skips_tidal_id_held_by_another_artist(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    artist = Artist(name="Homonym Artist", monitored=True, extra={})
    holder = Artist(
        name="Homonym Artist", tidal_id="7001", monitored=False, extra={}
    )
    db.add_all([artist, holder])
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = FakeSourceProvider(
        artists=[{"id": "7001", "name": "Homonym Artist"}], albums=[]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)

    monitor.handle(db, job, settings)

    db.refresh(artist)
    db.refresh(holder)
    db.refresh(job)
    assert artist.tidal_id is None
    assert holder.tidal_id == "7001"
    assert job.extra.get("warnings") == [
        "Skipped TIDAL artist id assignment: another library artist "
        "already has that TIDAL id"
    ]


def test_discography_sync_skips_ambiguous_name_match_for_mbid_artist(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    artist = Artist(
        name="Twin Artist", mbid="twin-mbid", monitored=True, extra={}
    )
    homonym = Artist(name="Twin Artist", monitored=False, extra={})
    db.add_all([artist, homonym])
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = FakeSourceProvider(
        artists=[{"id": "7002", "name": "Twin Artist"}], albums=[]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)

    monitor.handle(db, job, settings)

    db.refresh(artist)
    db.refresh(homonym)
    db.refresh(job)
    assert artist.tidal_id is None
    assert homonym.tidal_id is None
    assert job.extra.get("warnings") == [
        "Skipped TIDAL artist id assignment: name matches multiple library artists"
    ]


def test_discography_sync_skips_ambiguous_provider_name_results(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    artist = Artist(
        name="Provider Homonym", mbid="provider-mbid", monitored=True, extra={}
    )
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = FakeSourceProvider(
        artists=[
            {"id": "7011", "name": "Provider Homonym"},
            {"id": "7012", "name": "Provider Homonym"},
        ],
        albums=[],
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)

    monitor.handle(db, job, settings)

    db.refresh(artist)
    db.refresh(job)
    assert artist.tidal_id is None
    assert job.extra.get("warnings") == ["ambiguous TIDAL artist name"]


def test_discography_sync_assigns_single_exact_provider_name_result(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    artist = Artist(
        name="Unique Provider Artist", mbid="unique-mbid", monitored=True, extra={}
    )
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = FakeSourceProvider(
        artists=[
            {"id": "7013", "name": "Unique Provider Artist"},
            {"id": "7014", "name": "Unique Provider Artist Tribute"},
        ],
        albums=[],
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)

    monitor.handle(db, job, settings)

    db.refresh(artist)
    db.refresh(job)
    assert artist.tidal_id == "7013"
    assert job.extra == {}


def test_discography_sync_skips_future_and_announced_and_preserves_next_check(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    today = now.date()
    future = (now + timedelta(days=10)).date()
    artist = Artist(name="Sync Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    next_check = now + timedelta(days=3)
    release = Release(
        artist_id=artist.id,
        title="Announced Album",
        kind="album",
        release_date=today,
        source="musicbrainz",
        status="announced",
        next_check=next_check,
        extra={},
    )
    db.add(release)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()

    fake = FakeSourceProvider(
        albums=[
            _album("3001", "Forthcoming Album", date=future.isoformat()),
            _album("3002", "Announced Album", date=today.isoformat()),
        ]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monitor.handle(db, job, settings)

    releases = db.scalars(select(Release)).all()
    assert len(releases) == 1
    db.refresh(release)
    assert release.status == "announced"
    assert release.next_check == next_check
    assert release.tidal_id == "3002"
    albums = db.scalars(select(Album)).all()
    assert [album.title for album in albums] == []
    assert db.scalars(select(Job).where(Job.kind == "download")).all() == []


def test_discography_sync_aborts_unmonitored_artist(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(
        name="Unmonitored Artist",
        tidal_id="1001",
        monitored=False,
        extra={},
    )
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    db.commit()
    fake = FakeSourceProvider(
        albums=[_album("3001", "Should Not Sync", date=today.isoformat())]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monitor.handle(db, job, settings)
    assert db.scalars(select(Album)).all() == []
    assert db.scalars(select(Release)).all() == []
    assert db.scalars(select(Job).where(Job.kind == "download")).all() == []


def test_concurrent_release_check_and_discography_sync_do_not_duplicate(
    database_url: str,
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist = Artist(
        name="Concurrent Artist",
        mbid="mbid-concurrent",
        tidal_id="1001",
        monitored=True,
        extra={},
    )
    db.add(artist)
    db.flush()
    release_job = Job(
        kind="release_check", status="running", claim_token="release-token", payload={}
    )
    sync_job = Job(
        kind="discography_sync",
        status="running",
        claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add_all([release_job, sync_job])
    db.commit()
    release_job_id = release_job.id
    sync_job_id = sync_job.id

    fake_tidal = FakeSourceProvider(
        albums=[
            _album(
                "9001",
                "Concurrent Album",
                artist="Concurrent Artist",
                date=today.isoformat(),
            )
        ]
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake_tidal)
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(
            release_groups_by_artist={
                "mbid-concurrent": [
                    {
                        "id": "rg-concurrent",
                        "title": "Concurrent Album",
                        "primary-type": "Album",
                        "secondary-types": [],
                        "first-release-date": today.isoformat(),
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )

    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def run_job(job_id: int) -> None:
        engine = create_engine_from_url(database_url)
        try:
            factory = make_session_factory(engine)
            with factory() as session:
                job = session.get(Job, job_id)
                assert job is not None
                barrier.wait(timeout=5)
                monitor.handle(session, job, settings)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            engine.dispose()

    threads = [
        threading.Thread(target=run_job, args=(release_job_id,)),
        threading.Thread(target=run_job, args=(sync_job_id,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []

    db.expire_all()
    releases = db.scalars(select(Release)).all()
    assert len(releases) == 1
    assert releases[0].title == "Concurrent Album"
    assert len(db.scalars(select(Album)).all()) == 1


def test_recycle_purge_removes_only_old_entries_inside_recycle(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    library.mkdir(parents=True)
    now = datetime.now(UTC)
    old_tree = library / "old-album"
    old_tree.mkdir()
    (old_tree / "track.flac").write_bytes(b"old")
    old_recycled = recycle.move(library, old_tree, now=now - timedelta(days=30))
    fresh_tree = library / "fresh-album"
    fresh_tree.mkdir()
    (fresh_tree / "track.flac").write_bytes(b"fresh")
    fresh_recycled = recycle.move(library, fresh_tree, now=now)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")

    settings = settings_factory(library_path=str(library))
    job = Job(kind="recycle_purge", payload={})
    db.add(job)
    db.commit()

    monitor.handle(db, job, settings)
    assert not old_recycled.exists()
    assert not old_recycled.with_name(old_recycled.name + ".json").exists()
    assert fresh_recycled.exists()
    assert fresh_recycled.with_name(fresh_recycled.name + ".json").exists()
    assert (fresh_recycled / "track.flac").read_bytes() == b"fresh"
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_musicbrainz_rate_uses_loaded_app_settings(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory(
        musicbrainz_url="https://musicbrainz.test",
    )
    settings_store.update(db, {"musicbrainz_rps": 2.0})
    sleeps: list[float] = []
    requests: list[httpx.Request] = []
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += float(seconds)
        if len(sleeps) > 5:
            raise AssertionError("rate limiter did not converge")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "recordings": [
                    {
                        "id": "mb-rate-recording",
                        "title": "Rate Track",
                        "length": 200000,
                        "artist-credit": [{"name": "Rate Artist"}],
                    }
                ]
            },
        )

    client = MusicBrainzClient(
        db,
        settings,
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        now=lambda: clock["now"],
    )
    try:
        client.match_recording(
            isrc="USZZZ2600001",
            title="Rate Track",
            artist="Rate Artist",
            duration=None,
        )
        client.match_recording(
            isrc="USZZZ2600002",
            title="Rate Track Two",
            artist="Rate Artist",
            duration=None,
        )
    finally:
        client.close()
    assert len(requests) == 2
    assert sleeps == [0.5]


def test_availability_check_marks_not_on_tidal_after_window(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    now = utcnow()
    artist = Artist(name="Missing Artist", tidal_id="missing", monitored=True, extra={})
    db.add(artist)
    db.flush()
    release_date = (now - timedelta(days=65)).date()
    release = Release(
        artist_id=artist.id,
        title="Missing Album",
        kind="album",
        release_date=release_date,
        source="musicbrainz",
        status="announced",
        first_check=now - timedelta(days=65),
        next_check=now - timedelta(hours=1),
        extra={},
    )
    db.add(release)
    db.flush()
    job = Job(
        kind="availability_check",
        status="running",
        claim_token="availability-token",
        payload={"release_id": release.id},
    )
    db.add(job)
    db.commit()

    monkeypatch.setattr(
        monitor,
        "source_for",
        lambda db_arg, settings_arg: FakeSourceProvider(albums=[]),
    )
    monitor.handle(db, job, settings)
    db.refresh(release)
    assert release.status == "not_on_tidal"
    assert release.next_check is None
    album = db.scalars(select(Album).where(Album.artist_id == artist.id)).one()
    assert album.status == "wanted"
    assert album.title == "Missing Album"
    assert album.release_date == release_date
    count = db.scalar(select(func.count(Notification.id)))
    assert count == 0


def test_release_check_carries_tidal_cover_to_wanted_album(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    future = (utcnow() + timedelta(days=30)).date()
    cover = "https://resources.tidal.com/images/future-cover.jpg"
    artist = Artist(
        name="Tidal Cover Artist",
        mbid="mbid-cover",
        tidal_id="1001",
        monitored=True,
        policy="all",
        extra={},
    )
    db.add(artist)
    db.commit()
    fake_tidal = FakeSourceProvider(
        albums=[
            _album(
                "9101",
                "Covered Future",
                artist_id="1001",
                artist=artist.name,
                date=future.isoformat(),
                cover=cover,
            )
        ]
    )
    monkeypatch.setattr(
        monitor, "source_for", lambda db_arg, settings_arg: fake_tidal
    )
    monkeypatch.setattr(
        monitor,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: FakeMusicBrainzProvider(
            release_groups_by_artist={
                "mbid-cover": [
                    {
                        "id": "rg-cover",
                        "title": "Covered Future",
                        "primary-type": "Album",
                        "secondary-types": [],
                        "first-release-date": future.isoformat(),
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        monitor,
        "listenbrainz_provider_for",
        lambda settings_arg: FakeListenBrainzProvider(),
    )
    job = Job(
        kind="release_check",
        status="running",
        claim_token="release-cover-token",
        payload={},
    )
    db.add(job)
    db.commit()

    monitor.handle(db, job, settings)
    album = db.scalar(select(Album).where(Album.tidal_id == "9101"))
    assert album is not None
    assert album.title == "Covered Future"
    assert album.cover == cover
    release = db.scalar(select(Release).where(Release.album_id == album.id))
    assert release is not None
    assert release.mbid == "rg-cover"


def test_fill_album_cover_if_empty_does_not_overwrite_concurrent_fill(
    db: Session, database_url: str
) -> None:
    artist = Artist(name="Concurrent Cover Artist", extra={})
    db.add(artist)
    db.flush()
    album = Album(
        artist_id=artist.id,
        title="Concurrent Cover Album",
        tidal_id="9201",
        kind="album",
        status="wanted",
        cover=None,
        extra={},
    )
    db.add(album)
    db.commit()
    album_id = int(album.id)

    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as other:
            row = other.get(Album, album_id)
            assert row is not None
            row.cover = "https://winner.test/cover.jpg"
            other.commit()
    finally:
        engine.dispose()

    assert (
        monitor.fill_album_cover_if_empty(
            db, album_id, "https://loser.test/cover.jpg"
        )
        is False
    )
    db.commit()
    db.expire_all()
    stored = db.get(Album, album_id)
    assert stored is not None
    assert stored.cover == "https://winner.test/cover.jpg"

def test_recycle_purge_keeps_entries_for_active_resync_jobs(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    library.mkdir(parents=True)
    now = datetime.now(UTC)
    resync_job = Job(
        kind="artist_resync",
        status="running",
        priority=0,
        payload={"artist_id": 1, "version": "v1"},
        extra={"stage": "cleanup"},
    )
    db.add(resync_job)
    db.commit()
    resync_job_id = int(resync_job.id)
    op_id = f"resync:{resync_job_id}:5"
    old_tree = library / "old-album"
    old_tree.mkdir()
    (old_tree / "track.flac").write_bytes(b"resync")
    resync_recycled = recycle.move(library, old_tree, op_id=op_id, now=now - timedelta(days=30))
    plain_tree = library / "plain-album"
    plain_tree.mkdir()
    (plain_tree / "track.flac").write_bytes(b"plain")
    plain_recycled = recycle.move(library, plain_tree, now=now - timedelta(days=30))

    settings = settings_factory(library_path=str(library))
    purge_job = Job(kind="recycle_purge", payload={})
    db.add(purge_job)
    db.commit()
    monitor.handle(db, purge_job, settings)

    assert resync_recycled.exists()
    assert not plain_recycled.exists()

    resync_row = db.get(Job, resync_job_id)
    assert resync_row is not None
    resync_row.status = "done"
    db.commit()
    second_purge = Job(kind="recycle_purge", payload={})
    db.add(second_purge)
    db.commit()
    monitor.handle(db, second_purge, settings)
    assert not resync_recycled.exists()


def _new_sync(
    db: Session, name: str, *, mbid: str | None = None
) -> tuple[Artist, Job]:
    artist = Artist(name=name, mbid=mbid, monitored=True, extra={})
    db.add(artist)
    db.flush()
    job = Job(
        kind="discography_sync", status="running", claim_token="sync-token",
        payload={"artist_id": artist.id},
    )
    db.add(job)
    return artist, job


def test_artist_name_index_counts_normalized_names_and_high_water(db: Session) -> None:
    first = Artist(name="  The   Band ", tidal_id="8801", extra={})
    second = Artist(name="the band", monitored=False, extra={})
    third = Artist(name="AC/DC", extra={})
    db.add_all([first, second, third])
    db.flush()
    expected_max = max(int(first.id), int(second.id), int(third.id))
    counts, high_water = monitor.artist_name_index(db)
    assert counts == {"the band": 2, "ac/dc": 1}
    assert high_water == expected_max


def test_apply_artist_match_assigns_only_tidal_id(db: Session) -> None:
    artist = Artist(
        name="Helper Artist", mbid="mbid-helper", monitored=True,
        policy="albums", owner_id=None, extra={},
    )
    db.add(artist)
    db.commit()
    artist_id = int(artist.id)
    status = monitor.apply_artist_match(
        db, artist_id, "Helper Artist", "mbid-helper",
        ArtistNameMatch(tidal_id="7201", reason="matched"),
    )
    assert status == "matched"
    db.commit()
    db.refresh(artist)
    assert artist.tidal_id == "7201"
    assert (artist.policy, artist.monitored, artist.owner_id) == ("albums", True, None)
    assert db.scalars(select(Job)).all() == []


@pytest.mark.parametrize(
    ("expected_name", "expected_mbid", "linked"),
    [
        ("Renamed Target", "mbid-stale", None),
        ("Stale Target", "other-mbid", None),
        ("Stale Target", "mbid-stale", "existing-id"),
    ],
)
def test_apply_artist_match_returns_changed_for_stale_target(
    db: Session, expected_name: str, expected_mbid: str, linked: str | None
) -> None:
    artist = Artist(name="Stale Target", mbid="mbid-stale", tidal_id=linked, extra={})
    db.add(artist)
    db.commit()
    artist_id = int(artist.id)
    status = monitor.apply_artist_match(
        db, artist_id, expected_name, expected_mbid,
        ArtistNameMatch(tidal_id="7202", reason="matched"),
    )
    assert status == "changed"
    assert db.get(Artist, artist_id).tidal_id == linked


def test_apply_artist_match_returns_changed_for_missing_target(db: Session) -> None:
    artist = Artist(name="Deleted Target", extra={})
    db.add(artist)
    db.flush()
    artist_id = int(artist.id)
    db.delete(artist)
    db.commit()
    status = monitor.apply_artist_match(
        db, artist_id, "Deleted Target", None,
        ArtistNameMatch(tidal_id="7203", reason="matched"),
    )
    assert status == "changed"


def test_apply_artist_match_refuses_new_duplicate_above_index_high_water(
    db: Session,
) -> None:
    artist = Artist(name="Indexed Artist", monitored=True, extra={})
    db.add(artist)
    db.commit()
    artist_id = int(artist.id)
    name_index = monitor.artist_name_index(db)
    db.add(Artist(name="  indexed   artist ", monitored=False, extra={}))
    db.commit()
    status = monitor.apply_artist_match(
        db, artist_id, artist.name, None,
        ArtistNameMatch(tidal_id="7206", reason="matched"), name_index=name_index,
    )
    assert status == "local_duplicate"
    assert db.get(Artist, artist_id).tidal_id is None


def test_apply_artist_match_unique_race_returns_held_without_aborting_outer_work(
    db: Session, database_url: str
) -> None:
    artist = Artist(name="Race Target", extra={})
    unrelated = Artist(name="Unrelated", extra={})
    db.add_all([artist, unrelated])
    db.commit()
    artist_id = int(artist.id)
    unrelated_id = int(unrelated.id)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    inserted = {"done": False}

    def insert_holder(session: Session, flush_context: Any, instances: Any) -> None:
        del flush_context, instances
        if session is not db or inserted["done"]:
            return
        inserted["done"] = True
        with factory() as other:
            other.add(Artist(name="Race Holder", tidal_id="7208", extra={}))
            other.commit()

    event.listen(Session, "before_flush", insert_holder)
    try:
        status = monitor.apply_artist_match(
            db, artist_id, "Race Target", None,
            ArtistNameMatch(tidal_id="7208", reason="matched"),
        )
    finally:
        event.remove(Session, "before_flush", insert_holder)
        engine.dispose()
    assert status == "held"
    assert db.get(Artist, artist_id).tidal_id is None
    row = db.get(Artist, unrelated_id)
    assert row is not None
    row.name = "Unrelated Updated"
    db.commit()
    db.expire_all()
    assert db.get(Artist, artist_id).tidal_id is None
    assert db.scalar(select(Artist.id).where(Artist.tidal_id == "7208")) is not None
    assert db.get(Artist, unrelated_id).name == "Unrelated Updated"


def test_discography_sync_skips_local_duplicate_without_mbid(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    artist, job = _new_sync(db, "No Mbid Sync")
    db.add(Artist(name="no mbid sync", monitored=False, extra={}))
    db.commit()
    fake = FakeSourceProvider(artists=[{"id": "7210", "name": "No Mbid Sync"}])
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monitor.handle(db, job, settings)
    db.refresh(artist)
    db.refresh(job)
    assert artist.tidal_id is None
    assert job.extra.get("warnings") == [
        "Skipped TIDAL artist id assignment: name matches multiple library artists"
    ]


@pytest.mark.parametrize("reserve", ["target", "same_tid"])
def test_discography_sync_skips_pending_approval_match(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch, reserve: str
) -> None:
    settings = settings_factory()
    artist, job = _new_sync(db, "Pending Sync Artist")
    if reserve == "target":
        pending = Job(
            kind="monitor_artist", status="pending_approval",
            payload={"artist_id": artist.id}, extra={},
        )
    else:
        pending = Job(
            kind="monitor_artist", status="pending_approval",
            payload={"artist_id": 999999},
            extra={"artist_add": {"name": "Pending Other", "tidal_id": "7211"}},
        )
    db.add(pending)
    db.commit()
    fake = FakeSourceProvider(artists=[{"id": "7211", "name": "Pending Sync Artist"}])
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    monitor.handle(db, job, settings)
    db.refresh(artist)
    db.refresh(job)
    assert artist.tidal_id is None
    assert job.extra.get("warnings") is None


def test_discography_sync_skips_when_manual_link_wins_after_match(
    db: Session, database_url: str, settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    today = utcnow().date()
    artist, job = _new_sync(db, "Manual Win Artist")
    artist_id = int(artist.id)
    db.commit()
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)

    class ManualWinsSource(FakeSourceProvider):
        def match_artist_name(self, name: str, mbid: str | None = None) -> ArtistNameMatch:
            result = super().match_artist_name(name, mbid)
            with factory() as other:
                row = other.get(Artist, artist_id)
                assert row is not None
                row.tidal_id = "manual-id"
                other.commit()
            return result

    fake = ManualWinsSource(
        artists=[{"id": "7212", "name": "Manual Win Artist"}],
        albums=[
            _album("7220", "Stale Candidate Album", artist_id="7212", date=today.isoformat())
        ],
    )
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: fake)
    try:
        monitor.handle(db, job, settings)
    finally:
        engine.dispose()
    db.expire_all()
    assert db.get(Artist, artist_id).tidal_id == "manual-id"
    assert db.scalars(select(Release)).all() == []
    assert db.scalars(select(Album)).all() == []


@pytest.mark.parametrize(
    ("reason", "tidal_id", "warning"),
    [
        (
            "incomplete",
            None,
            "Skipped TIDAL artist id assignment: incomplete TIDAL search; "
            "link the artist manually",
        ),
        (
            "conflict",
            "7213",
            "Skipped TIDAL artist id assignment: MBID conflict; link the artist "
            "manually",
        ),
    ],
)
def test_discography_sync_warns_for_incomplete_and_conflict_matches(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch,
    reason: str, tidal_id: str | None, warning: str,
) -> None:
    settings = settings_factory()
    artist, job = _new_sync(db, "Reason Artist", mbid="reason-mbid")
    db.commit()

    class ReasonSource(FakeSourceProvider):
        def match_artist_name(self, name: str, mbid: str | None = None) -> ArtistNameMatch:
            del name, mbid
            return ArtistNameMatch(tidal_id=tidal_id, reason=reason)

    source = ReasonSource(albums=[])
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: source)
    monitor.handle(db, job, settings)
    db.refresh(artist)
    db.refresh(job)
    assert artist.tidal_id is None
    assert job.extra.get("warnings") == [warning]


def test_discography_sync_propagates_provider_blocked_from_artist_match(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _, job = _new_sync(db, "Blocked Match Artist")
    db.commit()

    class BlockedMatchSource(FakeSourceProvider):
        def match_artist_name(self, name: str, mbid: str | None = None) -> ArtistNameMatch:
            del name, mbid
            raise ProviderBlocked("tidal", utcnow() + timedelta(hours=1))

    source = BlockedMatchSource(albums=[])
    monkeypatch.setattr(monitor, "source_for", lambda db_arg, settings_arg: source)
    with pytest.raises(ProviderBlocked):
        monitor.handle(db, job, settings)
