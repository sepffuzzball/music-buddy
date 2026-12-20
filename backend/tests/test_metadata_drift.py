"""Metadata verification and drift auto-fix tests (META-01..03)."""

from __future__ import annotations

import base64
import errno
import stat
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command as alembic_command
from mutagen.flac import FLAC, Picture
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.db.music import Album, Artist, Job, ReviewItem, Track
from musicbuddy.db.session import (
    alembic_config,
    create_engine_from_url,
    current_revision,
    make_session_factory,
)
from musicbuddy.jobs import control, metadata, scheduler
from musicbuddy.pipeline.audio import patch_flac_tags
from musicbuddy.providers.musicbrainz import (
    FakeMusicBrainzProvider,
    MusicBrainzProviderError,
)
from musicbuddy.providers.tidal.fake import FakeSourceProvider

TINY_FLAC = base64.b64decode(
    "ZkxhQwAAACISABIAAAAQAAAQCsRC8AAACJ3qd1mm6BHm3yxYfVK3laE2hAAALg0AAABMYXZmNjIu"
    "MTIuMTAyAQAAABUAAABlbmNvZGVyPUxhdmY2Mi4xMi4xMDL/+HkYAAiccwAAAAAAAAUn"
)
COVER_BYTES = b"\xff\xd8\xffcover"


@pytest.fixture(autouse=True)
def _clean_tables(database_url: str) -> Iterator[None]:
    import psycopg

    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "TRUNCATE TABLE review_items, tracks, albums, artists, jobs, "
            "app_settings RESTART IDENTITY CASCADE"
        )
    yield


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def write_flac(
    path: Path,
    tags: dict[str, Any],
    *,
    pictures: list[tuple[int, bytes]] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_FLAC)
    audio = FLAC(str(path))
    audio.clear()
    for key, value in tags.items():
        if isinstance(value, (list, tuple)):
            audio[key] = [str(item) for item in value]
        else:
            audio[key] = str(value)
    for picture_type, data in pictures or []:
        picture = Picture()
        picture.type = picture_type
        picture.mime = "image/jpeg"
        picture.data = data
        audio.add_picture(picture)
    audio.save()


def make_album(
    db: Session,
    *,
    title: str = "Album",
    mbid: str | None = "rel-1",
    tidal_id: str | None = "2001",
    extra: dict[str, Any] | None = None,
) -> tuple[Artist, Album]:
    artist = Artist(name="Artist", extra={})
    db.add(artist)
    db.flush()
    album = Album(
        artist_id=artist.id,
        title=title,
        mbid=mbid,
        tidal_id=tidal_id,
        kind="album",
        status="owned",
        cover=None,
        extra=dict(extra or {}),
    )
    db.add(album)
    db.flush()
    return artist, album


def make_track(
    db: Session,
    album: Album,
    *,
    title: str = "Track",
    path_text: str = "Artist/Album/01 - Track.flac",
    mbid: str | None = "old-mbid",
    isrc: str | None = "USAAA2400001",
    extra: dict[str, Any] | None = None,
) -> Track:
    track = Track(
        album_id=album.id,
        title=title,
        path=path_text,
        isrc=isrc,
        mbid=mbid,
        confidence=1.0,
        extra=dict(extra or {"disc_number": 1, "track_number": 1}),
    )
    db.add(track)
    db.flush()
    return track


def make_job(db: Session) -> Job:
    job = Job(
        kind="metadata_verify",
        status="running",
        claim_token="metadata-token",
        payload={},
        extra={},
        progress=0,
    )
    db.add(job)
    db.commit()
    return job


def tidal_album(
    *, explicit: bool = True, cover: str | None = "https://resources.tidal.com/cover.jpg"
) -> dict[str, Any]:
    return {
        "id": "2001",
        "title": "Album",
        "artist": "Artist",
        "artist_id": "1001",
        "cover": cover,
        "date": "2024-01-01",
        "kind": "album",
        "year": 2024,
        "barcode": "0123456789012",
        "explicit": explicit,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "track_count": 1,
        "tracks": [
            {
                "id": "3001",
                "title": "New Title",
                "artist": "Artist",
                "artists": ["Artist"],
                "disc": 1,
                "discs": 1,
                "track": 1,
                "isrc": "USAAA2400001",
            }
        ],
    }


def mb_release(
    *,
    title: str = "New Title",
    track_number: int = 1,
    disc: int = 1,
    mbid: str = "rec-1",
) -> dict[str, Any]:
    return mb_release_media([mb_media(disc, [mb_track(track_number, title, mbid)])])


def mb_track(
    position: int,
    title: str,
    mbid: str,
    *,
    number: int | None = None,
    isrc: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "position": position,
        "number": str(number if number is not None else position),
        "title": title,
        "mbid": mbid,
        "length": 180.0,
    }
    if isrc is not None:
        item["isrc"] = isrc
    return item


def mb_media(position: int, tracks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"position": position, "tracks": tracks}


def mb_release_media(media: list[dict[str, Any]]) -> dict[str, Any]:
    return {"id": "rel-1", "title": "Album", "media": media}


def test_metadata_verify_autofixes_ids_explicit_artwork_and_reviews_titles(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db,
        extra={"explicit": False, "quality": "LOSSLESS"},
    )
    track = make_track(db, album, title="Old Title", path_text="Artist/Album/01 - Old.flac")
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Old Title",
            "ALBUM": "Album",
            "ALBUMARTIST": "Artist",
            "ARTIST": "Artist",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "EXPLICIT": "0",
            "MUSICBRAINZ_ALBUMID": "wrong-album",
            "MUSICBRAINZ_TRACKID": "wrong-mbid",
            "MUSICBRAINZ_RECORDINGID": "wrong-mbid",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(releases_by_mbid={"rel-1": mb_release()})
    fake_tidal = FakeSourceProvider(albums=[tidal_album()])
    monkeypatch.setattr(metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb)
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: fake_tidal)
    monkeypatch.setattr(
        metadata,
        "fetch_tidal_artwork",
        lambda db_arg, settings_arg, url, *, max_bytes: COVER_BYTES,
    )

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(album)
    db.refresh(track)
    assert album.verified_at is not None
    assert album.cover == "https://resources.tidal.com/cover.jpg"
    assert album.extra["explicit"] is True
    assert track.mbid == "rec-1"
    assert track.title == "Old Title"

    audio = FLAC(str(file_path))
    assert audio["MUSICBRAINZ_ALBUMID"] == ["rel-1"]
    assert audio["MUSICBRAINZ_TRACKID"] == ["rec-1"]
    assert audio["MUSICBRAINZ_RECORDINGID"] == ["rec-1"]
    assert audio["EXPLICIT"] == ["1"]
    assert audio["TITLE"] == ["Old Title"]
    assert audio.pictures
    assert audio.pictures[0].data == COVER_BYTES
    assert (file_path.parent / "cover.jpg").read_bytes() == COVER_BYTES

    items = list(db.scalars(select(ReviewItem).order_by(ReviewItem.id)).all())
    assert len(items) == 1
    item = items[0]
    assert item.kind == "drift"
    assert item.status == "open"
    assert item.album_id == album.id
    assert item.track_id == track.id
    assert item.field == "title"
    assert item.current == "Old Title"
    assert item.proposed == "New Title"
    assert item.source == "musicbrainz"
    assert item.dedupe_key == f"drift:{album.id}:{track.id}:title"
    assert fake_mb.release_lookup_calls == ["rel-1"]

    # A second run keeps the open review item deduplicated.
    job2 = make_job(db)
    metadata.handle(db, job2, settings)
    assert db.scalar(select(func.count(ReviewItem.id))) == 1


