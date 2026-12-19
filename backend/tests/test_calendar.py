"""Tests for release calendar scheduling, sources, iCal and singles (M2)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.calendar import ical, polling, singles, sources
from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.db.music import Album, Artist, ProviderState, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.providers.listenbrainz import (
    FakeListenBrainzProvider,
    ListenBrainzClient,
)
from musicbuddy.providers.musicbrainz import FakeMusicBrainzProvider
from musicbuddy.providers.tidal import FakeSourceProvider


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("now", "first_check", "expected"),
    [
        (
            datetime(2026, 5, 1, tzinfo=UTC),
            None,
            (datetime(2026, 5, 9, tzinfo=UTC), None),
        ),
        (
            datetime(2026, 5, 9, tzinfo=UTC),
            datetime(2026, 5, 9, tzinfo=UTC),
            (datetime(2026, 5, 9, 6, tzinfo=UTC), None),
        ),
        (
            datetime(2026, 5, 22, 23, tzinfo=UTC),
            datetime(2026, 5, 9, tzinfo=UTC),
            (datetime(2026, 5, 23, 5, tzinfo=UTC), None),
        ),
        (
            datetime(2026, 5, 23, tzinfo=UTC),
            datetime(2026, 5, 9, tzinfo=UTC),
            (datetime(2026, 5, 24, tzinfo=UTC), None),
        ),
        (
            datetime(2026, 6, 8, tzinfo=UTC),
            datetime(2026, 5, 9, tzinfo=UTC),
            (datetime(2026, 6, 9, tzinfo=UTC), None),
        ),
        (
            datetime(2026, 7, 8, tzinfo=UTC),
            datetime(2026, 5, 9, tzinfo=UTC),
            (None, "not_on_tidal"),
        ),
        (
            datetime(2026, 5, 9, tzinfo=UTC),
            None,
            (datetime(2026, 5, 9, tzinfo=UTC), None),
        ),
        (
            datetime(2026, 5, 12, 17, tzinfo=UTC),
            None,
            (datetime(2026, 5, 12, 17, tzinfo=UTC), None),
        ),
        (
            datetime(2026, 5, 23, tzinfo=UTC),
            datetime(2026, 5, 20, tzinfo=UTC),
            (datetime(2026, 5, 24, tzinfo=UTC), None),
        ),
    ],
)
def test_next_check_schedule_table(
    now: datetime,
    first_check: datetime | None,
    expected: tuple[datetime | None, str | None],
) -> None:
    release_date = date(2026, 5, 10)
    assert polling.next_check(release_date, now, first_check) == expected


def test_policy_filters() -> None:
    created = datetime(2026, 1, 1, tzinfo=UTC)

    def artist(**kwargs: Any) -> Artist:
        values: dict[str, Any] = {
            "name": "Policy Artist",
            "created_at": created,
            "release_types": ["album", "ep", "single"],
            "extra": {},
        }
        values.update(kwargs)
        return Artist(**values)

    albums = artist(policy="albums")
    assert sources.release_allowed(albums, "album", date(2026, 1, 1))
    assert not sources.release_allowed(albums, "ep", date(2026, 1, 1))
    assert not sources.release_allowed(albums, "single", date(2026, 1, 1))

    albums_eps = artist(policy="albums_eps")
    assert sources.release_allowed(albums_eps, "album", date(2026, 1, 1))
    assert sources.release_allowed(albums_eps, "ep", date(2026, 1, 1))
    assert not sources.release_allowed(albums_eps, "single", date(2026, 1, 1))

    future = artist(
        policy="future",
        release_types=["single", "album"],
        extra={"monitored_at": "2026-03-01"},
    )
    assert sources.release_allowed(future, "single", date(2026, 3, 1))
    assert not sources.release_allowed(future, "single", date(2026, 2, 28))
    assert not sources.release_allowed(future, "ep", date(2026, 3, 2))
    assert not sources.release_allowed(future, "album", None)

    all_types = artist(policy="all", release_types=["ep"])
    assert sources.release_allowed(all_types, "ep", date(2020, 1, 1))
    assert not sources.release_allowed(all_types, "album", date(2020, 1, 1))


def test_collect_releases_merges_sources_and_filters(
    db: Session, settings_factory: Any
) -> None:
    artist = Artist(
        name="Merge Artist",
        mbid="mbid-merge",
        tidal_id="1001",
        monitored=True,
        policy="all",
        release_types=["album", "single"],
        extra={},
    )
    db.add(artist)
    db.commit()
    settings = settings_factory()
    mb = FakeMusicBrainzProvider(
        release_groups_by_artist={
            "mbid-merge": [
                {
                    "id": "rg-shared",
                    "title": "Shared Album",
                    "primary-type": "Album",
                    "secondary-types": [],
                    "first-release-date": "2026-06-01",
                },
                {
                    "id": "rg-old",
                    "title": "Old Album",
                    "primary-type": "Album",
                    "secondary-types": [],
                    "first-release-date": "2020-01-01",
                },
            ]
        }
    )
    tidal = FakeSourceProvider(
        albums=[
            {
                "id": "9001",
                "title": "Shared Album",
                "artist": "Merge Artist",
                "artist_id": "1001",
                "cover": None,
                "date": "2026-06-01",
                "kind": "album",
                "year": 2026,
                "barcode": None,
                "explicit": False,
                "quality": "LOSSLESS",
                "immersive": False,
                "deluxe": False,
                "tracks": [],
            },
            {
                "id": "9002",
                "title": "TIDAL Single",
                "artist": "Merge Artist",
                "artist_id": "1001",
                "cover": None,
                "date": "2026-06-02",
                "kind": "single",
                "year": 2026,
                "barcode": None,
                "explicit": False,
                "quality": "LOSSLESS",
                "immersive": False,
                "deluxe": False,
                "tracks": [],
            },
        ]
    )
    lb = FakeListenBrainzProvider(
        {
            "mbid-merge": [
                {
                    "mbid": "rg-shared",
                    "title": "Shared Album",
                    "release_date": "2026-06-01",
                    "kind": "album",
                },
                {
                    "title": "ListenBrainz Single",
                    "release_date": "2026-06-03",
                    "kind": "single",
                },
            ]
        }
    )
    collected = sources.collect_releases(
        db,
        artist,
        settings,
        tidal_source=tidal,
        musicbrainz_provider=mb,
        listenbrainz_provider=lb,
        now=datetime(2026, 5, 1, tzinfo=UTC),
    )
    titles = [item["title"] for item in collected]
    assert sorted(titles) == ["ListenBrainz Single", "Shared Album", "TIDAL Single"]
    shared = next(item for item in collected if item["title"] == "Shared Album")
    assert shared["mbid"] == "rg-shared"
    assert shared["tidal_id"] == "9001"
    assert shared["release_date"] == date(2026, 6, 1)


def test_ical_render_escapes_folds_and_uses_stable_uids() -> None:
    long_title = "A very long release title " * 8
    output = ical.render(
        [
            {
                "id": 17,
                "title": "Live, Now; Later\\Next\nLine",
                "artist": "A, B; C\\D",
                "kind": "album",
                "date": date(2026, 5, 10),
            },
            {
                "id": "abc",
                "title": long_title,
                "artist": "Long Artist",
                "kind": "single",
                "date": "2026-05-11",
            },
        ],
        calendar_name="My, Calendar",
    )
    assert output.endswith("\r\n")
    assert "BEGIN:VCALENDAR\r\n" in output
    assert "X-WR-CALNAME:My\\, Calendar\r\n" in output
    assert "UID:release-17@musicbuddy\r\n" in output
    assert "UID:release-abc@musicbuddy\r\n" in output
    assert "DTSTART;VALUE=DATE:20260510\r\n" in output
    assert "DTEND;VALUE=DATE:20260511\r\n" in output
    assert "SUMMARY:A\\, B\\; C\\\\D - Live\\, Now\\; Later\\\\Next\\nLine\r\n" in output

    physical = output.split("\r\n")
    assert physical[-1] == ""
    lines = physical[:-1]
    for line in lines:
        assert len(line.encode("utf-8")) <= 75

    unfolded = lines[0]
    for line in lines[1:]:
        if line.startswith(" "):
            unfolded += line[1:]
        else:
            unfolded += "\r\n" + line
    assert f"SUMMARY:Long Artist - {long_title}\r\n" in unfolded


def test_singles_keep_both_policy_is_read_from_app_settings(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    settings_store.update(db, {"singles_policy": "keep_both"})
    artist = Artist(name="Keep Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single_album = Album(
        artist_id=artist.id,
        title="Kept Single",
        kind="single",
        status="owned",
        extra={},
    )
    db.add(single_album)
    db.flush()
    folder = library / "Keep Artist" / "Kept Single"
    folder.mkdir(parents=True)
    (folder / "Song.flac").write_bytes(b"audio")
    db.add(
        Track(
            album_id=single_album.id,
            title="Song",
            path="Keep Artist/Kept Single/Song.flac",
            isrc="USBBB2600001",
            confidence=1.0,
            extra={},
        )
    )
    album = Album(
        artist_id=artist.id,
        title="Album",
        kind="album",
        status="owned",
        extra={},
    )
    db.add(album)
    db.flush()
    db.add(
        Track(
            album_id=album.id,
            title="Song",
            path="Keep Artist/Album/Song.flac",
            isrc="USBBB2600001",
            confidence=1.0,
            extra={},
        )
    )
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()
    assert single_album.status == "owned"
    assert (folder / "Song.flac").exists()
    rows = db.scalars(select(Track).where(Track.album_id == single_album.id)).all()
    assert len(rows) == 1
    assert not (library / ".recycle").exists()


def test_listenbrainz_client_batches_all_rows_and_filters_when_asked() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "releases": [
                    {
                        "release_group_mbid": "rg-one",
                        "release_name": "One",
                        "artist_mbids": ["mbid-one"],
                        "release_date": "2026-06-01",
                    },
                    {
                        "release_group_mbid": "rg-two",
                        "release_name": "Two",
                        "artist_mbids": ["mbid-two"],
                        "release_date": "2026-06-02",
                    },
                ]
            },
        )

    client = ListenBrainzClient(
        client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    try:
        all_rows = client.fresh_releases()
        assert [row["title"] for row in all_rows] == ["One", "Two"]
        assert len(requests) == 1
        filtered = client.fresh_releases("mbid-two")
        assert [row["title"] for row in filtered] == ["Two"]
        assert len(requests) == 2
    finally:
        client.close()


def test_listenbrainz_client_honors_rate_limit_headers_and_skips_when_blocked(
    db: Session,
) -> None:
    clock = {"now": datetime(2026, 6, 1, 12, 0, tzinfo=UTC)}
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "120"},
            json={
                "releases": [
                    {
                        "release_group_mbid": "rg-limit",
                        "release_name": "Limited",
                        "artist_mbids": ["mbid-limit"],
                        "release_date": "2026-06-02",
                    }
                ]
            },
        )

    client = ListenBrainzClient(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        db=db,
        now=lambda: clock["now"],
    )
    try:
        first = client.fresh_releases()
        assert [row["title"] for row in first] == ["Limited"]
        assert len(requests) == 1
        state = db.get(ProviderState, "listenbrainz")
        assert state is not None
        assert state.backoff_until == datetime(2026, 6, 1, 12, 2, tzinfo=UTC)

        clock["now"] = datetime(2026, 6, 1, 12, 1, tzinfo=UTC)
        assert client.fresh_releases() == []
        assert len(requests) == 1

        clock["now"] = datetime(2026, 6, 1, 12, 2, 1, tzinfo=UTC)
        assert [row["title"] for row in client.fresh_releases()] == ["Limited"]
        assert len(requests) == 2
    finally:
        client.close()


def test_collect_releases_propagates_provider_blocked() -> None:
    artist = Artist(
        name="Blocked Artist",
        tidal_id="1001",
        monitored=True,
        policy="all",
        release_types=["album", "single"],
        extra={},
    )
    blocked_until = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

    class BlockedTidal(FakeSourceProvider):
        def discography(self, artist_id: str) -> list[dict[str, Any]]:
            raise ProviderBlocked("tidal", blocked_until)

    with pytest.raises(ProviderBlocked):
        sources.collect_releases(
            None,  # type: ignore[arg-type]
            artist,
            None,  # type: ignore[arg-type]
            tidal_source=BlockedTidal(albums=[]),
            now=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
        )