def test_metadata_verify_autofixes_titles_and_track_numbers_when_configured(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": ["ids", "titles", "track_numbers"],
            }
        },
        app_key=settings.app_key,
    )
    _artist, album = make_album(db)
    track = make_track(
        db,
        album,
        title="Old Title",
        path_text="Artist/Album/01 - Old.flac",
        extra={"disc_number": 1, "track_number": 1},
    )
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Old Title",
            "ALBUM": "Album",
            "ALBUMARTIST": "Artist",
            "ARTIST": "Artist",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="New Title", track_number=2)}
    )
    monkeypatch.setattr(metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb)
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(track)
    assert track.title == "New Title"
    assert track.extra["track_number"] == 2
    assert track.extra["disc_number"] == 1
    audio = FLAC(str(file_path))
    assert audio["TITLE"] == ["New Title"]
    assert audio["TRACKNUMBER"] == ["2"]
    items = list(db.scalars(select(ReviewItem)).all())
    assert [(item.field, item.source) for item in items] == [
        ("artwork", "coverartarchive")
    ]


def test_metadata_verify_nightly_fraction_orders_null_then_oldest(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(library_path=str(tmp_path / "library"))
    settings_store.update(
        db,
        {"metadata": {"nights": 2}},
        app_key=settings.app_key,
    )
    albums: list[Album] = []
    for index in range(5):
        _artist, album = make_album(
            db,
            title=f"Album {index}",
            mbid=None,
            tidal_id=None,
            extra={},
        )
        make_track(
            db,
            album,
            title=f"Track {index}",
            path_text=f"Artist/Album {index}/01 - Track.flac",
            mbid=None,
            isrc=None,
            extra={"disc_number": 1, "track_number": 1},
        )
        write_flac(
            tmp_path / "library" / "Artist" / f"Album {index}" / "01 - Track.flac",
            {
                "TITLE": f"Track {index}",
                "TRACKNUMBER": "1",
                "DISCNUMBER": "1",
            },
        )
        albums.append(album)
    old_times = [
        None,
        None,
        datetime(2020, 1, 1, tzinfo=UTC),
        datetime(2021, 1, 1, tzinfo=UTC),
        datetime(2022, 1, 1, tzinfo=UTC),
    ]
    for album, stamp in zip(albums, old_times, strict=True):
        album.verified_at = stamp
    db.commit()

    monkeypatch.setattr(metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: None)
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    for album in albums:
        db.refresh(album)
    # ceil(5 / 2) == 3: both NULL albums plus the oldest timestamped album.
    assert albums[0].verified_at is not None
    assert albums[1].verified_at is not None
    assert albums[2].verified_at is not None
    assert albums[2].verified_at != datetime(2020, 1, 1, tzinfo=UTC)
    assert albums[3].verified_at == datetime(2021, 1, 1, tzinfo=UTC)
    assert albums[4].verified_at == datetime(2022, 1, 1, tzinfo=UTC)
    assert albums[0].verify_attempted_at is not None
    assert albums[1].verify_attempted_at is not None
    assert albums[2].verify_attempted_at is not None
    assert albums[3].verify_attempted_at is None
    assert albums[4].verify_attempted_at is None


def test_metadata_verify_provider_blocked_propagates_and_defers(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(db, {"metadata": {"nights": 1}}, app_key=settings.app_key)
    _artist, album = make_album(db, extra={})
    track = make_track(db, album, title="Track")
    write_flac(
        tmp_path / "library" / track.path,
        {"TITLE": "Track", "TRACKNUMBER": "1", "DISCNUMBER": "1"},
    )
    db.commit()

    until = datetime.now(UTC) + timedelta(minutes=10)

    class BlockedSource:
        def album(self, album_id: str) -> dict[str, Any]:
            del album_id
            raise ProviderBlocked("tidal", until)

    monkeypatch.setattr(metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: None)
    monkeypatch.setattr(
        metadata,
        "source_for",
        lambda db_arg, settings_arg: BlockedSource(),
    )

    with pytest.raises(ProviderBlocked):
        metadata.handle(db, make_job(db), settings)

    db.rollback()
    db.refresh(album)
    # The attempt was committed before provider work, but only verified_at is
    # withheld when the provider blocks the job.
    assert album.verify_attempted_at is not None
    assert album.verified_at is None


def test_metadata_verify_does_not_rewrite_files_outside_library(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    outside = tmp_path / "outside.flac"
    write_flac(
        outside,
        {
            "TITLE": "Old Title",
            "ALBUM": "Album",
            "ALBUMARTIST": "Artist",
            "ARTIST": "Artist",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids", "titles"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, extra={})
    outside_track = make_track(
        db,
        album,
        title="Old Title",
        path_text="../outside.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    inside_track = make_track(
        db,
        album,
        title="Old Inside",
        path_text="Artist/Album/02 - Inside.flac",
        mbid="rec-2",
        extra={"disc_number": 1, "track_number": 2},
    )
    write_flac(
        library / inside_track.path,
        {
            "TITLE": "Old Inside",
            "TRACKNUMBER": "2",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-2",
            "MUSICBRAINZ_RECORDINGID": "rec-2",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release_media(
                [
                    mb_media(
                        1,
                        [
                            mb_track(1, "New Title", "rec-1"),
                            mb_track(2, "Inside New", "rec-2"),
                        ],
                    )
                ]
            )
        }
    )
    monkeypatch.setattr(metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb)
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    assert FLAC(str(outside))["TITLE"] == ["Old Title"]
    assert FLAC(str(library / inside_track.path))["TITLE"] == ["Inside New"]
    db.refresh(outside_track)
    db.refresh(inside_track)
    assert outside_track.title == "New Title"
    assert inside_track.title == "Inside New"


def test_scheduler_enqueues_metadata_and_quality_scans(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory()
    settings_store.update(
        db,
        {
            "schedules": {
                "metadata_verify": "0 4 * * *",
                "quality_scan": "0 5 * * 0",
            }
        },
        app_key=settings.app_key,
    )
    init_now = datetime(2026, 1, 4, 3, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init_now) == []
    assert db.scalars(select(Job)).all() == []

    fired = scheduler.tick(db, settings, datetime(2026, 1, 4, 5, 0, tzinfo=UTC))
    assert fired == ["metadata_verify", "quality_scan"]
    jobs = list(db.scalars(select(Job).order_by(Job.kind)).all())
    assert [job.kind for job in jobs] == [
        "duplicate_scan",
        "metadata_verify",
        "quality_scan",
    ]
    for job in jobs:
        assert job.priority == 40
        assert job.user_id is None
        assert job.payload == {}
        assert job.status == "queued"


def test_patch_flac_tags_preserves_comments_and_other_pictures(tmp_path: Path) -> None:
    path = tmp_path / "track.flac"
    write_flac(
        path,
        {
            "TITLE": "Old",
            "REPLAYGAIN_TRACK_GAIN": "-5.2 dB",
            "CUSTOM_FIELD": "keep me",
            "MUSICBRAINZ_TRACKID": "old-id",
        },
        pictures=[(3, b"old-front"), (4, b"back-cover")],
    )

    patch_flac_tags(
        path,
        {
            "TITLE": ["New"],
            "MUSICBRAINZ_TRACKID": ["new-id"],
            "MUSICBRAINZ_RECORDINGID": ["new-id"],
        },
        picture=b"new-front",
    )

    audio = FLAC(str(path))
    assert audio["TITLE"] == ["New"]
    assert audio["MUSICBRAINZ_TRACKID"] == ["new-id"]
    assert audio["MUSICBRAINZ_RECORDINGID"] == ["new-id"]
    assert audio["REPLAYGAIN_TRACK_GAIN"] == ["-5.2 dB"]
    assert audio["CUSTOM_FIELD"] == ["keep me"]
    pictures = {picture.type: bytes(picture.data) for picture in audio.pictures}
    assert pictures == {3: b"new-front", 4: b"back-cover"}

    patch_flac_tags(path, {}, remove_tags=["custom_field"])
    updated = FLAC(str(path))
    assert "CUSTOM_FIELD" not in updated
    assert updated["REPLAYGAIN_TRACK_GAIN"] == ["-5.2 dB"]


def test_metadata_ids_autofix_preserves_comments_and_pictures(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    track = make_track(
        db,
        album,
        title="Old Title",
        path_text="Artist/Album/01 - Old.flac",
        mbid="old-mbid",
    )
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Old Title",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "REPLAYGAIN_TRACK_GAIN": "-5 dB",
            "CUSTOM_FIELD": "keep",
            "MUSICBRAINZ_ALBUMID": "wrong-album",
            "MUSICBRAINZ_TRACKID": "wrong-mbid",
            "MUSICBRAINZ_RECORDINGID": "wrong-mbid",
        },
        pictures=[(3, b"front"), (4, b"back")],
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Old Title", mbid="rec-1")}
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(track)
    assert track.mbid == "rec-1"
    audio = FLAC(str(file_path))
    assert audio["TITLE"] == ["Old Title"]
    assert audio["MUSICBRAINZ_ALBUMID"] == ["rel-1"]
    assert audio["MUSICBRAINZ_TRACKID"] == ["rec-1"]
    assert audio["MUSICBRAINZ_RECORDINGID"] == ["rec-1"]
    assert audio["REPLAYGAIN_TRACK_GAIN"] == ["-5 dB"]
    assert audio["CUSTOM_FIELD"] == ["keep"]
    pictures = {picture.type: bytes(picture.data) for picture in audio.pictures}
    assert pictures == {3: b"front", 4: b"back"}


def test_metadata_explicit_autofix_preserves_comments_and_pictures(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["explicit"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db, mbid=None, tidal_id="2001", extra={"explicit": False}
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid=None,
        isrc=None,
    )
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "EXPLICIT": "0",
            "REPLAYGAIN_TRACK_GAIN": "-6 dB",
            "CUSTOM_FIELD": "keep",
        },
        pictures=[(3, b"front"), (4, b"back")],
    )
    db.commit()

    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=True)])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: None
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )

    metadata.handle(db, make_job(db), settings)

    db.refresh(album)
    db.refresh(track)
    assert album.extra["explicit"] is True
    assert track.extra["explicit"] is True
    audio = FLAC(str(file_path))
    assert audio["EXPLICIT"] == ["1"]
    assert audio["REPLAYGAIN_TRACK_GAIN"] == ["-6 dB"]
    assert audio["CUSTOM_FIELD"] == ["keep"]
    pictures = {picture.type: bytes(picture.data) for picture in audio.pictures}
    assert pictures == {3: b"front", 4: b"back"}


def test_metadata_claim_loss_during_provider_prevents_writes(
    db: Session,
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids", "titles"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    track = make_track(
        db,
        album,
        title="Old Title",
        path_text="Artist/Album/01 - Old.flac",
        mbid="old-mbid",
    )
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Old Title",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "old-mbid",
            "MUSICBRAINZ_RECORDINGID": "old-mbid",
        },
    )
    job = make_job(db)
    job_id = int(job.id)
    track_id = int(track.id)
    album_id = int(album.id)

    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)

        class StealingProvider:
            def release(self, mbid: str) -> dict[str, Any] | None:
                del mbid
                with factory() as other:
                    row = other.get(Job, job_id)
                    assert row is not None
                    row.claim_token = "stolen-token"
                    other.commit()
                return mb_release(title="New Title")

        monkeypatch.setattr(
            metadata,
            "musicbrainz_provider_for",
            lambda db_arg, settings_arg: StealingProvider(),
        )
        monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

        with pytest.raises(control.JobStopped):
            metadata.handle(db, job, settings)
    finally:
        engine.dispose()

    audio = FLAC(str(file_path))
    assert audio["TITLE"] == ["Old Title"]
    assert audio["MUSICBRAINZ_TRACKID"] == ["old-mbid"]
    assert db.scalar(select(Track.mbid).where(Track.id == track_id)) == "old-mbid"
    album_row = db.get(Album, album_id)
    assert album_row is not None
    assert album_row.verified_at is None
    assert (
        db.scalar(select(Job.claim_token).where(Job.id == job_id))
        == "stolen-token"
    )
    assert db.scalar(select(func.count(ReviewItem.id))) == 0


def test_metadata_track_mapping_missing_and_unmatched(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids", "titles", "track_numbers"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    matched = make_track(
        db,
        album,
        title="Old One",
        path_text="Artist/Album/01 - Old One.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    orphan = make_track(
        db,
        album,
        title="Orphan",
        path_text="Artist/Album/02 - Orphan.flac",
        mbid="orphan",
        isrc=None,
        extra={"disc_number": 1, "track_number": 2},
    )
    write_flac(
        library / matched.path,
        {
            "TITLE": "Old One",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    write_flac(
        library / orphan.path,
        {
            "TITLE": "Orphan",
            "TRACKNUMBER": "2",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "orphan",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release_media(
                [mb_media(1, [mb_track(1, "New One", "rec-1")])]
            )
        }
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(matched)
    db.refresh(orphan)
    assert matched.title == "New One"
    assert FLAC(str(library / matched.path))["TITLE"] == ["New One"]
    assert orphan.title == "Orphan"
    assert FLAC(str(library / orphan.path))["TITLE"] == ["Orphan"]
    items = {
        (item.field, item.track_id): item
        for item in db.scalars(select(ReviewItem)).all()
    }
    count_item = items[("track_count", None)]
    assert count_item.current == 2
    assert count_item.proposed == 1
    mapping_item = items[("track_mapping", int(orphan.id))]
    assert mapping_item.current == "Orphan"
    assert mapping_item.proposed == "No matching MusicBrainz recording"


def test_metadata_missing_local_track_reports_count(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["titles"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    track = make_track(
        db,
        album,
        title="Old One",
        path_text="Artist/Album/01 - Old One.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Old One",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release_media(
                [
                    mb_media(
                        1,
                        [
                            mb_track(1, "New One", "rec-1"),
                            mb_track(2, "Second", "rec-2"),
                        ],
                    )
                ]
            )
        }
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(track)
    assert track.title == "New One"
    items = list(db.scalars(select(ReviewItem)).all())
    count_item = next(item for item in items if item.field == "track_count")
    assert count_item.current == 1
    assert count_item.proposed == 2
    assert all(item.field != "track_mapping" for item in items)


def test_metadata_track_mapping_reordered_by_mbid(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids", "titles", "track_numbers"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    first = make_track(
        db,
        album,
        title="Song Two",
        path_text="Artist/Album/01 - Song Two.flac",
        mbid="rec-2",
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    second = make_track(
        db,
        album,
        title="Song One",
        path_text="Artist/Album/02 - Song One.flac",
        mbid="rec-1",
        isrc=None,
        extra={"disc_number": 1, "track_number": 2},
    )
    write_flac(
        library / first.path,
        {
            "TITLE": "Song Two",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-2",
            "MUSICBRAINZ_RECORDINGID": "rec-2",
        },
    )
    write_flac(
        library / second.path,
        {
            "TITLE": "Song One",
            "TRACKNUMBER": "2",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release_media(
                [
                    mb_media(
                        1,
                        [
                            mb_track(1, "Song One", "rec-1"),
                            mb_track(2, "Song Two", "rec-2"),
                        ],
                    )
                ]
            )
        }
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(first)
    db.refresh(second)
    assert first.title == "Song Two"
    assert second.title == "Song One"
    assert first.extra["track_number"] == 2
    assert second.extra["track_number"] == 1
    assert FLAC(str(library / first.path))["TRACKNUMBER"] == ["2"]
    assert FLAC(str(library / second.path))["TRACKNUMBER"] == ["1"]
    items = list(db.scalars(select(ReviewItem)).all())
    assert all(item.field != "track_mapping" for item in items)


def test_metadata_track_mapping_multidisc_position_layout(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["titles", "track_numbers"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    first = make_track(
        db,
        album,
        title="Old Disc One",
        path_text="Artist/Album/Disc 1/01 - Old.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    second = make_track(
        db,
        album,
        title="Old Disc Two",
        path_text="Artist/Album/Disc 2/01 - Old.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 2, "track_number": 1},
    )
    write_flac(
        library / first.path,
        {
            "TITLE": "Old Disc One",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
        },
    )
    write_flac(
        library / second.path,
        {
            "TITLE": "Old Disc Two",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "2",
            "MUSICBRAINZ_ALBUMID": "rel-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release_media(
                [
                    mb_media(1, [mb_track(1, "Disc One", "rec-d1")]),
                    mb_media(2, [mb_track(1, "Disc Two", "rec-d2")]),
                ]
            )
        }
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(first)
    db.refresh(second)
    assert first.title == "Disc One"
    assert second.title == "Disc Two"
    assert FLAC(str(library / first.path))["TITLE"] == ["Disc One"]
    assert FLAC(str(library / second.path))["TITLE"] == ["Disc Two"]
    items = list(db.scalars(select(ReviewItem)).all())
    assert all(item.field != "track_mapping" for item in items)


def test_metadata_track_mapping_multidisc_layout_mismatch_is_unmatched(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["titles"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    first = make_track(
        db,
        album,
        title="Old A",
        path_text="Artist/Album/01 - Old A.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    second = make_track(
        db,
        album,
        title="Old B",
        path_text="Artist/Album/02 - Old B.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 1, "track_number": 2},
    )
    for track in (first, second):
        write_flac(
            library / track.path,
            {
                "TITLE": track.title,
                "TRACKNUMBER": str(track.extra["track_number"]),
                "DISCNUMBER": "1",
                "MUSICBRAINZ_ALBUMID": "rel-1",
            },
        )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release_media(
                [
                    mb_media(1, [mb_track(1, "Disc One", "rec-d1")]),
                    mb_media(2, [mb_track(1, "Disc Two", "rec-d2")]),
                ]
            )
        }
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(first)
    db.refresh(second)
    assert first.title == "Old A"
    assert second.title == "Old B"
    items = list(db.scalars(select(ReviewItem)).all())
    mapping_ids = {
        item.track_id
        for item in items
        if item.field == "track_mapping"
    }
    assert mapping_ids == {first.id, second.id}


def test_metadata_artwork_falls_back_to_next_source(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": ["artwork"],
                "authority": {"artwork": ["tidal", "coverartarchive"]},
            }
        },
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db, mbid="rel-1", tidal_id="2001", extra={"explicit": False}
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release(title="Track", mbid="rec-1")
        }
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])
    tidal_calls: list[str] = []
    fetch_calls: list[str] = []

    def failing_tidal(db_arg: Any, settings_arg: Any, url: str, *, max_bytes: int) -> bytes:
        del db_arg, settings_arg, max_bytes
        tidal_calls.append(url)
        raise RuntimeError("tidal artwork failed")

    def fake_fetch(url: str, **kwargs: Any) -> bytes:
        del kwargs
        fetch_calls.append(url)
        return COVER_BYTES

    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )
    monkeypatch.setattr(metadata, "fetch_tidal_artwork", failing_tidal)
    monkeypatch.setattr(metadata, "fetch_bytes", fake_fetch)

    metadata.handle(db, make_job(db), settings)

    expected_url = "https://coverartarchive.org/release/rel-1/front-500"
    db.refresh(album)
    assert tidal_calls == ["https://resources.tidal.com/cover.jpg"]
    assert fetch_calls == [expected_url]
    assert album.cover == expected_url
    assert album.extra["artwork_source"] == "coverartarchive"
    audio = FLAC(str(library / track.path))
    assert any(picture.data == COVER_BYTES for picture in audio.pictures)
    assert (library / "Artist" / "Album" / "cover.jpg").read_bytes() == COVER_BYTES



@pytest.mark.parametrize("has_cover_file", [True, False])
def test_metadata_verify_skips_fetch_and_keeps_local_art(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_cover_file: bool,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": ["artwork"],
                "authority": {"artwork": ["tidal", "coverartarchive"]},
            }
        },
        app_key=settings.app_key,
    )
    stale_art = {"source": "file", "name": "stale.jpg", "mtime": 1, "size": 2}
    _artist, album = make_album(
        db,
        mbid="rel-1",
        tidal_id="2001",
        extra={"explicit": False, "local_art": stale_art},
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    file_path = library / track.path
    tags = {
        "TITLE": "Track",
        "TRACKNUMBER": "1",
        "DISCNUMBER": "1",
        "MUSICBRAINZ_ALBUMID": "rel-1",
        "MUSICBRAINZ_TRACKID": "rec-1",
        "MUSICBRAINZ_RECORDINGID": "rec-1",
    }
    if has_cover_file:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(TINY_FLAC)
        write_flac(file_path, tags)
        cover = file_path.parent / "cover.jpg"
        cover.write_bytes(COVER_BYTES)
    else:
        write_flac(file_path, tags, pictures=[(3, COVER_BYTES)])
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )

    def unexpected_fetch(*args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("artwork fetched despite local art")

    monkeypatch.setattr(metadata, "fetch_tidal_artwork", unexpected_fetch)
    monkeypatch.setattr(metadata, "fetch_bytes", unexpected_fetch)

    metadata.handle(db, make_job(db), settings)

    db.refresh(album)
    assert album.cover is None
    local_art = album.extra["local_art"]
    if has_cover_file:
        assert local_art["source"] == "file"
        assert local_art["name"] == "cover.jpg"
        assert (file_path.parent / "cover.jpg").read_bytes() == COVER_BYTES
    else:
        assert local_art["source"] == "embedded"
        assert local_art["file"] == "Artist/Album/01 - Track.flac"
        assert not (file_path.parent / "cover.jpg").exists()

def test_metadata_verify_disc_local_cover_prevents_fetch(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": ["artwork"],
                "authority": {"artwork": ["tidal", "coverartarchive"]},
            }
        },
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db,
        mbid="rel-1",
        tidal_id="2001",
        extra={"explicit": False},
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/Disc 1/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    disc_cover = file_path.parent / "cover.jpg"
    disc_cover.write_bytes(COVER_BYTES)
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: fake_tidal)

    def unexpected_fetch(*args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("artwork fetched despite disc-local cover")

    monkeypatch.setattr(metadata, "fetch_tidal_artwork", unexpected_fetch)
    monkeypatch.setattr(metadata, "fetch_bytes", unexpected_fetch)

    metadata.handle(db, make_job(db), settings)

    db.refresh(album)
    assert album.cover is None
    assert disc_cover.read_bytes() == COVER_BYTES
    assert not (library / "Artist" / "Album" / "cover.jpg").exists()
    local_art = album.extra["local_art"]
    assert local_art["source"] == "file"
    assert local_art["name"] == "Disc 1/cover.jpg"


def test_metadata_verify_cover_appearing_during_install_is_not_overwritten(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": ["artwork"],
                "authority": {"artwork": ["tidal", "coverartarchive"]},
            }
        },
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db,
        mbid="rel-1",
        tidal_id="2001",
        extra={"explicit": False},
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: fake_tidal)
    monkeypatch.setattr(
        metadata,
        "fetch_tidal_artwork",
        lambda db_arg, settings_arg, url, *, max_bytes: COVER_BYTES,
    )
    existing_cover = b"\xff\xd8\xffexisting-cover"
    real_write = metadata._write_cover_file

    def racing_write(album_dir: Path, cover: bytes) -> bool:
        album_dir.mkdir(parents=True, exist_ok=True)
        (album_dir / "cover.jpg").write_bytes(existing_cover)
        return real_write(album_dir, cover)

    monkeypatch.setattr(metadata, "_write_cover_file", racing_write)

    metadata.handle(db, make_job(db), settings)

    db.refresh(album)
    cover_path = library / "Artist" / "Album" / "cover.jpg"
    assert cover_path.read_bytes() == existing_cover
    assert album.cover == "https://resources.tidal.com/cover.jpg"
    local_art = album.extra["local_art"]
    assert local_art["source"] == "file"
    assert local_art["name"] == "cover.jpg"
    assert local_art["size"] == len(existing_cover)


def test_write_cover_file_fallback_keeps_competing_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    album_dir = tmp_path / "album"
    album_dir.mkdir()
    destination = album_dir / "cover.jpg"
    existing_cover = b"\xff\xd8\xffexisting-cover"

    def racing_link(source: Path, target: Path) -> None:
        Path(target).write_bytes(existing_cover)
        raise OSError(errno.EPERM, "link unsupported")

    monkeypatch.setattr(metadata.os, "link", racing_link)

    metadata._write_cover_file(album_dir, COVER_BYTES)

    assert destination.read_bytes() == existing_cover
    assert not list(album_dir.glob(".*.tmp"))


def test_write_cover_file_modes_and_fallback_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link_dir = tmp_path / "link"
    link_dir.mkdir()
    metadata._write_cover_file(link_dir, COVER_BYTES)
    linked_cover = link_dir / "cover.jpg"
    assert linked_cover.read_bytes() == COVER_BYTES
    assert stat.S_IMODE(linked_cover.stat().st_mode) == 0o644

    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir()
    png_cover = b"\x89PNG\r\n\x1a\npng-cover"

    def unsupported_link(source: Path, target: Path) -> None:
        raise OSError(errno.EPERM, "link unsupported")

    monkeypatch.setattr(metadata.os, "link", unsupported_link)
    metadata._write_cover_file(fallback_dir, png_cover)
    fallback_cover = fallback_dir / "cover.png"
    assert fallback_cover.read_bytes() == png_cover
    assert stat.S_IMODE(fallback_cover.stat().st_mode) == 0o644


def test_write_cover_file_link_eexist_keeps_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    album_dir = tmp_path / "album"
    album_dir.mkdir()
    destination = album_dir / "cover.jpg"
    existing_cover = b"\xff\xd8\xffexisting-cover"
    destination.write_bytes(existing_cover)

    def eexist_link(source: Path, target: Path) -> None:
        raise FileExistsError(errno.EEXIST, "exists", str(target))

    def unexpected_rename(source: Path, target: Path) -> None:
        raise AssertionError("rename attempted after link EEXIST")

    monkeypatch.setattr(metadata.os, "link", eexist_link)
    monkeypatch.setattr(
        metadata.pipeline_audio, "rename_noreplace_strict", unexpected_rename
    )

    assert metadata._write_cover_file(album_dir, COVER_BYTES) is True
    assert destination.read_bytes() == existing_cover
    assert not list(album_dir.glob(".*.tmp"))


def test_write_cover_file_skips_when_link_and_noreplace_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    album_dir = tmp_path / "album"
    album_dir.mkdir()
    destination = album_dir / "cover.jpg"
    existing_cover = b"\xff\xd8\xffexisting-cover"
    destination.write_bytes(existing_cover)

    def unsupported_link(source: Path, target: Path) -> None:
        raise OSError(errno.EPERM, "link unsupported")

    def unsupported_rename(source: Path, target: Path) -> None:
        raise OSError(errno.ENOTSUP, "noreplace unsupported")

    monkeypatch.setattr(metadata.os, "link", unsupported_link)
    monkeypatch.setattr(
        metadata.pipeline_audio, "rename_noreplace_strict", unsupported_rename
    )

    assert metadata._write_cover_file(album_dir, COVER_BYTES) is False
    assert destination.read_bytes() == existing_cover
    assert not list(album_dir.glob(".*.tmp"))


def test_metadata_verify_cover_install_unsupported_warns_and_keeps_review_open(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": ["artwork"],
                "authority": {"artwork": ["tidal"]},
            }
        },
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db,
        mbid="rel-1",
        tidal_id="2001",
        extra={"explicit": False},
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )
    monkeypatch.setattr(
        metadata,
        "fetch_tidal_artwork",
        lambda db_arg, settings_arg, url, *, max_bytes: COVER_BYTES,
    )

    def unsupported_link(source: Path, target: Path) -> None:
        raise OSError(errno.EPERM, "link unsupported")

    def unsupported_rename(source: Path, target: Path) -> None:
        raise OSError(errno.ENOTSUP, "noreplace unsupported")

    monkeypatch.setattr(metadata.os, "link", unsupported_link)
    monkeypatch.setattr(
        metadata.pipeline_audio, "rename_noreplace_strict", unsupported_rename
    )

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(album)
    db.refresh(job)
    assert not (library / "Artist" / "Album" / "cover.jpg").exists()
    assert album.cover is None
    assert "artwork_source" not in (album.extra or {})
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert (
        f"album {album.id}: cover not written; the filesystem can't create "
        "files without risking overwrites"
    ) in warnings
    item = db.scalar(select(ReviewItem).where(ReviewItem.field == "artwork"))
    assert item is not None
    assert item.status == "open"


def test_rewrite_track_tolerates_eperm_fchmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "track.flac"
    write_flac(path, {"TITLE": "Old Title"})

    def failing_fchmod(fd: int, mode: int) -> None:
        del fd, mode
        raise OSError(errno.EPERM, "not permitted")

    monkeypatch.setattr(metadata.os, "fchmod", failing_fchmod)

    metadata._rewrite_track(path, {"TITLE": ["New Title"]}, None)

    assert FLAC(str(path))["TITLE"] == ["New Title"]
    assert [entry.name for entry in tmp_path.iterdir()] == ["track.flac"]


def test_rewrite_track_propagates_eacces_fchmod_and_keeps_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "track.flac"
    write_flac(path, {"TITLE": "Old Title"})
    original = path.read_bytes()

    def failing_fchmod(fd: int, mode: int) -> None:
        del fd, mode
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(metadata.os, "fchmod", failing_fchmod)

    with pytest.raises(OSError):
        metadata._rewrite_track(path, {"TITLE": ["New Title"]}, None)

    assert path.read_bytes() == original
    assert FLAC(str(path))["TITLE"] == ["Old Title"]
    assert [entry.name for entry in tmp_path.iterdir()] == ["track.flac"]


def test_rewrite_track_preserves_file_mode(tmp_path: Path) -> None:
    path = tmp_path / "track.flac"
    write_flac(path, {"TITLE": "Old Title"})
    path.chmod(0o640)

    metadata._rewrite_track(path, {"TITLE": ["New Title"]}, None)

    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert FLAC(str(path))["TITLE"] == ["New Title"]


def test_metadata_artwork_failure_warns_and_keeps_verified_at(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["artwork"]}},
        app_key=settings.app_key,
    )
    old_stamp = datetime(2020, 1, 1, tzinfo=UTC)
    _artist, album = make_album(
        db, mbid="rel-1", tidal_id="2001", extra={"explicit": False}
    )
    album.verified_at = old_stamp
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release(title="Track", mbid="rec-1")
        }
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])

    def fail_tidal(db_arg: Any, settings_arg: Any, url: str, *, max_bytes: int) -> bytes:
        del db_arg, settings_arg, url, max_bytes
        raise RuntimeError("tidal artwork failed")

    def fail_fetch(url: str, **kwargs: Any) -> bytes:
        del url, kwargs
        raise RuntimeError("caa artwork failed")

    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )
    monkeypatch.setattr(metadata, "fetch_tidal_artwork", fail_tidal)
    monkeypatch.setattr(metadata, "fetch_bytes", fail_fetch)

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(album)
    db.refresh(job)
    assert album.verified_at == old_stamp
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert "Could not fetch artwork from any configured source" in warnings
    assert not (library / "Artist" / "Album" / "cover.jpg").exists()
    items = list(db.scalars(select(ReviewItem)).all())
    artwork_item = next(item for item in items if item.field == "artwork")
    assert artwork_item.current == {"cover": None}
    assert artwork_item.proposed == {
        "url": "https://resources.tidal.com/cover.jpg",
        "source": "tidal",
        "candidates": [
            {
                "url": "https://resources.tidal.com/cover.jpg",
                "source": "tidal",
            },
            {
                "url": "https://coverartarchive.org/release/rel-1/front-500",
                "source": "coverartarchive",
            },
        ],
    }


def test_metadata_provider_errors_warn_and_keep_verified_at(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": []}},
        app_key=settings.app_key,
    )
    old_stamp = datetime(2020, 1, 1, tzinfo=UTC)
    _artist, album = make_album(db, mbid="rel-1", tidal_id="2001", extra={})
    album.verified_at = old_stamp
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
        },
    )
    db.commit()

    class BrokenMB:
        def release(self, mbid: str) -> dict[str, Any] | None:
            del mbid
            raise RuntimeError("mb down")

    class BrokenSource:
        def album(self, album_id: str) -> dict[str, Any] | None:
            del album_id
            raise RuntimeError("tidal down")

    monkeypatch.setattr(
        metadata,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: BrokenMB(),
    )
    monkeypatch.setattr(
        metadata,
        "source_for",
        lambda db_arg, settings_arg: BrokenSource(),
    )

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(album)
    db.refresh(job)
    assert album.verified_at == old_stamp
    assert album.verify_attempted_at is not None
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert any("MusicBrainz release lookup failed" in item for item in warnings)
    assert any("TIDAL album lookup failed" in item for item in warnings)
    items = list(db.scalars(select(ReviewItem)).all())
    assert all(item.field == "artwork" for item in items)


def test_metadata_availability_difference_is_informational(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": []}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db,
        mbid=None,
        tidal_id="2001",
        extra={"available": True, "explicit": False},
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid=None,
        isrc=None,
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "EXPLICIT": "0",
        },
    )
    db.commit()

    detail = {
        "id": "2001",
        "title": "Album",
        "artist": "Artist",
        "artist_id": "1001",
        "cover": None,
        "date": "2024-01-01",
        "kind": "album",
        "year": 2024,
        "barcode": "0123456789012",
        "explicit": False,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "tracks": [],
    }
    fake_tidal = FakeSourceProvider(albums=[detail])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: None
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )

    metadata.handle(db, make_job(db), settings)

    items = list(db.scalars(select(ReviewItem)).all())
    assert [(item.field, item.source) for item in items] == [
        ("availability", "tidal")
    ]
    item = items[0]
    assert item.current == {"available": True}
    assert item.proposed == {"available": False}


def test_metadata_positional_fallback_requires_explicit_tags(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["titles", "track_numbers"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    track = make_track(
        db,
        album,
        title="Old Title",
        path_text="Artist/Album/01 - Old Title.flac",
        mbid=None,
        isrc=None,
        extra={"note": "no explicit position tags"},
    )
    file_path = library / track.path
    write_flac(
        file_path,
        {
            "TITLE": "Old Title",
            "MUSICBRAINZ_ALBUMID": "rel-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="New Title", mbid="rec-1")}
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(track)
    assert track.title == "Old Title"
    assert FLAC(str(file_path))["TITLE"] == ["Old Title"]
    items = list(db.scalars(select(ReviewItem)).all())
    mapping = [item for item in items if item.field == "track_mapping"]
    assert len(mapping) == 1
    assert mapping[0].track_id == track.id
    assert mapping[0].proposed == "No matching MusicBrainz recording"


def test_metadata_positional_fallback_rejects_duplicate_slots(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["titles"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    first = make_track(
        db,
        album,
        title="Old One",
        path_text="Artist/Album/01 - Old One.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    second = make_track(
        db,
        album,
        title="Old Two",
        path_text="Artist/Album/02 - Old Two.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    for track in (first, second):
        write_flac(
            library / track.path,
            {
                "TITLE": track.title,
                "TRACKNUMBER": "1",
                "DISCNUMBER": "1",
                "MUSICBRAINZ_ALBUMID": "rel-1",
            },
        )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": mb_release_media(
                [
                    mb_media(
                        1,
                        [
                            mb_track(1, "New One", "rec-1"),
                            mb_track(2, "New Two", "rec-2"),
                        ],
                    )
                ]
            )
        }
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)

    db.refresh(first)
    db.refresh(second)
    assert first.title == "Old One"
    assert second.title == "Old Two"
    mapping_ids = {
        item.track_id
        for item in db.scalars(select(ReviewItem)).all()
        if item.field == "track_mapping"
    }
    assert mapping_ids == {first.id, second.id}


def test_metadata_missing_file_album_is_skipped_with_warning(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db, {"metadata": {"nights": 1, "autofix": []}}, app_key=settings.app_key
    )
    old_stamp = datetime(2020, 1, 1, tzinfo=UTC)
    _artist, album = make_album(db, mbid="rel-1", tidal_id="2001", extra={})
    album.verified_at = old_stamp
    make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(album)
    db.refresh(job)
    assert album.verified_at == old_stamp
    assert album.verify_attempted_at is not None
    assert fake_mb.release_lookup_calls == []
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert any("Skipping album" in item and "no readable local audio" in item for item in warnings)
    assert list(db.scalars(select(ReviewItem)).all()) == []


def test_metadata_unreadable_file_album_is_skipped_with_warning(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db, {"metadata": {"nights": 1, "autofix": []}}, app_key=settings.app_key
    )
    old_stamp = datetime(2020, 1, 1, tzinfo=UTC)
    _artist, album = make_album(db, mbid="rel-1", tidal_id=None, extra={})
    album.verified_at = old_stamp
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    corrupt = library / track.path
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_bytes(b"not a flac file")
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(album)
    db.refresh(job)
    assert album.verified_at == old_stamp
    assert album.verify_attempted_at is not None
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert any("Skipping album" in item and "no readable local audio" in item for item in warnings)


def test_metadata_artwork_manual_apply_tries_candidates_in_order(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": [],
                "authority": {"artwork": ["tidal", "coverartarchive"]},
            }
        },
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db, mbid="rel-1", tidal_id="2001", extra={"explicit": False}
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )
    metadata.handle(db, make_job(db), settings)

    item = db.scalar(select(ReviewItem).where(ReviewItem.field == "artwork"))
    assert item is not None
    assert item.proposed["candidates"] == [
        {
            "url": "https://resources.tidal.com/cover.jpg",
            "source": "tidal",
        },
        {
            "url": "https://coverartarchive.org/release/rel-1/front-500",
            "source": "coverartarchive",
        },
    ]

    calls: list[tuple[str, str]] = []

    def fail_tidal(db_arg: Any, settings_arg: Any, url: str, *, max_bytes: int) -> bytes:
        del db_arg, settings_arg, max_bytes
        calls.append(("tidal", url))
        raise RuntimeError("tidal artwork failed")

    def fetch_caa(url: str, **kwargs: Any) -> bytes:
        del kwargs
        calls.append(("coverartarchive", url))
        return COVER_BYTES

    monkeypatch.setattr(metadata, "fetch_tidal_artwork", fail_tidal)
    monkeypatch.setattr(metadata, "fetch_bytes", fetch_caa)

    applied = metadata.apply_drift(db, settings, item)
    db.commit()

    assert calls == [
        ("tidal", "https://resources.tidal.com/cover.jpg"),
        ("coverartarchive", "https://coverartarchive.org/release/rel-1/front-500"),
    ]
    assert applied.status == "applied"
    db.refresh(album)
    assert album.cover == "https://coverartarchive.org/release/rel-1/front-500"
    assert album.extra["artwork_source"] == "coverartarchive"
    audio = FLAC(str(library / track.path))
    assert any(picture.data == COVER_BYTES for picture in audio.pictures)
    assert (library / "Artist" / "Album" / "cover.jpg").read_bytes() == COVER_BYTES


def test_metadata_artwork_manual_apply_all_candidates_fail_keeps_open(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {
            "metadata": {
                "nights": 1,
                "autofix": [],
                "authority": {"artwork": ["tidal", "coverartarchive"]},
            }
        },
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db, mbid="rel-1", tidal_id="2001", extra={"explicit": False}
    )
    track = make_track(
        db,
        album,
        title="Track",
        path_text="Artist/Album/01 - Track.flac",
        mbid="rec-1",
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="Track", mbid="rec-1")}
    )
    fake_tidal = FakeSourceProvider(albums=[tidal_album(explicit=False)])
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(
        metadata, "source_for", lambda db_arg, settings_arg: fake_tidal
    )
    metadata.handle(db, make_job(db), settings)

    item = db.scalar(select(ReviewItem).where(ReviewItem.field == "artwork"))
    assert item is not None
    item_id = int(item.id)

    calls: list[tuple[str, str]] = []

    def fail_tidal(db_arg: Any, settings_arg: Any, url: str, *, max_bytes: int) -> bytes:
        del db_arg, settings_arg, max_bytes
        calls.append(("tidal", url))
        raise RuntimeError("tidal artwork failed")

    def fail_fetch(url: str, **kwargs: Any) -> bytes:
        del kwargs
        calls.append(("coverartarchive", url))
        raise RuntimeError("caa artwork failed")

    monkeypatch.setattr(metadata, "fetch_tidal_artwork", fail_tidal)
    monkeypatch.setattr(metadata, "fetch_bytes", fail_fetch)

    with pytest.raises(metadata.ArtworkFetchError):
        metadata.apply_drift(db, settings, item)

    assert calls == [
        ("tidal", "https://resources.tidal.com/cover.jpg"),
        ("coverartarchive", "https://coverartarchive.org/release/rel-1/front-500"),
    ]
    db.rollback()
    still_open = db.get(ReviewItem, item_id)
    assert still_open is not None
    assert still_open.status == "open"
    refreshed_album = db.get(Album, int(album.id))
    assert refreshed_album is not None
    assert refreshed_album.cover is None


def test_metadata_nightly_missing_file_album_does_not_starve_others(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 2, "autofix": []}},
        app_key=settings.app_key,
    )
    _artist, missing_album = make_album(
        db, title="Missing", mbid=None, tidal_id=None, extra={}
    )
    make_track(
        db,
        missing_album,
        title="Missing Track",
        path_text="Artist/Missing/01 - Missing.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    _artist, readable_album = make_album(
        db, title="Readable", mbid=None, tidal_id=None, extra={}
    )
    readable_track = make_track(
        db,
        readable_album,
        title="Readable Track",
        path_text="Artist/Readable/01 - Readable.flac",
        mbid=None,
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / readable_track.path,
        {
            "TITLE": "Readable Track",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
        },
    )
    db.commit()

    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: None
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    metadata.handle(db, make_job(db), settings)
    db.refresh(missing_album)
    db.refresh(readable_album)
    assert missing_album.verify_attempted_at is not None
    assert missing_album.verified_at is None
    assert readable_album.verify_attempted_at is None
    assert readable_album.verified_at is None

    metadata.handle(db, make_job(db), settings)
    db.refresh(missing_album)
    db.refresh(readable_album)
    assert missing_album.verified_at is None
    assert readable_album.verify_attempted_at is not None
    assert readable_album.verified_at is not None


def test_0016_m5_verify_migration_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0015_m5_stats")
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'albums'"
                ).fetchall()
            }
        assert "verify_attempted_at" not in columns

        alembic_command.upgrade(config, "0016_m5_verify")
        assert current_revision(engine) == "0016_m5_verify"
        with psycopg.connect(fresh_db_url) as conn:
            column = conn.execute(
                "SELECT data_type, is_nullable FROM information_schema.columns "
                "WHERE table_name = 'albums' "
                "AND column_name = 'verify_attempted_at'"
            ).fetchone()
        assert column == ("timestamp with time zone", "YES")

        alembic_command.downgrade(config, "0015_m5_stats")
        assert current_revision(engine) == "0015_m5_stats"
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'albums'"
                ).fetchall()
            }
        assert "verify_attempted_at" not in columns

        alembic_command.upgrade(config, "0016_m5_verify")
        assert current_revision(engine) == "0016_m5_verify"
    finally:
        engine.dispose()


def test_metadata_tag_write_failure_continues_batch_and_rotates_queue(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 2, "autofix": ["titles"]}},
        app_key=settings.app_key,
    )
    albums: list[Album] = []
    paths: list[Path] = []
    for label in ("A", "B", "C"):
        _artist, album = make_album(
            db,
            title=f"Album {label}",
            mbid="rel-1",
            tidal_id=None,
            extra={},
        )
        track = make_track(
            db,
            album,
            title=f"Old {label}",
            path_text=f"Artist/Album {label}/01 - Track.flac",
            mbid="rec-1",
            isrc=None,
            extra={"disc_number": 1, "track_number": 1},
        )
        write_flac(
            library / track.path,
            {
                "TITLE": f"Old {label}",
                "TRACKNUMBER": "1",
                "DISCNUMBER": "1",
                "MUSICBRAINZ_ALBUMID": "rel-1",
                "MUSICBRAINZ_TRACKID": "rec-1",
                "MUSICBRAINZ_RECORDINGID": "rec-1",
            },
        )
        albums.append(album)
        paths.append((library / track.path).resolve())
    db.commit()

    fake_mb = FakeMusicBrainzProvider(
        releases_by_mbid={"rel-1": mb_release(title="New Title", mbid="rec-1")}
    )
    monkeypatch.setattr(
        metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: fake_mb
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    calls: list[Path] = []
    original_rewrite = metadata._rewrite_track

    def flaky_rewrite(
        path: Path,
        set_tags: dict[str, list[str]],
        picture: bytes | None,
    ) -> None:
        calls.append(path)
        if path == paths[0]:
            raise OSError("disk full")
        original_rewrite(path, set_tags, picture)

    monkeypatch.setattr(metadata, "_rewrite_track", flaky_rewrite)

    job = make_job(db)
    metadata.handle(db, job, settings)
    db.refresh(job)
    for album in albums:
        db.refresh(album)
    assert albums[0].verify_attempted_at is not None
    assert albums[0].verified_at is None
    assert albums[1].verify_attempted_at is not None
    assert albums[1].verified_at is not None
    assert albums[2].verify_attempted_at is None
    assert albums[2].verified_at is None
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert f"album {albums[0].id}: OSError" in warnings
    assert calls[:2] == [paths[0], paths[1]]

    metadata.handle(db, job, settings)
    db.refresh(job)
    for album in albums:
        db.refresh(album)
    assert calls[2] == paths[2]
    assert albums[2].verified_at is not None


def test_metadata_claim_loss_during_album_failure_raises_without_warning(
    db: Session,
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["titles"]}},
        app_key=settings.app_key,
    )
    _artist, album = make_album(
        db, mbid="rel-1", tidal_id=None, extra={}
    )
    track = make_track(
        db,
        album,
        title="Old Title",
        path_text="Artist/Album/01 - Old.flac",
        mbid="rec-1",
        isrc=None,
        extra={"disc_number": 1, "track_number": 1},
    )
    write_flac(
        library / track.path,
        {
            "TITLE": "Old Title",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "MUSICBRAINZ_ALBUMID": "rel-1",
            "MUSICBRAINZ_TRACKID": "rec-1",
            "MUSICBRAINZ_RECORDINGID": "rec-1",
        },
    )
    job = make_job(db)
    job.extra = {"marker": "unchanged"}
    db.commit()
    job_id = int(job.id)
    observed: dict[str, Any] = {}

    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)

        def failing_prepare(*args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            with factory() as other:
                row = other.get(Job, job_id)
                assert row is not None
                row.claim_token = "stolen-token"
                observed["heartbeat_at"] = row.heartbeat_at
                other.commit()
            raise OSError("disk full")

        monkeypatch.setattr(
            metadata, "musicbrainz_provider_for", lambda db_arg, settings_arg: None
        )
        monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)
        monkeypatch.setattr(metadata, "_prepare_album", failing_prepare)

        with pytest.raises(control.JobStopped):
            metadata.handle(db, job, settings)
    finally:
        engine.dispose()

    db.rollback()
    row = db.get(Job, job_id)
    assert row is not None
    assert row.claim_token == "stolen-token"
    assert row.extra == {"marker": "unchanged"}
    assert row.heartbeat_at == observed["heartbeat_at"]


class _SequencedMusicBrainzProvider:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[str] = []

    def release(self, mbid: str) -> dict[str, Any] | None:
        self.calls.append(mbid)
        if not self.outcomes:
            return None
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _seed_metadata_albums(
    db: Session,
    library: Path,
    count: int,
) -> list[Album]:
    albums: list[Album] = []
    for index in range(1, count + 1):
        _artist, album = make_album(
            db,
            title=f"Album {index}",
            mbid=f"rel-{index}",
            tidal_id=None,
            extra={},
        )
        track = make_track(
            db,
            album,
            title="Track",
            path_text=f"Artist/Album {index}/01 - Track.flac",
            mbid=f"rec-{index}",
            isrc=None,
            extra={"disc_number": 1, "track_number": 1},
        )
        write_flac(
            library / track.path,
            {
                "TITLE": "Track",
                "TRACKNUMBER": "1",
                "DISCNUMBER": "1",
                "MUSICBRAINZ_ALBUMID": f"rel-{index}",
                "MUSICBRAINZ_TRACKID": f"rec-{index}",
                "MUSICBRAINZ_RECORDINGID": f"rec-{index}",
            },
        )
        albums.append(album)
    db.commit()
    return albums


def test_metadata_verify_skips_musicbrainz_after_five_consecutive_failures(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids"]}},
        app_key=settings.app_key,
    )
    albums = _seed_metadata_albums(db, library, 7)
    failing_mb = _SequencedMusicBrainzProvider(
        [MusicBrainzProviderError("MusicBrainz request failed") for _ in range(7)]
    )
    monkeypatch.setattr(
        metadata,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: failing_mb,
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(job)
    for album in albums:
        db.refresh(album)
    assert failing_mb.calls == [f"rel-{index}" for index in range(1, 6)]
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    summary = (
        "Remaining MusicBrainz release lookups were skipped for this run after "
        "5 failed lookups"
    )
    assert warnings.count(summary) == 1
    assert len(warnings) == 6
    assert job.claim_token == "metadata-token"
    assert job.status == "running"
    for album in albums:
        assert album.verify_attempted_at is not None
        assert album.verified_at is None

    healthy_mb = FakeMusicBrainzProvider(
        releases_by_mbid={
            f"rel-{index}": mb_release(title="Track", mbid=f"rec-{index}")
            for index in range(1, 8)
        }
    )
    monkeypatch.setattr(
        metadata,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: healthy_mb,
    )
    metadata.handle(db, make_job(db), settings)

    assert healthy_mb.release_lookup_calls == [
        f"rel-{index}" for index in range(1, 8)
    ]
    for album in albums:
        db.refresh(album)
        assert album.verified_at is not None


@pytest.mark.parametrize("reset_outcome", ["release", None])
def test_metadata_verify_musicbrainz_normal_response_resets_failure_count(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_outcome: str | None,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids"]}},
        app_key=settings.app_key,
    )
    albums = _seed_metadata_albums(db, library, 9)
    outcomes: list[Any] = [
        MusicBrainzProviderError("MusicBrainz request failed") for _ in range(4)
    ]
    outcomes.append(
        mb_release(title="Track", mbid="rec-5") if reset_outcome == "release" else None
    )
    outcomes.extend(
        MusicBrainzProviderError("MusicBrainz request failed") for _ in range(4)
    )
    mb = _SequencedMusicBrainzProvider(outcomes)
    monkeypatch.setattr(
        metadata,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: mb,
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(job)
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert not any("skipped for this run" in warning for warning in warnings)
    assert mb.calls == [f"rel-{index}" for index in range(1, 10)]
    for index, album in enumerate(albums, start=1):
        db.refresh(album)
        if reset_outcome == "release" and index == 5:
            assert album.verified_at is not None
        else:
            assert album.verified_at is None


def test_metadata_verify_musicbrainz_unexpected_errors_do_not_open_circuit(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    settings_store.update(
        db,
        {"metadata": {"nights": 1, "autofix": ["ids"]}},
        app_key=settings.app_key,
    )
    _seed_metadata_albums(db, library, 10)
    outcomes: list[Any] = [
        RuntimeError("unexpected provider error") for _ in range(5)
    ] + [
        MusicBrainzProviderError("MusicBrainz request failed") for _ in range(5)
    ]
    mb = _SequencedMusicBrainzProvider(outcomes)
    monkeypatch.setattr(
        metadata,
        "musicbrainz_provider_for",
        lambda db_arg, settings_arg: mb,
    )
    monkeypatch.setattr(metadata, "source_for", lambda db_arg, settings_arg: None)

    job = make_job(db)
    metadata.handle(db, job, settings)

    db.refresh(job)
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert not any("skipped for this run" in warning for warning in warnings)
    assert mb.calls == [f"rel-{index}" for index in range(1, 11)]
