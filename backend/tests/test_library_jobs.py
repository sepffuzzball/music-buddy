from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import shutil
import stat
import sys
import threading
import types
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from mutagen.flac import FLAC, Picture
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, sessionmaker

from musicbuddy.core import artwork, recycle, settings_store
from musicbuddy.core import fetch as fetch_module
from musicbuddy.core.album_lock import album_lock
from musicbuddy.core.artwork import load_local_art
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.quota import GIB, QuotaExceeded
from musicbuddy.core.recycle import LOCK_NAME
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    Album,
    Artist,
    Job,
    JobRun,
    Link,
    Release,
    SchedulerRun,
    Track,
    UsageDaily,
    UsageLedger,
)
from musicbuddy.db.session import (
    create_engine_from_url,
    make_session_factory,
    run_migrations,
)
from musicbuddy.jobs import control, dispatch, library, resync
from musicbuddy.jobs.control import JobStopped, ShutdownRequested
from musicbuddy.providers.musicbrainz import FakeMusicBrainzProvider, MusicBrainzClient
from musicbuddy.providers.plex.library import PlexApiLibraryProvider
from musicbuddy.providers.tidal import DOWNLOAD_LINK_KEY
from musicbuddy.providers.tidal.fake import FakeSourceProvider

# A 108-byte silent stereo FLAC fixture with no padding block.
TINY_FLAC = base64.b64decode(
    "ZkxhQwAAACISABIAAAAQAAAQCsRC8AAACJ3qd1mm6BHm3yxYfVK3laE2hAAALg0AAABMYXZmNjIu"
    "MTIuMTAyAQAAABUAAABlbmNvZGVyPUxhdmY2Mi4xMi4xMDL/+HkYAAiccwAAAAAAAAUn"
)
# A 131-byte silent stereo 24-bit/96 kHz FLAC fixture with no padding block.
HI_RES_FLAC = base64.b64decode(
    "ZkxhQwAAACIQABAAAAAXAAAXF3ADcAAAAAKN1rtzKacUSbChspK1mZFkAwAAEgAAAAAAAAAA"
    "AAAAAAAAAAAAAoQAACggAAAAcmVmZXJlbmNlIGxpYkZMQUMgMS41LjAgMjAyNTAyMTEAAAAA"
    "//hrHAABPwIAAAAAAAACAAAAAAAAt/8="
)


@contextmanager
def migrated_factory(database_url: str) -> Iterator[sessionmaker[Session]]:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(library, "sleep", lambda seconds: None)
    monkeypatch.setattr(library, "uniform", lambda low, high: (low + high) / 2)
    singles = types.ModuleType("musicbuddy.calendar.singles")
    singles.supersede_after_album = lambda db, album, settings: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "musicbuddy.calendar.singles", singles)


def write_flac(path: Path, tags: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_FLAC)
    audio = FLAC(str(path))
    audio.clear()
    for key, value in tags.items():
        if isinstance(value, (list, tuple)):
            audio[key] = [str(item) for item in value]
        else:
            audio[key] = str(value)
    audio.save()


def write_processed_flac(
    source_file: Path,
    target: Path,
    metadata: dict[str, Any],
    cover: bytes | None = None,
) -> None:
    assert Path(source_file).is_file()
    write_flac(
        Path(target),
        {
            "TITLE": metadata["title"],
            "ALBUM": metadata["album"],
            "ALBUMARTIST": metadata["albumartist"],
            "ARTIST": metadata["artist"],
            "ISRC": metadata["isrc"],
            "TIDAL_TRACK_ID": metadata["tidal_track_id"],
        },
    )
    if cover is not None:
        (Path(target).parent / "cover.jpg").write_bytes(cover)


def write_hi_res_flac(path: Path, tags: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(HI_RES_FLAC)
    audio = FLAC(str(path))
    audio.clear()
    for key, value in tags.items():
        if isinstance(value, (list, tuple)):
            audio[key] = [str(item) for item in value]
        else:
            audio[key] = str(value)
    audio.save()


def write_hi_res_processed_flac(
    source_file: Path,
    target: Path,
    metadata: dict[str, Any],
    cover: bytes | None = None,
) -> None:
    assert Path(source_file).is_file()
    write_hi_res_flac(
        Path(target),
        {
            "TITLE": metadata["title"],
            "ALBUM": metadata["album"],
            "ALBUMARTIST": metadata["albumartist"],
            "ARTIST": metadata["artist"],
            "ISRC": metadata["isrc"],
            "TIDAL_TRACK_ID": metadata["tidal_track_id"],
        },
    )
    if cover is not None:
        (Path(target).parent / "cover.jpg").write_bytes(cover)


def single_track_album(
    *,
    album_id: str = "5001",
    title: str = "Single Album",
    artist: str = "Single Artist",
    track_id: str = "6001",
    track_title: str = "Single Song",
    isrc: str = "USSIN2400001",
    cover: str | None = None,
) -> dict[str, Any]:
    return {
        "id": album_id,
        "title": title,
        "artist": artist,
        "artist_id": "7001",
        "cover": cover,
        "date": "2022-04-05",
        "kind": "album",
        "year": 2022,
        "barcode": None,
        "explicit": False,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "track_count": 1,
        "tracks": [
            {
                "id": track_id,
                "title": track_title,
                "artist": artist,
                "artists": [artist],
                "disc": 1,
                "discs": 1,
                "track": 1,
                "isrc": isrc,
            }
        ],
    }


def fake_transfer_payload(track_id: str) -> bytes:
    return b"fLaC" + f":{track_id}\n".encode("ascii")


class CompletingSource(FakeSourceProvider):
    def __init__(self, albums: list[dict[str, Any]], *, complete: bool = True) -> None:
        super().__init__(artists=[{"id": "7001", "name": str(albums[0]["artist"])}], albums=albums)
        self._complete = complete

    def album(self, album_id: str) -> dict[str, Any]:
        detail = super().album(album_id)
        detail["complete"] = self._complete
        return detail

    def download(
        self,
        track_id: str,
        target: Path,
        *,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        destination = Path(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = fake_transfer_payload(track_id)
        destination.write_bytes(payload)
        if on_bytes is not None:
            on_bytes(len(payload))
        self.downloads.append((str(track_id), destination))


def job_warnings(job: Job) -> list[str]:
    extra = getattr(job, "extra", None)
    if isinstance(extra, dict) and isinstance(extra.get("warnings"), list):
        return [str(item) for item in extra["warnings"]]
    payload = job.payload if isinstance(job.payload, dict) else {}
    warnings = payload.get("warnings")
    return [str(item) for item in warnings] if isinstance(warnings, list) else []


def create_job(
    factory: sessionmaker[Session],
    kind: str,
    payload: dict[str, Any],
    *,
    extra: dict[str, Any] | None = None,
) -> int:
    with factory() as db:
        job = Job(
            kind=kind,
            payload=payload,
            extra=dict(extra) if extra is not None else {},
            status="running",
            progress=0,
        )
        db.add(job)
        db.commit()
        return int(job.id)


def run_job(
    factory: sessionmaker[Session],
    job_id: int,
    settings: Any,
) -> None:
    with factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        library.handle(db, job, settings)



def write_flac_with_picture(path: Path, tags: dict[str, Any], picture_data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_FLAC)
    audio = FLAC(str(path))
    audio.clear()
    for key, value in tags.items():
        audio[key] = str(value)
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = picture_data
    audio.add_picture(picture)
    audio.save()


def test_import_scan_is_offline_idempotent_and_reviews_missing_mbids(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Import Artist",
        "ARTIST": "Import Artist",
        "ALBUM": "Import Album",
        "DATE": "2021-05-14",
        "DISCNUMBER": "1",
        "BARCODE": "0123456789012",
        "EXPLICIT": "1",
        "RELEASETYPE": "album",
        "MUSICBRAINZ_ALBUMARTISTID": "artist-mbid-1",
    }
    first = library_root / "Import Artist" / "Import Album (2021)" / "01 - One.flac"
    second = library_root / "Import Artist" / "Import Album (2021)" / "02 - Two.flac"
    third = library_root / "Import Artist" / "Import Album (2021)" / "03 - Three.flac"
    write_flac(
        first,
        {
            **base_tags,
            "TITLE": "One",
            "TRACKNUMBER": "1/3",
            "ISRC": "USAAA2400001",
            "MUSICBRAINZ_TRACKID": "rec-mbid-1",
        },
    )
    write_flac(
        second,
        {
            **base_tags,
            "TITLE": "Two",
            "TRACKNUMBER": "2/3",
            "ISRC": "USAAA2400002",
        },
    )
    write_flac(
        third,
        {
            **base_tags,
            "TITLE": "Three",
            "TRACKNUMBER": "3/3",
        },
    )
    # Hidden files/directories and symlinks must be skipped safely.
    write_flac(library_root / ".hidden.flac", {"TITLE": "Hidden", **base_tags})
    hidden_dir_song = library_root / ".cache" / "hidden-dir.flac"
    write_flac(hidden_dir_song, {"TITLE": "Hidden Dir", **base_tags})
    symlink_file = library_root / "symlink.flac"
    symlink_file.symlink_to(first)
    symlink_dir = library_root / "LinkedDir"
    symlink_dir.symlink_to(first.parent, target_is_directory=True)
    (library_root / "notes.txt").write_text("not audio")

    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USAAA2400002": "rec-mbid-2",
        },
        recordings_by_name={
            ("Three", "Import Artist"): "rec-mbid-3",
        },
        releases_by_barcode={"0123456789012": "release-mbid-barcode"},
    )
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)
        run_job(factory, job_id, settings)

        with factory() as db:
            artists = db.scalars(select(Artist).where(Artist.name == "Import Artist")).all()
            assert len(artists) == 1
            artist = artists[0]
            assert artist.mbid == "artist-mbid-1"
            assert artist.monitored is False
            assert artist.policy == "all"

            albums = db.scalars(
                select(Album).where(Album.artist_id == artist.id, Album.title == "Import Album")
            ).all()
            assert len(albums) == 1
            album = albums[0]
            assert album.mbid == "release-mbid-barcode"
            assert album.release_date == date(2021, 5, 14)
            assert album.kind == "album"
            assert album.status == "owned"
            assert album.extra["barcode"] == "0123456789012"
            assert album.extra["explicit"] is True
            assert isinstance(album.extra["quality"], str)
            assert album.extra["quality"] != "unknown"

            tracks = db.scalars(
                select(Track).where(Track.album_id == album.id).order_by(Track.path)
            ).all()
            assert len(tracks) == 3
            paths = [track.path for track in tracks]
            assert paths == [
                "Import Artist/Import Album (2021)/01 - One.flac",
                "Import Artist/Import Album (2021)/02 - Two.flac",
                "Import Artist/Import Album (2021)/03 - Three.flac",
            ]
            one, two, three = tracks
            assert one.mbid == "rec-mbid-1"
            assert one.confidence == 1.0
            assert one.isrc == "USAAA2400001"
            assert one.extra["needs_review"] is False
            assert one.extra["match_source"] == "tag"
            assert one.extra["track_number"] == 1
            assert one.extra["track_total"] == 3
            assert one.extra["duration"] is not None
            assert one.extra["duration"] > 0
            assert one.extra["quality"]["lossless"] is True
            assert one.extra["quality"]["sample_rate"] == 44100
            assert one.extra["metadata"]["TITLE"] == ["One"]

            assert two.mbid == "rec-mbid-2"
            assert two.confidence == 0.95
            assert two.extra["match_source"] == "isrc"
            assert two.extra["needs_review"] is False

            assert three.mbid == "rec-mbid-3"
            assert three.confidence == 0.7
            assert three.extra["match_source"] == "name_duration"
            assert three.extra["needs_review"] is True

            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100

            assert fake_mb.recording_calls[0]["isrc"] == "USAAA2400002"
            assert fake_mb.recording_calls[1]["isrc"] is None
            assert fake_mb.release_calls == ["0123456789012"]

            count_artists = db.scalar(select(func.count(Artist.id)))
            count_albums = db.scalar(select(func.count(Album.id)))
            count_tracks = db.scalar(select(func.count(Track.id)))
            assert (count_artists, count_albums, count_tracks) == (1, 1, 3)




def test_import_handles_long_multi_value_isrc_and_continues_to_next_file(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    long_one = "USAAA2400001" + "X" * 40
    long_two = "USAAA2400002" + "Y" * 40
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Overflow Artist",
        "ARTIST": "Overflow Artist",
        "ALBUM": "Overflow Album",
    }
    write_flac(
        library_root / "Overflow Artist" / "Overflow Album" / "01 - Bad ISRC.flac",
        {
            **base_tags,
            "TITLE": "Bad ISRC",
            "TRACKNUMBER": "1",
            "ISRC": [long_one, long_two],
        },
    )
    write_flac(
        library_root / "Overflow Artist" / "Overflow Album" / "02 - Good ISRC.flac",
        {
            **base_tags,
            "TITLE": "Good ISRC",
            "TRACKNUMBER": "2",
            "ISRC": "USAAA2400009",
        },
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USAAA2400009": "rec-good-isrc"}
    )
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)

        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            tracks = db.scalars(select(Track).order_by(Track.path)).all()
            assert len(tracks) == 2
            bad, good = tracks
            assert bad.title == "Bad ISRC"
            assert bad.isrc is None
            assert bad.mbid is None
            assert bad.extra["metadata"]["ISRC"] == [long_one, long_two]
            assert good.title == "Good ISRC"
            assert good.isrc == "USAAA2400009"
            assert good.mbid == "rec-good-isrc"
            assert fake_mb.recording_calls[0]["isrc"] is None
            assert fake_mb.recording_calls[1]["isrc"] == "USAAA2400009"
            warnings = job_warnings(job)
            oversized = [w for w in warnings if "oversized tags" in w]
            assert len(oversized) == 1
            assert "1 imported files" in oversized[0]
            assert long_one not in " ".join(warnings)
            assert long_two not in " ".join(warnings)


def test_import_bounds_oversized_names_and_mbids_without_collisions(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    long_artist = "VeryLongAlbumArtist" * 30
    common_prefix = "CommonPrefixAlbum" * 45
    album_a = common_prefix + " Alpha"
    album_b = common_prefix + " Beta"
    title_a = "LongTitleA" * 70
    title_b = "LongTitleB" * 70
    long_track_mbid = "t" * 70
    long_album_mbid = "a" * 70
    long_artist_mbid = "r" * 70
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": long_artist,
        "ARTIST": long_artist,
        "MUSICBRAINZ_ALBUMARTISTID": long_artist_mbid,
    }
    write_flac(
        library_root / "Oversized" / "01 - Alpha.flac",
        {
            **base_tags,
            "TITLE": title_a,
            "ALBUM": album_a,
            "TRACKNUMBER": "1",
            "MUSICBRAINZ_TRACKID": long_track_mbid,
            "MUSICBRAINZ_ALBUMID": long_album_mbid,
        },
    )
    write_flac(
        library_root / "Oversized" / "02 - Beta.flac",
        {
            **base_tags,
            "TITLE": title_b,
            "ALBUM": album_b,
            "TRACKNUMBER": "1",
            "MUSICBRAINZ_TRACKID": long_track_mbid,
            "MUSICBRAINZ_ALBUMID": long_album_mbid,
        },
    )
    fake_mb = FakeMusicBrainzProvider()
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)

        with factory() as db:
            artist = db.scalar(select(Artist))
            assert artist is not None
            artist_digest = hashlib.sha256(long_artist.encode("utf-8")).hexdigest()[:16]
            assert len(artist.name) <= 255
            assert artist.name == f"{long_artist[: 255 - len(artist_digest) - 3]} [{artist_digest}]"
            assert artist.mbid is None

            albums = db.scalars(select(Album).order_by(Album.id)).all()
            assert len(albums) == 2
            album_titles = {album.title for album in albums}
            assert len(album_titles) == 2
            for original in (album_a, album_b):
                digest = hashlib.sha256(original.encode("utf-8")).hexdigest()[:16]
                bounded = f"{original[: 512 - len(digest) - 3]} [{digest}]"
                assert len(bounded) <= 512
                assert bounded in album_titles
                assert original not in album_titles

            tracks = db.scalars(select(Track).order_by(Track.path)).all()
            assert len(tracks) == 2
            for track, original_album, original_title in (
                (tracks[0], album_a, title_a),
                (tracks[1], album_b, title_b),
            ):
                album_digest = hashlib.sha256(original_album.encode("utf-8")).hexdigest()[:16]
                title_digest = hashlib.sha256(original_title.encode("utf-8")).hexdigest()[:16]
                assert len(track.title) <= 512
                assert f"[{title_digest}]" in track.title
                assert track.mbid is None
                assert track.extra["metadata"]["TITLE"] == [original_title]
                assert track.extra["metadata"]["ALBUM"] == [original_album]
                assert track.extra["metadata"]["ALBUMARTIST"] == [long_artist]
                assert track.extra["metadata"]["MUSICBRAINZ_TRACKID"] == [long_track_mbid]
                assert track.extra["metadata"]["MUSICBRAINZ_ALBUMID"] == [long_album_mbid]
                assert track.album_id in {album.id for album in albums}
                del album_digest

            for album, original in ((albums[0], album_a), (albums[1], album_b)):
                assert album.mbid is None
                assert album.title != original
                assert len(album.title) <= 512
                assert album.title.endswith(
                    f"[{hashlib.sha256(original.encode('utf-8')).hexdigest()[:16]}]"
                )

            job = db.get(Job, job_id)
            assert job is not None
            warnings = [w for w in job_warnings(job) if "oversized tags" in w]
            assert len(warnings) == 1
            assert "2 imported files" in warnings[0]
            joined = " ".join(job_warnings(job))
            assert long_artist not in joined
            assert album_a not in joined
            assert title_a not in joined
            assert long_track_mbid not in joined


def test_import_takes_album_lock_before_flushing_or_writing_existing_album(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Lock Artist",
        "ARTIST": "Lock Artist",
        "ALBUM": "Lock Album",
    }
    existing_path = library_root / "Existing Dir" / "01 - Lock Song.flac"
    write_flac(
        existing_path,
        {**base_tags, "TITLE": "Lock Song", "TRACKNUMBER": "1"},
    )
    fake_mb = FakeMusicBrainzProvider()
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)

        moved_path = library_root / "New Dir" / "02 - Lock Song Two.flac"
        write_flac(
            moved_path,
            {**base_tags, "TITLE": "Lock Song Two", "TRACKNUMBER": "2"},
        )
        events: list[tuple[str, Any]] = []
        original_album_lock = library.album_lock

        def spy_album_lock(db: Session, album_dir: str) -> None:
            events.append(("lock", album_dir))
            original_album_lock(db, album_dir)

        def before_flush(
            session: Session, flush_context: Any, instances: Any
        ) -> None:
            events.append(("flush", None))

        monkeypatch.setattr(library, "album_lock", spy_album_lock)
        event.listen(Session, "before_flush", before_flush)
        try:
            run_job(factory, job_id, settings)
        finally:
            event.remove(Session, "before_flush", before_flush)

        assert events
        assert events[0] == ("lock", "Existing Dir")
        lock_indexes = [i for i, item in enumerate(events) if item[0] == "lock"]
        flush_indexes = [i for i, item in enumerate(events) if item[0] == "flush"]
        assert lock_indexes
        assert flush_indexes
        assert all(index > lock_indexes[0] for index in flush_indexes)
        assert [item[1] for item in events if item[0] == "lock"] == [
            "Existing Dir",
            "Existing Dir",
        ]


def test_import_bounds_huge_numeric_tags_before_int_parsing(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    huge = "9" * 5000
    track_path = library_root / "Number Artist" / "Number Album" / "01 - Song.flac"
    write_flac(
        track_path,
        {
            "ALBUMARTIST": "Number Artist",
            "ARTIST": "Number Artist",
            "ALBUM": "Number Album",
            "TITLE": "Number Song",
            "TRACKNUMBER": huge,
            "TRACKTOTAL": huge,
            "DISCNUMBER": huge,
            "DISCTOTAL": huge,
            "YEAR": huge,
        },
    )
    fake_mb = FakeMusicBrainzProvider()
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)

        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            track = db.scalar(select(Track))
            assert track is not None
            assert track.extra["track_number"] is None
            assert track.extra["track_total"] is None
            assert track.extra["disc_number"] is None
            assert track.extra["disc_total"] is None
            assert track.extra["metadata"]["TRACKNUMBER"] == [huge]
            assert track.extra["metadata"]["YEAR"] == [huge]
            album = db.scalar(select(Album))
            assert album is not None
            assert album.extra["year"] is None


def test_import_preserves_explicit_admin_match_and_ignore_decisions(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Review Artist",
        "ARTIST": "Review Artist",
        "ALBUM": "Review Album",
    }
    matched_path = library_root / "Review Artist" / "Review Album" / "01 - Matched.flac"
    ignored_path = library_root / "Review Artist" / "Review Album" / "02 - Ignored.flac"
    write_flac(
        matched_path,
        {
            **base_tags,
            "TITLE": "Matched Old",
            "TRACKNUMBER": "1",
            "ISRC": "USREV2400001",
        },
    )
    write_flac(
        ignored_path,
        {
            **base_tags,
            "TITLE": "Ignored Old",
            "TRACKNUMBER": "2",
            "ISRC": "USREV2400002",
        },
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USREV2400001": "rec-auto-1",
            "USREV2400002": "rec-auto-2",
        }
    )
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)
        with factory() as db:
            tracks = db.scalars(select(Track).order_by(Track.path)).all()
            assert [track.path for track in tracks] == [
                matched_path.relative_to(library_root).as_posix(),
                ignored_path.relative_to(library_root).as_posix(),
            ]
            matched, ignored = tracks
            matched.mbid = "admin-matched-mbid"
            matched.confidence = 0.91
            matched.extra = {
                **matched.extra,
                "import_review": "matched",
                "match_source": "admin_match",
                "needs_review": True,
                "mb_lookup": "deferred",
            }
            ignored.mbid = "admin-ignored-mbid"
            ignored.confidence = 0.2
            ignored.extra = {
                **ignored.extra,
                "import_review": "ignored",
                "match_source": "name_duration",
                "needs_review": True,
                "mb_lookup": "deferred",
            }
            matched_id = matched.id
            ignored_id = ignored.id
            db.commit()

        write_flac(
            matched_path,
            {
                **base_tags,
                "TITLE": "Matched New",
                "TRACKNUMBER": "1",
                "ISRC": "USNEW2400001",
            },
        )
        write_flac(
            ignored_path,
            {
                **base_tags,
                "TITLE": "Ignored New",
                "TRACKNUMBER": "2",
                "ISRC": "USNEW2400002",
            },
        )
        fake_mb.recording_calls.clear()

        run_job(factory, job_id, settings)

        with factory() as db:
            assert fake_mb.recording_calls == []
            matched = db.get(Track, matched_id)
            ignored = db.get(Track, ignored_id)
            assert matched is not None
            assert ignored is not None
            assert matched.title == "Matched New"
            assert matched.isrc == "USNEW2400001"
            assert matched.mbid == "admin-matched-mbid"
            assert matched.confidence == pytest.approx(0.91)
            assert matched.extra["match_source"] == "admin_match"
            assert matched.extra["import_review"] == "matched"
            assert matched.extra["needs_review"] is False
            assert "mb_lookup" not in matched.extra
            assert matched.extra["metadata"]["TITLE"] == ["Matched New"]

            assert ignored.title == "Ignored New"
            assert ignored.isrc == "USNEW2400002"
            assert ignored.mbid == "admin-ignored-mbid"
            assert ignored.confidence == pytest.approx(0.2)
            assert ignored.extra["match_source"] == "name_duration"
            assert ignored.extra["import_review"] == "ignored"
            assert ignored.extra["needs_review"] is False
            assert "mb_lookup" not in ignored.extra
            assert ignored.extra["metadata"]["TITLE"] == ["Ignored New"]

            job = db.get(Job, job_id)
            assert job is not None
            assert not any("were imported without" in w for w in job_warnings(job))


def test_import_honors_admin_decision_saved_during_match(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Late Artist",
        "ARTIST": "Late Artist",
        "ALBUM": "Late Album",
        "TITLE": "Late Song",
        "TRACKNUMBER": "1",
    }
    track_path = library_root / "Late Artist" / "Late Album" / "01 - Late Song.flac"
    write_flac(track_path, {**base_tags, "ISRC": "USLATE2400001"})
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USLATE2400001": "rec-late"}
    )
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)
        with factory() as db:
            track = db.scalar(select(Track))
            assert track is not None
            track_id = track.id
            assert track.extra.get("import_review") is None

        class AdminDecisionDuringMatch(FakeMusicBrainzProvider):
            def match_recording(self, **kwargs: Any) -> Any:
                with factory() as other:
                    row = other.get(Track, track_id)
                    assert row is not None
                    row.mbid = "admin-late-mbid"
                    row.confidence = 0.3
                    row.extra = {
                        **row.extra,
                        "import_review": "ignored",
                        "match_source": "name_duration",
                        "needs_review": True,
                        "mb_lookup": "deferred",
                    }
                    other.commit()
                return super().match_recording(**kwargs)

        fake_mb = AdminDecisionDuringMatch(
            recordings_by_isrc={"USLATE2400001": "rec-late-auto"}
        )
        monkeypatch.setattr(
            library, "musicbrainz_provider_for", lambda db, settings: fake_mb
        )
        run_job(factory, job_id, settings)

        with factory() as db:
            track = db.get(Track, track_id)
            assert track is not None
            assert track.mbid == "admin-late-mbid"
            assert track.confidence == pytest.approx(0.3)
            assert track.extra["match_source"] == "name_duration"
            assert track.extra["import_review"] == "ignored"
            assert track.extra["needs_review"] is False
            assert "mb_lookup" not in track.extra
            assert len(fake_mb.recording_calls) == 1


def test_import_auto_refreshes_high_confidence_track_without_explicit_marker(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    track_path = library_root / "Auto Artist" / "Auto Album" / "01 - Auto.flac"
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Auto Artist",
        "ARTIST": "Auto Artist",
        "ALBUM": "Auto Album",
        "TITLE": "Auto Song",
        "TRACKNUMBER": "1",
    }
    write_flac(track_path, {**base_tags, "ISRC": "USAUTO2400001"})
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USAUTO2400001": "rec-auto-old"}
    )
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)
        with factory() as db:
            track = db.scalar(select(Track))
            assert track is not None
            assert track.mbid == "rec-auto-old"
            assert track.confidence == pytest.approx(0.95)
            assert track.extra.get("import_review") is None
            track_id = track.id

        write_flac(track_path, {**base_tags, "ISRC": "USAUTO2400002"})
        fake_mb.recordings_by_isrc["USAUTO2400002"] = "rec-auto-new"
        fake_mb.recording_calls.clear()
        run_job(factory, job_id, settings)

        with factory() as db:
            track = db.get(Track, track_id)
            assert track is not None
            assert track.mbid == "rec-auto-new"
            assert track.confidence == pytest.approx(0.95)
            assert track.extra["match_source"] == "isrc"
            assert track.isrc == "USAUTO2400002"
            assert len(fake_mb.recording_calls) == 1


def test_import_skips_track_removed_from_db_or_disk_during_match(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    album_dir = library_root / "Remove Artist" / "Remove Album"
    path_a = album_dir / "01 - A Song.flac"
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Remove Artist",
        "ARTIST": "Remove Artist",
        "ALBUM": "Remove Album",
    }
    write_flac(
        path_a,
        {**base_tags, "TITLE": "A Song", "TRACKNUMBER": "1"},
    )

    class RemovingMusicBrainz(FakeMusicBrainzProvider):
        def __init__(self) -> None:
            super().__init__()
            self.factory: sessionmaker[Session] | None = None
            self.removing = False

        def match_recording(self, **kwargs: Any) -> Any:
            if self.removing:
                title = str(kwargs.get("title") or "")
                if title == "A Song":
                    assert self.factory is not None
                    with self.factory() as other:
                        for row in other.scalars(select(Track)).all():
                            other.delete(row)
                        other.commit()
                elif title == "B Song":
                    path_b.unlink(missing_ok=True)
            return super().match_recording(**kwargs)

    fake_mb = RemovingMusicBrainz()
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        fake_mb.factory = factory
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)
        with factory() as db:
            assert db.scalar(select(func.count(Track.id))) == 1

        path_b = album_dir / "02 - B Song.flac"
        write_flac(
            path_b,
            {**base_tags, "TITLE": "B Song", "TRACKNUMBER": "2"},
        )
        fake_mb.removing = True
        run_job(factory, job_id, settings)

        with factory() as db:
            assert db.scalar(select(func.count(Track.id))) == 0
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100


def test_import_defers_mbids_when_musicbrainz_unavailable_and_fills_on_reimport(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    base_tags: dict[str, Any] = {
        "ALBUMARTIST": "Import Artist",
        "ARTIST": "Import Artist",
        "ALBUM": "Import Album",
        "BARCODE": "0123456789012",
    }
    isrcs = [f"USAAA24000{index:02d}" for index in range(1, 8)]
    for index, isrc in enumerate(isrcs, start=1):
        write_flac(
            library_root
            / "Import Artist"
            / "Import Album"
            / f"{index:02d} - Track {index}.flac",
            {
                **base_tags,
                "TITLE": f"Track {index}",
                "TRACKNUMBER": str(index),
                "ISRC": isrc,
            },
        )

    requests: list[httpx.Request] = []
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(float(seconds))
        clock["now"] += float(seconds)

    def unavailable_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503, text="unavailable")

    healthy = FakeMusicBrainzProvider(
        recordings_by_isrc={
            isrc: f"rec-mbid-{index}" for index, isrc in enumerate(isrcs, start=1)
        },
        releases_by_barcode={"0123456789012": "release-mbid-1"},
    )
    healthy_state = {"enabled": False}

    def provider_for(db: Any, settings: Any) -> Any:
        if healthy_state["enabled"]:
            return healthy
        return MusicBrainzClient(
            db,
            settings,
            transport=httpx.MockTransport(unavailable_handler),
            sleep=fake_sleep,
            now=lambda: clock["now"],
        )

    monkeypatch.setattr(library, "musicbrainz_provider_for", provider_for)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )
    expected_warning = (
        "MusicBrainz was unavailable; 7 tracks were imported without MusicBrainz "
        "IDs. Run the import again later to fill them in."
    )

    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            settings_store.update(db, {"musicbrainz_rps": 100.0})
        job_id = create_job(factory, "import", {})
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        assert dispatch.run_next(settings) is True

        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.progress == 100
            assert expected_warning in job_warnings(job)
            album = db.scalar(select(Album))
            assert album is not None
            assert album.mbid is None
            assert album.extra.get("mb_lookup") == "deferred"
            tracks = db.scalars(select(Track).order_by(Track.path)).all()
            assert len(tracks) == 7
            for track in tracks:
                assert track.mbid is None
                assert track.extra.get("mb_lookup") == "deferred"
                assert track.extra.get("match_source") == "deferred"
        # Five failed MB lookups each retry four times (5 HTTP attempts each).
        assert len(requests) == 25
        retry_waits = [value for value in sleeps if value >= 1.0]
        assert len(retry_waits) == 20

        healthy_state["enabled"] = True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        assert dispatch.run_next(settings) is True

        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            album = db.scalar(select(Album))
            assert album is not None
            assert album.mbid == "release-mbid-1"
            assert "mb_lookup" not in album.extra
            tracks = db.scalars(select(Track).order_by(Track.path)).all()
            assert len(tracks) == 7
            assert [track.mbid for track in tracks] == [
                f"rec-mbid-{index}" for index in range(1, 8)
            ]
            for track in tracks:
                assert "mb_lookup" not in track.extra
                assert track.extra.get("match_source") == "isrc"
        assert len(requests) == 25
        assert healthy.release_calls == ["0123456789012"]
        assert len(healthy.recording_calls) == 7


def test_import_backfills_and_clears_local_art_on_existing_album(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    track_path = library_root / "Import Artist" / "Import Album" / "01 - One.flac"
    write_flac(
        track_path,
        {
            "TITLE": "One",
            "ARTIST": "Import Artist",
            "ALBUMARTIST": "Import Artist",
            "ALBUM": "Import Album",
            "TRACKNUMBER": "1",
            "ISRC": "USAAA2400001",
            "MUSICBRAINZ_TRACKID": "rec-mbid-1",
        },
    )
    fake_mb = FakeMusicBrainzProvider()
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)
        with factory() as db:
            album = db.scalar(select(Album))
            assert album is not None
            assert album.extra.get("local_art") is None
            album_id = album.id

        cover = track_path.parent / "COVER.JPG"
        cover.write_bytes(b"\xff\xd8\xff\xe0cover")
        run_job(factory, job_id, settings)
        with factory() as db:
            album = db.scalar(select(Album).where(Album.id == album_id))
            assert album is not None
            local_art = album.extra["local_art"]
            assert local_art["source"] == "file"
            assert local_art["name"] == "COVER.JPG"
            assert album.cover is None

        cover.unlink()
        run_job(factory, job_id, settings)
        with factory() as db:
            album = db.scalar(select(Album).where(Album.id == album_id))
            assert album is not None
            assert "local_art" not in album.extra


def test_import_flat_layout_uses_own_embedded_art_with_one_scan_and_bounded_probes(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    flat_dir = library_root / "Flat"
    flat_dir.mkdir(parents=True)
    album_art: dict[str, bytes] = {}
    album_tracks: dict[str, list[str]] = {}
    for album_index in range(50):
        title = f"Flat Album {album_index:02d}"
        art = b"\xff\xd8\xff" + f"art-{album_index:02d}".encode() + b"\x00" * 8
        album_art[title] = art
        album_tracks[title] = []
        for track_index in (1, 2):
            name = f"{album_index:02d}-{track_index:02d}.flac"
            write_flac_with_picture(
                flat_dir / name,
                {
                    "TITLE": f"Track {album_index}-{track_index}",
                    "ARTIST": "Flat Artist",
                    "ALBUMARTIST": "Flat Artist",
                    "ALBUM": title,
                    "TRACKNUMBER": str(track_index),
                    "MUSICBRAINZ_TRACKID": f"flat-rec-{album_index}-{track_index}",
                },
                art,
            )
            album_tracks[title].append(f"Flat/{name}")
    (flat_dir / "cover.jpg").write_bytes(b"\xff\xd8\xffshared-sidecar")

    fake_mb = FakeMusicBrainzProvider()
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )

    original_scandir = os.scandir
    scanned: list[str] = []

    def counting_scandir(path: Any) -> Any:
        scanned.append(os.fspath(path))
        return original_scandir(path)

    original_mutagen_file = library.MutagenFile
    mutagen_opens = 0

    def counting_mutagen_file(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutagen_opens
        mutagen_opens += 1
        return original_mutagen_file(path, *args, **kwargs)

    original_embedded = artwork._embedded_picture
    embedded_probes = 0

    def counting_embedded(fd: int, suffix: str, file_size: int) -> bytes | None:
        nonlocal embedded_probes
        embedded_probes += 1
        return original_embedded(fd, suffix, file_size)

    monkeypatch.setattr(library, "MutagenFile", counting_mutagen_file)
    monkeypatch.setattr(artwork, "_embedded_picture", counting_embedded)
    monkeypatch.setattr(os, "scandir", counting_scandir)

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})
        run_job(factory, job_id, settings)
        assert mutagen_opens <= 3 * 50
        assert embedded_probes == 50
        library_scans = Counter(
            path
            for path in scanned
            if path in {str(library_root.resolve()), str(flat_dir.resolve())}
        )
        assert library_scans == Counter(
            {str(library_root.resolve()): 1, str(flat_dir.resolve()): 1}
        )
        with factory() as db:
            albums = db.scalars(
                select(Album)
                .where(Album.title.like("Flat Album %"))
                .order_by(Album.id)
            ).all()
            assert len(albums) == 50
            for album in albums:
                local_art = album.extra["local_art"]
                assert local_art["source"] == "embedded"
                assert local_art["file"] in album_tracks[album.title]
                loaded = load_local_art(library_root, album, local_art)
                assert loaded is not None
                assert loaded[0] == album_art[album.title]


def test_import_pause_checkpoints_progress_and_resumes(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "library"
    for index, name in enumerate(("Alpha", "Beta"), start=1):
        write_flac(
            library_root / "Pause Artist" / "Pause Album" / f"{index:02d} - {name}.flac",
            {
                "TITLE": name,
                "ARTIST": "Pause Artist",
                "ALBUMARTIST": "Pause Artist",
                "ALBUM": "Pause Album",
                "TRACKNUMBER": str(index),
                "ISRC": f"USPAU240000{index}",
            },
        )
    cover_path = library_root / "Pause Artist" / "Pause Album" / "cover.jpg"
    cover_path.write_bytes(b"\xff\xd8\xffpause-cover")
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "import", {})

        class PausingMusicBrainz(FakeMusicBrainzProvider):
            def __init__(self) -> None:
                super().__init__(
                    recordings_by_isrc={
                        "USPAU2400001": "pause-mbid-1",
                        "USPAU2400002": "pause-mbid-2",
                    }
                )
                self.paused = False

            def match_recording(self, **kwargs: Any) -> Any:
                result = super().match_recording(**kwargs)
                if not self.paused:
                    self.paused = True
                    with factory() as other:
                        row = other.get(Job, job_id)
                        assert row is not None
                        row.status = "paused"
                        other.commit()
                return result

        pausing_mb = PausingMusicBrainz()
        monkeypatch.setattr(
            library, "musicbrainz_provider_for", lambda db, settings: pausing_mb
        )

        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "paused"
            assert job.progress == 50
            assert db.scalar(select(func.count(Track.id))) == 1
            album = db.scalar(select(Album))
            assert album is not None
            assert "local_art" not in (album.extra or {})

            job.status = "running"
            db.commit()

        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            assert db.scalar(select(func.count(Track.id))) == 2
            album = db.scalar(select(Album))
            assert album is not None
            local_art = album.extra["local_art"]
            assert local_art["source"] == "file"
            assert local_art["name"] == "cover.jpg"


def test_download_selects_edition_runs_mock_pipeline_updates_db_and_skips_completed(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    albums: list[dict[str, Any]] = [
        {
            "id": "8001",
            "title": "Shared Title",
            "artist": "Download Artist",
            "artist_id": "7001",
            "cover": None,
            "date": "2020-01-01",
            "kind": "album",
            "year": 2020,
            "barcode": "0123456789012",
            "explicit": False,
            "quality": "LOSSLESS",
            "immersive": False,
            "deluxe": False,
            "complete": True,
            "tracks": [
                {
                    "id": "9001",
                    "title": "Standard Only",
                    "artist": "Download Artist",
                    "artists": ["Download Artist"],
                    "disc": 1,
                    "discs": 1,
                    "track": 1,
                    "isrc": "USSTD2400001",
                }
            ],
        },
        {
            "id": "8002",
            "title": "Shared Title",
            "artist": "Download Artist",
            "artist_id": "7001",
            "cover": "https://example.test/cover.jpg",
            "date": "2021-02-03",
            "kind": "album",
            "year": 2021,
            "barcode": "0123456789012",
            "explicit": True,
            "quality": "HI_RES_LOSSLESS",
            "immersive": False,
            "deluxe": True,
            "complete": True,
            "tracks": [
                {
                    "id": "9002",
                    "title": "Deluxe One",
                    "artist": "Download Artist",
                    "artists": ["Download Artist"],
                    "disc": 1,
                    "discs": 1,
                    "track": 1,
                    "isrc": "USDEL2400001",
                },
                {
                    "id": "9003",
                    "title": "Deluxe Two",
                    "artist": "Download Artist",
                    "artists": ["Download Artist", "Guest"],
                    "disc": 1,
                    "discs": 1,
                    "track": 2,
                    "isrc": "USDEL2400002",
                },
            ],
        },
        {
            "id": "8003",
            "title": "Other Title",
            "artist": "Download Artist",
            "artist_id": "7001",
            "cover": None,
            "date": "2022-02-02",
            "kind": "album",
            "year": 2022,
            "barcode": "0123456789012",
            "explicit": True,
            "quality": "HI_RES_LOSSLESS",
            "immersive": False,
            "deluxe": True,
            "complete": True,
            "tracks": [
                {
                    "id": "9004",
                    "title": "Other",
                    "artist": "Download Artist",
                    "artists": ["Download Artist"],
                    "disc": 1,
                    "discs": 1,
                    "track": 1,
                    "isrc": "USOTH2400001",
                }
            ],
        },
    ]
    source = FakeSourceProvider(
        artists=[{"id": "7001", "name": "Download Artist"}],
        albums=albums,
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USDEL2400001": "rec-deluxe-1",
            "USDEL2400002": "rec-deluxe-2",
        },
        releases_by_barcode={"0123456789012": "release-mbid-download"},
    )

    class FakePlexLibrary:
        def __init__(self) -> None:
            self.scanned: list[Path] = []
            self.confirmed: list[tuple[Path, str, str | None]] = []

        def scan_album(self, path: Path) -> None:
            self.scanned.append(Path(path))

        def confirm_album(
            self, path: Path, *, title: str, artist: str | None = None
        ) -> bool:
            self.confirmed.append((Path(path), title, artist))
            return True

    fake_plex = FakePlexLibrary()
    processed: list[tuple[Path, dict[str, Any], bytes | None]] = []
    published: list[tuple[Path, Path]] = []

    def fake_process_track(
        source_file: Path,
        target: Path,
        metadata: dict[str, Any],
        cover: bytes | None = None,
    ) -> None:
        assert Path(source_file).is_file()
        write_flac(
            Path(target),
            {
                "TITLE": metadata["title"],
                "ALBUM": metadata["album"],
                "ALBUMARTIST": metadata["albumartist"],
                "ARTIST": metadata["artist"],
                "ISRC": metadata["isrc"],
                "TIDAL_TRACK_ID": metadata["tidal_track_id"],
            },
        )
        if cover is not None:
            (Path(target).parent / "cover.jpg").write_bytes(cover)
        processed.append((Path(target), dict(metadata), cover))

    def fake_publish_album(staged: Path, destination: Path) -> None:
        assert Path(staged).is_dir()
        assert not Path(destination).exists()
        shutil.copytree(staged, destination)
        published.append((Path(staged), Path(destination)))

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(
        library, "plex_library_provider_for", lambda settings: fake_plex
    )
    monkeypatch.setattr(library, "_fetch_cover", lambda db, url, settings: b"\xff\xd8\xffcover")
    monkeypatch.setattr(library, "process_track", fake_process_track)
    monkeypatch.setattr(library, "publish_album", fake_publish_album)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
        plex_url="http://plex.test",
        plex_token="plex-token",
        plex_section="Music",
    )

    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "8001"})
        run_job(factory, job_id, settings)

        assert [track_id for track_id, _path in source.downloads] == ["9002", "9003"]
        assert len(processed) == 2
        assert len(published) == 1
        album_folder = library_root / "Download Artist" / "Shared Title (2021)"
        assert published[0][1] == album_folder.resolve()
        assert (album_folder / "01 - Deluxe One.flac").is_file()
        assert (album_folder / "02 - Deluxe Two.flac").is_file()
        assert (album_folder / "cover.jpg").read_bytes() == b"\xff\xd8\xffcover"
        assert not any(p.name.startswith(".job-") for p in staging_root.iterdir())

        first_target, first_metadata, first_cover = processed[0]
        assert first_target.name == "01 - Deluxe One.flac"
        assert first_cover == b"\xff\xd8\xffcover"
        assert first_metadata["albumartist"] == "Download Artist"
        assert first_metadata["album"] == "Shared Title"
        assert first_metadata["year"] == 2021
        assert first_metadata["disc"] == 1
        assert first_metadata["discs"] == 1
        assert first_metadata["track"] == 1
        assert first_metadata["title"] == "Deluxe One"
        assert first_metadata["artist"] == "Download Artist"
        assert first_metadata["artists"] == ["Download Artist"]
        assert first_metadata["isrc"] == "USDEL2400001"
        assert first_metadata["barcode"] == "0123456789012"
        assert first_metadata["explicit"] is True
        assert first_metadata["compilation"] is False
        assert first_metadata["tidal_track_id"] == "9002"
        assert first_metadata["tidal_album_id"] == "8002"
        assert first_metadata["musicbrainz_albumid"] == "release-mbid-download"
        assert first_metadata["musicbrainz_recordingid"] == "rec-deluxe-1"
        assert first_metadata["musicbrainz_trackid"] == "rec-deluxe-1"
        second_metadata = processed[1][1]
        assert second_metadata["artists"] == ["Download Artist", "Guest"]
        assert second_metadata["musicbrainz_recordingid"] == "rec-deluxe-2"

        assert len(fake_plex.scanned) == 1
        assert fake_plex.scanned[0] == album_folder.resolve()
        assert fake_plex.confirmed == [
            (album_folder.resolve(), "Shared Title", "Download Artist")
        ]

        with factory() as db:
            artist = db.scalar(select(Artist).where(Artist.tidal_id == "7001"))
            assert artist is not None
            assert artist.name == "Download Artist"
            album = db.scalar(select(Album).where(Album.tidal_id == "8002"))
            assert album is not None
            assert album.artist_id == artist.id
            assert album.title == "Shared Title"
            assert album.mbid == "release-mbid-download"
            assert album.release_date == date(2021, 2, 3)
            assert album.kind == "album"
            assert album.status == "owned"
            assert album.cover == "https://example.test/cover.jpg"
            assert album.extra["quality"] == "HI_RES_LOSSLESS"
            assert album.extra["explicit"] is True
            assert album.extra["plex_confirmed"] is True
            local_art = album.extra["local_art"]
            assert local_art["source"] == "file"
            assert local_art["name"] == "cover.jpg"

            tracks = db.scalars(
                select(Track).where(Track.album_id == album.id).order_by(Track.path)
            ).all()
            assert len(tracks) == 2
            assert [track.path for track in tracks] == [
                "Download Artist/Shared Title (2021)/01 - Deluxe One.flac",
                "Download Artist/Shared Title (2021)/02 - Deluxe Two.flac",
            ]
            assert tracks[0].mbid == "rec-deluxe-1"
            assert tracks[0].confidence == 0.95
            assert tracks[0].extra["tidal_id"] == "9002"
            assert tracks[0].extra["tidal_album_id"] == "8002"
            assert tracks[0].extra["track_number"] == 1
            assert tracks[0].extra["quality"] == "HI_RES_LOSSLESS"
            assert tracks[0].extra["metadata"]["musicbrainz_albumid"] == "release-mbid-download"

            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100

        # Re-running the same download skips the completed album without touching TIDAL.
        source.downloads.clear()
        processed.clear()
        published.clear()
        second_job = create_job(factory, "download", {"tidal_id": "8001"})
        run_job(factory, second_job, settings)
        assert source.downloads == []
        assert processed == []
        assert published == []
        with migrated_factory(fresh_db_url) as check_factory:
            with check_factory() as db:
                assert db.scalar(select(func.count(Album.id))) == 1
                assert db.scalar(select(func.count(Track.id))) == 2
                job = db.get(Job, second_job)
                assert job is not None
                assert job.progress == 100

        # Downloads disabled is a no-op.
        disabled_settings = settings_factory(
            database_url=fresh_db_url,
            library_path=str(library_root),
            staging_path=str(staging_root),
            downloads_enabled=False,
        )
        disabled_job = create_job(factory, "download", {"tidal_id": "8001"})
        monkeypatch.setattr(
            library,
            "source_for",
            lambda db, settings: (_ for _ in ()).throw(AssertionError("must not call")),
        )
        run_job(factory, disabled_job, disabled_settings)
        with factory() as db:
            job = db.get(Job, disabled_job)
            assert job is not None
            assert job.progress == 0


@pytest.mark.parametrize("kind", ["local_path", "private_host"])
def test_artwork_rejection_continues_without_cover_and_warns(
    kind: str,
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_cover = tmp_path / "local-cover.jpg"
    local_cover.write_bytes(b"local-cover")
    if kind == "local_path":
        cover = str(local_cover)
    else:
        cover = "https://resources.tidal.com/images/cover.jpg?token=secret-token"
        monkeypatch.setattr(
            fetch_module, "resolve_host", lambda host, port: ("127.0.0.1",)
        )
    source = CompletingSource([single_track_album(cover=cover)])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSIN2400001": "rec-single-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})
        run_job(factory, job_id, settings)

        album_dir = library_root / "Single Artist" / "Single Album (2022)"
        assert (album_dir / "01 - Single Song.flac").is_file()
        assert not (album_dir / "cover.jpg").exists()
        assert not (album_dir / "cover.png").exists()
        assert list(staging_root.iterdir()) == []
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            warnings = job_warnings(job)
            assert len(warnings) == 1
            assert warnings[0].startswith("Cover artwork unavailable: ")
            text = " ".join(warnings)
            assert "secret-token" not in text
            assert "token=" not in text


def test_download_recovers_aside_album_and_replaces_it(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource([single_track_album()])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSIN2400001": "rec-single-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    destination = library_root / "Single Artist" / "Single Album (2022)"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})
        op_id = f"job{job_id}"
        digest = hashlib.sha1(
            destination.name.encode("utf-8")
        ).hexdigest()[:12]
        aside = destination.parent / f".mb-replace-{op_id}-{digest}"
        intent = aside.with_name(aside.name + ".json")
        destination.rename(aside)
        intent.write_text(
            json.dumps(
                {
                    "op_id": op_id,
                    "destination": destination.name,
                    "state": "aside",
                }
            ),
            encoding="utf-8",
        )

        run_job(factory, job_id, settings)

        assert (destination / "01 - Single Song.flac").is_file()
        assert not (destination / "old.flac").exists()
        assert not aside.exists()
        assert not intent.exists()
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
        recycle_entries = [
            entry
            for entry in (library_root / ".recycle").iterdir()
            if entry.name != LOCK_NAME and not entry.name.endswith(".json")
        ]
        assert len(recycle_entries) == 1
        assert (recycle_entries[0] / "old.flac").read_bytes() == b"old-audio"


def test_download_fails_with_warning_on_replace_recovery_conflict(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource([single_track_album()])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSIN2400001": "rec-single-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    destination = library_root / "Single Artist" / "Single Album (2022)"
    destination.mkdir(parents=True)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})
        op_id = f"job{job_id}"
        digest = hashlib.sha1(
            destination.name.encode("utf-8")
        ).hexdigest()[:12]
        aside = destination.parent / f".mb-replace-{op_id}-{digest}"
        aside.mkdir()
        (aside / "old.flac").write_bytes(b"old-audio")
        intent = aside.with_name(aside.name + ".json")
        intent.write_text(
            json.dumps(
                {
                    "op_id": op_id,
                    "destination": destination.name,
                    "state": "placed",
                }
            ),
            encoding="utf-8",
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.attempts = dispatch.MAX_ATTEMPTS - 1
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        assert dispatch.run_next(settings) is True

        assert list(destination.iterdir()) == []
        assert (aside / "old.flac").read_bytes() == b"old-audio"
        assert intent.is_file()
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "failed"
            warnings = job_warnings(job)
            assert any(
                "Cannot recover placed album" in warning for warning in warnings
            )


def test_incomplete_album_fails_without_owning_tracks(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource([single_track_album()], complete=False)
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSIN2400001": "rec-single-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})
        with pytest.raises(library.LibraryJobError, match="incomplete"):
            run_job(factory, job_id, settings)

        assert source.downloads == []
        with factory() as db:
            assert db.scalar(select(func.count(Album.id))) == 0
            assert db.scalar(select(func.count(Track.id))) == 0
        assert list(library_root.rglob("*.flac")) == []


def test_cancel_before_publish_leaves_library_untouched_and_cleans_staging(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource([single_track_album()])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSIN2400001": "rec-single-1"}
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})

        def cancelling_process_track(
            source_file: Path,
            target: Path,
            metadata: dict[str, Any],
            cover: bytes | None = None,
        ) -> None:
            write_processed_flac(source_file, target, metadata, cover)
            with factory() as other:
                row = other.get(Job, job_id)
                assert row is not None
                row.status = "cancelled"
                other.commit()

        monkeypatch.setattr(library, "source_for", lambda db, settings: source)
        monkeypatch.setattr(
            library, "musicbrainz_provider_for", lambda db, settings: fake_mb
        )
        monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
        monkeypatch.setattr(library, "process_track", cancelling_process_track)

        with pytest.raises(JobStopped) as excinfo:
            run_job(factory, job_id, settings)
        assert excinfo.value.status == "cancelled"

        assert [track_id for track_id, _path in source.downloads] == ["6001"]
        assert list(library_root.rglob("*.flac")) == []
        assert not (library_root / ".recycle").exists()
        assert list(staging_root.iterdir()) == []
        with factory() as db:
            assert db.scalar(select(func.count(Album.id))) == 0
            assert db.scalar(select(func.count(Track.id))) == 0
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "cancelled"


def test_mismatched_existing_file_is_redownloaded_and_swapped_to_recycle(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource(
        [
            single_track_album(
                title="Repair Album",
                artist="Repair Artist",
                track_title="Repair Song",
                isrc="USREP2400001",
            )
        ]
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USREP2400001": "repair-mbid-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Repair Artist" / "Repair Album (2022)"
    existing = album_dir / "01 - Repair Song.flac"
    write_flac(
        existing,
        {
            "TITLE": "Old Song",
            "ALBUM": "Repair Album",
            "ALBUMARTIST": "Repair Artist",
            "ARTIST": "Repair Artist",
            "ISRC": "USSTALE00001",
            "TIDAL_TRACK_ID": "stale-6001",
        },
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})
        run_job(factory, job_id, settings)

        assert [track_id for track_id, _path in source.downloads] == ["6001"]
        assert list(staging_root.iterdir()) == []
        flac = FLAC(existing)
        assert flac["title"] == ["Repair Song"]
        assert flac["tidal_track_id"] == ["6001"]
        assert flac["isrc"] == ["USREP2400001"]

        recycle_dir = library_root / ".recycle"
        all_entries = [
            entry for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME
        ]
        manifests = [entry for entry in all_entries if entry.name.endswith(".json")]
        recycled = [entry for entry in all_entries if not entry.name.endswith(".json")]
        assert len(recycled) == 1
        assert len(manifests) == 1
        assert manifests[0].name == recycled[0].name + ".json"
        old_file = recycled[0] / "01 - Repair Song.flac"
        assert old_file.is_file()
        old = FLAC(old_file)
        assert old["title"] == ["Old Song"]
        assert old["tidal_track_id"] == ["stale-6001"]


def test_upgrade_job_redownloads_matching_lower_quality_file_and_recycles_old(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource(
        [
            single_track_album(
                title="Upgrade Album",
                artist="Upgrade Artist",
                track_title="Upgrade Song",
                isrc="USUPG2400001",
            )
        ]
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USUPG2400001": "upgrade-mbid-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Upgrade Artist" / "Upgrade Album (2022)"
    existing = album_dir / "01 - Upgrade Song.flac"
    write_flac(
        existing,
        {
            "TITLE": "Upgrade Song",
            "ALBUM": "Upgrade Album",
            "ALBUMARTIST": "Upgrade Artist",
            "ARTIST": "Upgrade Artist",
            "ISRC": "USUPG2400001",
            "TIDAL_TRACK_ID": "6001",
        },
    )
    old_bytes = existing.read_bytes()
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(
            factory, "download", {"tidal_id": "5001"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        assert [track_id for track_id, _path in source.downloads] == ["6001"]
        assert list(staging_root.iterdir()) == []
        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        assert installed["title"] == ["Upgrade Song"]
        assert installed["tidal_track_id"] == ["6001"]

        recycle_dir = library_root / ".recycle"
        all_entries = [
            entry for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME
        ]
        manifests = [entry for entry in all_entries if entry.name.endswith(".json")]
        recycled = [entry for entry in all_entries if not entry.name.endswith(".json")]
        assert len(recycled) == 1
        assert len(manifests) == 1
        assert recycled[0].name.endswith("-01 - Upgrade Song.flac")
        assert recycled[0].read_bytes() == old_bytes
        assert os.stat(existing).st_ino != os.stat(recycled[0]).st_ino
        old = FLAC(recycled[0])
        assert old.info.sample_rate == 44100
        assert old.info.bits_per_sample == 16
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job_warnings(job) == []


def test_non_upgrade_download_reuses_matching_existing_file_without_redownload(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource(
        [
            single_track_album(
                title="Reuse Album",
                artist="Reuse Artist",
                track_title="Reuse Song",
                isrc="USREU2400001",
            )
        ]
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USREU2400001": "reuse-mbid-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Reuse Artist" / "Reuse Album (2022)"
    existing = album_dir / "01 - Reuse Song.flac"
    write_flac(
        existing,
        {
            "TITLE": "Reuse Song",
            "ALBUM": "Reuse Album",
            "ALBUMARTIST": "Reuse Artist",
            "ARTIST": "Reuse Artist",
            "ISRC": "USREU2400001",
            "TIDAL_TRACK_ID": "6001",
            "COMMENT": "existing-copy",
        },
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})
        run_job(factory, job_id, settings)

        assert source.downloads == []
        assert list(staging_root.iterdir()) == []
        installed = FLAC(existing)
        assert installed["comment"] == ["existing-copy"]
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job_warnings(job) == []


def test_upgrade_not_better_keeps_old_file_and_recycles_new_staging(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource(
        [
            single_track_album(
                title="Keep Album",
                artist="Keep Artist",
                track_title="Keep Song",
                isrc="USKEP2400001",
            )
        ]
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USKEP2400001": "keep-mbid-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Keep Artist" / "Keep Album (2022)"
    existing = album_dir / "01 - Keep Song.flac"
    write_hi_res_flac(
        existing,
        {
            "TITLE": "Keep Song",
            "ALBUM": "Keep Album",
            "ALBUMARTIST": "Keep Artist",
            "ARTIST": "Keep Artist",
            "ISRC": "USKEP2400001",
            "TIDAL_TRACK_ID": "6001",
            "COMMENT": "old-hi-res",
        },
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(
            factory, "download", {"tidal_id": "5001"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        assert [track_id for track_id, _path in source.downloads] == ["6001"]
        assert list(staging_root.iterdir()) == []
        kept = FLAC(existing)
        assert kept.info.sample_rate == 96000
        assert kept.info.bits_per_sample == 24
        assert kept["comment"] == ["old-hi-res"]

        recycle_dir = library_root / ".recycle"
        all_entries = [
            entry for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME
        ]
        manifests = [entry for entry in all_entries if entry.name.endswith(".json")]
        recycled = [entry for entry in all_entries if not entry.name.endswith(".json")]
        assert len(recycled) == 1
        assert len(manifests) == 1
        rejected_file = recycled[0] / "01 - Keep Song.flac"
        assert rejected_file.is_file()
        rejected = FLAC(rejected_file)
        assert rejected.info.sample_rate == 44100
        assert rejected.info.bits_per_sample == 16
        assert "comment" not in rejected

        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            warnings = job_warnings(job)
            assert len(warnings) == 1
            assert "Upgrade kept existing file" in warnings[0]
            assert "not better" in warnings[0]


@pytest.mark.parametrize("case", ["missing_track", "extra_track"])
def test_upgrade_changed_edition_track_count_keeps_existing_album(
    case: str,
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5602",
        title="Edition Risk Album",
        artist="Edition Risk Artist",
        track_id="6602",
        track_title="Kept Song",
        isrc="USRIS2400001",
    )
    if case == "extra_track":
        album["tracks"].append(
            {
                "id": "6603",
                "title": "Added Song",
                "artist": "Edition Risk Artist",
                "artists": ["Edition Risk Artist"],
                "disc": 1,
                "discs": 1,
                "track": 2,
                "isrc": "USRIS2400002",
            }
        )
        album["track_count"] = 2
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USRIS2400001": "rec-risk-1",
            "USRIS2400002": "rec-risk-2",
        }
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Edition Risk Artist" / "Edition Risk Album (2022)"
    first = album_dir / "01 - Kept Song.flac"
    write_flac(
        first,
        {
            "TITLE": "Kept Song",
            "ALBUM": "Edition Risk Album",
            "ALBUMARTIST": "Edition Risk Artist",
            "ARTIST": "Edition Risk Artist",
            "ISRC": "USRIS2400001",
            "TIDAL_TRACK_ID": "6602",
            "COMMENT": "old-first",
        },
    )
    second: Path | None = None
    if case == "missing_track":
        second = album_dir / "02 - Legacy Song.flac"
        write_flac(
            second,
            {
                "TITLE": "Legacy Song",
                "ALBUM": "Edition Risk Album",
                "ALBUMARTIST": "Edition Risk Artist",
                "ARTIST": "Edition Risk Artist",
                "ISRC": "USRIS2400009",
                "TIDAL_TRACK_ID": "6699",
                "COMMENT": "old-second",
            },
        )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(
            factory, "download", {"tidal_id": "5602"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        kept = FLAC(first)
        assert kept.info.sample_rate == 44100
        assert kept["comment"] == ["old-first"]
        if second is not None:
            legacy = FLAC(second)
            assert legacy.info.sample_rate == 44100
            assert legacy["comment"] == ["old-second"]
        if case == "extra_track":
            assert not (album_dir / "02 - Added Song.flac").exists()
        recycle_dir = library_root / ".recycle"
        entries = [entry for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME]
        assert len([entry for entry in entries if not entry.name.endswith(".json")]) == 1
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job_warnings(job)
            assert "kept existing album" in job_warnings(job)[0]


def test_upgrade_unreadable_original_keeps_existing_album(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5603",
        title="Broken Album",
        artist="Broken Artist",
        track_id="6604",
        track_title="Broken Song",
        isrc="USBRO2400001",
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USBRO2400001": "rec-broken-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Broken Artist" / "Broken Album (2022)"
    album_dir.mkdir(parents=True, exist_ok=True)
    existing = album_dir / "01 - Broken Song.flac"
    existing.write_bytes(b"not audio")
    rel_path = "Broken Artist/Broken Album (2022)/01 - Broken Song.flac"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(name="Broken Artist", tidal_id="7001", extra={})
            db.add(artist)
            db.flush()
            album_row = Album(
                artist_id=artist.id,
                title="Broken Album",
                tidal_id="5603",
                extra={"quality": "OLD"},
            )
            db.add(album_row)
            db.flush()
            db.add(
                Track(
                    album_id=album_row.id,
                    title="Broken Song",
                    path=rel_path,
                    isrc="USBRO2400001",
                    mbid="rec-broken-1",
                    confidence=0.95,
                    extra={
                        "tidal_id": "6604",
                        "track_number": 1,
                        "disc_number": 1,
                        "quality": "OLD",
                        "metadata": {},
                    },
                )
            )
            db.commit()
        job_id = create_job(
            factory, "download", {"tidal_id": "5603"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        assert existing.read_bytes() == b"not audio"
        recycle_dir = library_root / ".recycle"
        entries = [entry for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME]
        assert len([entry for entry in entries if not entry.name.endswith(".json")]) == 1
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job_warnings(job)
            assert "could not be read" in " ".join(job_warnings(job))
            track = db.scalar(select(Track).where(Track.path == rel_path))
            assert track is not None
            assert track.extra["quality"] == "OLD"


def test_upgrade_mixed_replaces_only_better_track_and_recycles_old(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5604", title="Mixed Album", artist="Mixed Artist")
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USPAC2200001": "rec-mixed-1",
            "USPAC2200002": "rec-mixed-2",
        }
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Mixed Artist" / "Mixed Album (2022)"
    first = album_dir / "01 - First Song.flac"
    second = album_dir / "02 - Second Song.flac"
    write_hi_res_flac(
        first,
        {
            "TITLE": "First Song",
            "ALBUM": "Mixed Album",
            "ALBUMARTIST": "Mixed Artist",
            "ARTIST": "Mixed Artist",
            "ISRC": "USPAC2200001",
            "TIDAL_TRACK_ID": "6101",
            "COMMENT": "old-hi-res",
        },
    )
    write_flac(
        second,
        {
            "TITLE": "Second Song",
            "ALBUM": "Mixed Album",
            "ALBUMARTIST": "Mixed Artist",
            "ARTIST": "Mixed Artist",
            "ISRC": "USPAC2200002",
            "TIDAL_TRACK_ID": "6102",
            "COMMENT": "old-lo-res",
        },
    )
    rel_first = "Mixed Artist/Mixed Album (2022)/01 - First Song.flac"
    rel_second = "Mixed Artist/Mixed Album (2022)/02 - Second Song.flac"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(name="Mixed Artist", tidal_id="7001", extra={})
            db.add(artist)
            db.flush()
            album_row = Album(
                artist_id=artist.id,
                title="Mixed Album",
                tidal_id="5604",
                extra={"quality": "OLD-ALBUM"},
            )
            db.add(album_row)
            db.flush()
            db.add_all(
                [
                    Track(
                        album_id=album_row.id,
                        title="Old First",
                        path=rel_first,
                        isrc="USPAC2200001",
                        mbid="rec-mixed-1",
                        confidence=0.95,
                        extra={
                            "tidal_id": "6101",
                            "track_number": 1,
                            "disc_number": 1,
                            "quality": "OLD-HI",
                            "metadata": {},
                        },
                    ),
                    Track(
                        album_id=album_row.id,
                        title="Old Second",
                        path=rel_second,
                        isrc="USPAC2200002",
                        mbid="rec-mixed-2",
                        confidence=0.95,
                        extra={
                            "tidal_id": "6102",
                            "track_number": 2,
                            "disc_number": 1,
                            "quality": "OLD-LO",
                            "metadata": {},
                        },
                    ),
                ]
            )
            db.commit()
        job_id = create_job(
            factory, "download", {"tidal_id": "5604"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        kept = FLAC(first)
        assert kept.info.sample_rate == 96000
        assert kept["comment"] == ["old-hi-res"]
        installed = FLAC(second)
        assert installed.info.sample_rate == 96000
        assert installed["tidal_track_id"] == ["6102"]
        assert "comment" not in installed

        recycle_dir = library_root / ".recycle"
        entries = [entry for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME]
        manifests = [entry for entry in entries if entry.name.endswith(".json")]
        recycled = [entry for entry in entries if not entry.name.endswith(".json")]
        assert len(manifests) == 1
        assert len(recycled) == 1
        assert recycled[0].is_file()
        old_second = FLAC(recycled[0])
        assert old_second.info.sample_rate == 44100
        assert old_second["isrc"] == ["USPAC2200002"]

        with factory() as db:
            first_row = db.scalar(select(Track).where(Track.path == rel_first))
            second_row = db.scalar(select(Track).where(Track.path == rel_second))
            assert first_row is not None
            assert second_row is not None
            assert first_row.title == "Old First"
            assert first_row.extra["quality"] == "OLD-HI"
            assert second_row.title == "Second Song"
            assert second_row.path == rel_second
            assert isinstance(second_row.extra["quality"], dict)
            assert second_row.extra["quality"]["sample_rate"] == 96000
            assert second_row.extra["quality"]["bit_depth"] == 24
            job = db.get(Job, job_id)
            assert job is not None
            warnings = job_warnings(job)
            assert len(warnings) == 1
            assert "Upgrade kept existing file" in warnings[0]
            assert "not better" in warnings[0]


def test_rejected_upgrade_leaves_db_rows_unchanged(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5605",
        title="Reject Album",
        artist="Reject Artist",
        track_id="6605",
        track_title="Reject Song",
        isrc="USREJ2400001",
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USREJ2400001": "rec-reject-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Reject Artist" / "Reject Album (2022)"
    existing = album_dir / "01 - Reject Song.flac"
    write_flac(
        existing,
        {
            "TITLE": "Reject Song",
            "ALBUM": "Reject Album",
            "ALBUMARTIST": "Reject Artist",
            "ARTIST": "Reject Artist",
            "ISRC": "USREJ2400001",
            "TIDAL_TRACK_ID": "6605",
        },
    )
    rel_path = "Reject Artist/Reject Album (2022)/01 - Reject Song.flac"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(name="Reject Artist", tidal_id="7001", extra={"keep": "artist"})
            db.add(artist)
            db.flush()
            album_row = Album(
                artist_id=artist.id,
                title="Reject Album",
                tidal_id="5605",
                extra={"quality": "OLD-ALBUM", "keep": "album"},
            )
            db.add(album_row)
            db.flush()
            track = Track(
                album_id=album_row.id,
                title="Old Title",
                path=rel_path,
                isrc="USREJ2400001",
                mbid="old-mbid",
                confidence=0.7,
                extra={
                    "tidal_id": "6605",
                    "track_number": 1,
                    "disc_number": 1,
                    "quality": "OLD-TRACK",
                    "metadata": {"TITLE": ["Old Title"]},
                },
            )
            release = Release(
                artist_id=artist.id,
                title="Reject Album",
                source="tidal",
                tidal_id="5605",
                status="queued",
            )
            db.add_all([track, release])
            db.commit()
            artist_id = int(artist.id)
            album_row_id = int(album_row.id)
            track_id = int(track.id)
            release_id = int(release.id)
        job_id = create_job(
            factory, "download", {"tidal_id": "5605"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        kept = FLAC(existing)
        assert kept.info.sample_rate == 44100
        with factory() as db:
            artist_row = db.get(Artist, artist_id)
            album_check = db.get(Album, album_row_id)
            track_row = db.get(Track, track_id)
            release_row = db.get(Release, release_id)
            assert artist_row is not None
            assert album_check is not None
            assert track_row is not None
            assert release_row is not None
            assert artist_row.name == "Reject Artist"
            assert artist_row.extra == {"keep": "artist"}
            assert album_check.title == "Reject Album"
            assert album_check.extra == {"quality": "OLD-ALBUM", "keep": "album"}
            assert track_row.title == "Old Title"
            assert track_row.path == rel_path
            assert track_row.mbid == "old-mbid"
            assert track_row.confidence == 0.7
            assert track_row.extra["quality"] == "OLD-TRACK"
            assert track_row.extra["metadata"] == {"TITLE": ["Old Title"]}
            assert release_row.status == "queued"
            assert db.scalar(select(func.count(Track.id))) == 1
            job = db.get(Job, job_id)
            assert job is not None
            assert job_warnings(job)


def test_concurrent_album_lock_holder_blocks_upgrade_swap(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5606",
        title="Lock Album",
        artist="Lock Artist",
        track_id="6606",
        track_title="Lock Song",
        isrc="USLCK2400001",
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USLCK2400001": "rec-lock-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Lock Artist" / "Lock Album (2022)"
    existing = album_dir / "01 - Lock Song.flac"
    write_flac(
        existing,
        {
            "TITLE": "Lock Song",
            "ALBUM": "Lock Album",
            "ALBUMARTIST": "Lock Artist",
            "ARTIST": "Lock Artist",
            "ISRC": "USLCK2400001",
            "TIDAL_TRACK_ID": "6606",
            "COMMENT": "old-lo-res",
        },
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    staged = threading.Event()
    errors: list[BaseException] = []

    def signaling_process_track(
        source_file: Path,
        target: Path,
        metadata: dict[str, Any],
        cover: bytes | None = None,
    ) -> None:
        write_hi_res_processed_flac(source_file, target, metadata, cover)
        staged.set()

    monkeypatch.setattr(library, "process_track", signaling_process_track)
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(
            factory, "download", {"tidal_id": "5606"}, extra={"upgrade": True}
        )

        def run_in_thread() -> None:
            try:
                run_job(factory, job_id, settings)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        with factory() as holder_db:
            album_lock(holder_db, "Lock Artist/Lock Album (2022)")
            thread = threading.Thread(target=run_in_thread)
            thread.start()
            assert staged.wait(10)
            thread.join(timeout=0.5)
            assert thread.is_alive()
            assert FLAC(existing).info.sample_rate == 44100
            assert FLAC(existing)["comment"] == ["old-lo-res"]
            holder_db.rollback()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert errors == []
        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert installed["tidal_track_id"] == ["6606"]
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job_warnings(job) == []


def _seed_upgrade_partial_album(
    factory: sessionmaker[Session],
    library_root: Path,
    *,
    album_id: str,
    title: str,
    artist: str,
    first_rel: str,
    second_rel: str,
) -> tuple[int, int]:
    with factory() as db:
        artist_row = Artist(name=artist, tidal_id="7001", extra={})
        db.add(artist_row)
        db.flush()
        album_row = Album(
            artist_id=artist_row.id,
            title=title,
            tidal_id=album_id,
            extra={"quality": "OLD-ALBUM"},
        )
        db.add(album_row)
        db.flush()
        first = Track(
            album_id=album_row.id,
            title="Old First",
            path=first_rel,
            isrc="USPAC2200001",
            mbid=None,
            confidence=0.95,
            extra={
                "tidal_id": "6101",
                "track_number": 1,
                "disc_number": 1,
                "quality": "OLD-LO",
                "metadata": {},
            },
        )
        second = Track(
            album_id=album_row.id,
            title="Old Second",
            path=second_rel,
            isrc="USPAC2200002",
            mbid=None,
            confidence=0.95,
            extra={
                "tidal_id": "6102",
                "track_number": 2,
                "disc_number": 1,
                "quality": "OLD-HI",
                "metadata": {},
            },
        )
        db.add_all([first, second])
        db.commit()
        return int(first.id), int(second.id)


def _seed_upgrade_single_album(
    factory: sessionmaker[Session],
    *,
    album_id: str,
    title: str,
    artist: str,
    isrc: str,
    rel_path: str,
    tidal_track_id: str,
) -> int:
    with factory() as db:
        artist_row = Artist(name=artist, tidal_id="7001", extra={})
        db.add(artist_row)
        db.flush()
        album_row = Album(
            artist_id=artist_row.id,
            title=title,
            tidal_id=album_id,
            extra={"quality": "OLD-ALBUM"},
        )
        db.add(album_row)
        db.flush()
        track = Track(
            album_id=album_row.id,
            title=f"Old {title}",
            path=rel_path,
            isrc=isrc,
            mbid=None,
            confidence=0.9,
            extra={
                "tidal_id": tidal_track_id,
                "track_number": 1,
                "disc_number": 1,
                "quality": "OLD-LO",
                "metadata": {},
            },
        )
        db.add(track)
        db.commit()
        return int(track.id)


def _write_single_upgrade_existing(
    path: Path,
    *,
    title: str,
    album: str,
    artist: str,
    isrc: str,
    tidal_track_id: str,
    comment: str = "old-lo-res",
) -> None:
    write_flac(
        path,
        {
            "TITLE": title,
            "ALBUM": album,
            "ALBUMARTIST": artist,
            "ARTIST": artist,
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "ISRC": isrc,
            "TIDAL_TRACK_ID": tidal_track_id,
            "COMMENT": comment,
        },
    )


def _install_single_upgrade_doubles(
    monkeypatch: pytest.MonkeyPatch,
    *,
    album_id: str,
    title: str,
    artist: str,
    track_id: str,
    track_title: str,
    isrc: str,
    mbid: str,
) -> CompletingSource:
    album = single_track_album(
        album_id=album_id,
        title=title,
        artist=artist,
        track_id=track_id,
        track_title=track_title,
        isrc=isrc,
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(recordings_by_isrc={isrc: mbid})
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)
    return source


def _write_upgrade_partial_existing(
    album_dir: Path,
    first: Path,
    second: Path,
) -> None:
    write_flac(
        first,
        {
            "TITLE": "Legacy First",
            "ALBUM": "Mixed Album",
            "ALBUMARTIST": "Mixed Artist",
            "ARTIST": "Mixed Artist",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "ISRC": "USPAC2200001",
            "TIDAL_TRACK_ID": "6101",
            "COMMENT": "old-lo-res",
        },
    )
    write_hi_res_flac(
        second,
        {
            "TITLE": "Second Song",
            "ALBUM": "Mixed Album",
            "ALBUMARTIST": "Mixed Artist",
            "ARTIST": "Mixed Artist",
            "TRACKNUMBER": "2",
            "DISCNUMBER": "1",
            "ISRC": "USPAC2200002",
            "TIDAL_TRACK_ID": "6102",
            "COMMENT": "old-hi-res",
        },
    )


def _install_upgrade_partial_doubles(
    monkeypatch: pytest.MonkeyPatch,
    album: dict[str, Any],
) -> CompletingSource:
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USPAC2200001": "rec-mixed-1",
            "USPAC2200002": "rec-mixed-2",
        }
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)
    return source


def test_upgrade_partial_renamed_track_installs_at_existing_path_and_updates_row(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5607", title="Rename Album", artist="Rename Artist")
    _install_upgrade_partial_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_relative = "Rename Artist/Rename Album (2022)"
    album_dir = library_root / "Rename Artist" / "Rename Album (2022)"
    first_rel = f"{album_relative}/01 - Legacy First.flac"
    second_rel = f"{album_relative}/02 - Second Song.flac"
    first = library_root / first_rel
    second = library_root / second_rel
    _write_upgrade_partial_existing(album_dir, first, second)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        first_id, second_id = _seed_upgrade_partial_album(
            factory,
            library_root,
            album_id="5607",
            title="Rename Album",
            artist="Rename Artist",
            first_rel=first_rel,
            second_rel=second_rel,
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5607"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        assert not (album_dir / "01 - First Song.flac").exists()
        installed = FLAC(first)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        kept = FLAC(second)
        assert kept["comment"] == ["old-hi-res"]
        with factory() as db:
            rows = db.scalars(select(Track).order_by(Track.id)).all()
            assert len(rows) == 2
            first_row = db.get(Track, first_id)
            second_row = db.get(Track, second_id)
            assert first_row is not None
            assert second_row is not None
            assert first_row.path == first_rel
            assert first_row.title == "First Song"
            assert isinstance(first_row.extra["quality"], dict)
            assert first_row.extra["quality"]["sample_rate"] == 96000
            assert second_row.path == second_rel
            assert second_row.extra["quality"] == "OLD-HI"
            job = db.get(Job, job_id)
            assert job is not None
            warnings = job_warnings(job)
            assert len(warnings) == 1
            assert "not better" in warnings[0]


def test_upgrade_partial_aborts_when_planned_destination_occupied_by_other_track(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(
        album_id="5608", title="Occupied Album", artist="Occupied Artist"
    )
    _install_upgrade_partial_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_relative = "Occupied Artist/Occupied Album (2022)"
    album_dir = library_root / "Occupied Artist" / "Occupied Album (2022)"
    first_rel = f"{album_relative}/legacy/01 - Old First.flac"
    second_rel = f"{album_relative}/01 - First Song.flac"
    first = library_root / first_rel
    second = library_root / second_rel
    _write_upgrade_partial_existing(album_dir, first, second)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        first_id, second_id = _seed_upgrade_partial_album(
            factory,
            library_root,
            album_id="5608",
            title="Occupied Album",
            artist="Occupied Artist",
            first_rel=first_rel,
            second_rel=second_rel,
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5608"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        old_first = FLAC(first)
        assert old_first.info.sample_rate == 44100
        assert old_first["comment"] == ["old-lo-res"]
        kept = FLAC(second)
        assert kept.info.sample_rate == 96000
        assert kept["comment"] == ["old-hi-res"]
        assert not (album_dir / "01 - First Song.flac.keep").exists()
        with factory() as db:
            assert db.scalar(select(func.count(Track.id))) == 2
            first_row = db.get(Track, first_id)
            second_row = db.get(Track, second_id)
            assert first_row is not None
            assert second_row is not None
            assert first_row.path == first_rel
            assert first_row.extra["quality"] == "OLD-LO"
            assert second_row.path == second_rel
            job = db.get(Job, job_id)
            assert job is not None
            assert any(
                "occupied by a different track" in warning
                for warning in job_warnings(job)
            )


def test_upgrade_rejects_isrc_match_with_conflicting_recording_mbid(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5609",
        title="Conflict Album",
        artist="Conflict Artist",
        track_id="6609",
        track_title="Conflict Song",
        isrc="USCNF2400001",
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USCNF2400001": "new-recording-mbid"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    existing = (
        library_root
        / "Conflict Artist"
        / "Conflict Album (2022)"
        / "01 - Conflict Song.flac"
    )
    write_flac(
        existing,
        {
            "TITLE": "Conflict Song",
            "ALBUM": "Conflict Album",
            "ALBUMARTIST": "Conflict Artist",
            "ARTIST": "Conflict Artist",
            "ISRC": "USCNF2400001",
            "MUSICBRAINZ_TRACKID": "old-recording-mbid",
            "TIDAL_TRACK_ID": "6609",
            "COMMENT": "old-lo-res",
        },
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(
            factory, "download", {"tidal_id": "5609"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        kept = FLAC(existing)
        assert kept.info.sample_rate == 44100
        assert kept["comment"] == ["old-lo-res"]
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            warnings = job_warnings(job)
            assert any("recording MBID differs" in warning for warning in warnings)


def test_upgrade_rejects_slot_match_with_conflicting_tidal_track_id(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5610",
        title="Slot Album",
        artist="Slot Artist",
        track_id="6610",
        track_title="Slot Song",
        isrc="USSLT2400001",
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSLT2400001": "slot-recording-mbid"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    existing = (
        library_root / "Slot Artist" / "Slot Album (2022)" / "01 - Slot Song.flac"
    )
    write_flac(
        existing,
        {
            "TITLE": "Slot Song",
            "ALBUM": "Slot Album",
            "ALBUMARTIST": "Slot Artist",
            "ARTIST": "Slot Artist",
            "TRACKNUMBER": "1",
            "DISCNUMBER": "1",
            "TIDAL_TRACK_ID": "stale-6610",
            "COMMENT": "old-lo-res",
        },
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(
            factory, "download", {"tidal_id": "5610"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        kept = FLAC(existing)
        assert kept.info.sample_rate == 44100
        assert kept["comment"] == ["old-lo-res"]
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            warnings = job_warnings(job)
            assert any("TIDAL track id differs" in warning for warning in warnings)


def _install_upgrade_step_failure(
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    existing: Path,
) -> dict[str, bool]:
    flags = {"failed": False}
    if step == "b":
        original_fsync_file = library._fsync_file

        def failing_fsync_file(path: Path) -> None:
            if not flags["failed"] and ".upgrade-" in Path(path).name:
                flags["failed"] = True
                raise OSError(errno.EIO, "temp fsync failed")
            original_fsync_file(path)

        monkeypatch.setattr(library, "_fsync_file", failing_fsync_file)
    elif step == "c":
        original_intent = library._write_recycle_intent

        def failing_intent(
            root: Path,
            op_id: str,
            source: Path,
            **kwargs: Any,
        ) -> Path:
            result = original_intent(root, op_id, source, **kwargs)
            if not flags["failed"]:
                flags["failed"] = True
                raise OSError(errno.EIO, "manifest write failed")
            return result

        monkeypatch.setattr(library, "_write_recycle_intent", failing_intent)
    elif step == "d":
        original_preserve = library.recycle.preserve_copy

        def failing_preserve(*args: Any, **kwargs: Any) -> Path:
            result = original_preserve(*args, **kwargs)
            if not flags["failed"]:
                flags["failed"] = True
                raise OSError(errno.EIO, "preserve copy failed")
            return result

        monkeypatch.setattr(library.recycle, "preserve_copy", failing_preserve)
    elif step == "e_replace":
        original_replace = library.os.replace

        def failing_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
            if (
                not flags["failed"]
                and Path(dst).absolute() == existing.absolute()
                and ".upgrade-" in Path(src).name
            ):
                flags["failed"] = True
                raise OSError(errno.EIO, "replace failed")
            original_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(library.os, "replace", failing_replace)
    elif step == "e_fsync":
        original_replace = library.os.replace
        original_fsync_directory = library._fsync_directory
        state = {"replaced": False}

        def tracking_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
            original_replace(src, dst, *args, **kwargs)
            if (
                Path(dst).absolute() == existing.absolute()
                and ".upgrade-" in Path(src).name
            ):
                state["replaced"] = True

        def failing_fsync_directory(path: Path) -> None:
            if (
                not flags["failed"]
                and state["replaced"]
                and Path(path).absolute() == existing.parent.absolute()
            ):
                flags["failed"] = True
                state["replaced"] = False
                raise OSError(errno.EIO, "directory fsync failed")
            original_fsync_directory(path)

        monkeypatch.setattr(library.os, "replace", tracking_replace)
        monkeypatch.setattr(library, "_fsync_directory", failing_fsync_directory)
    elif step == "f":
        original_update = library._update_recycle_intent

        def failing_update(
            root: Path,
            op_id: str,
            *,
            state: str,
            old_sha256: str | None = None,
            new_sha256: str | None = None,
        ) -> None:
            original_update(
                root,
                op_id,
                state=state,
                old_sha256=old_sha256,
                new_sha256=new_sha256,
            )
            if state == "installed" and not flags["failed"]:
                flags["failed"] = True
                raise OSError(errno.EIO, "installed manifest update failed")

        monkeypatch.setattr(library, "_update_recycle_intent", failing_update)
    elif step == "g":
        original_remove = library._remove_install_manifest

        def failing_remove(root: Path, op_id: str) -> None:
            if not flags["failed"]:
                flags["failed"] = True
                raise OSError(errno.EIO, "manifest delete failed")
            original_remove(root, op_id)

        monkeypatch.setattr(library, "_remove_install_manifest", failing_remove)
    else:  # pragma: no cover - guarded by parametrization
        raise AssertionError(f"unknown step: {step}")
    return flags


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ("b", "old"),
        ("c", "old"),
        ("d", "old"),
        ("e_replace", "old"),
        ("e_fsync", "new"),
        ("f", "new"),
        ("g", "new"),
    ],
)
def test_upgrade_exception_at_each_step_on_final_attempt_keeps_live_file(
    step: str,
    expected: str,
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5640",
        title="Steps Album",
        artist="Steps Artist",
        track_id="6640",
        track_title="Steps Song",
        isrc="USSTP2400001",
        mbid="rec-r07-steps",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = "Steps Artist/Steps Album (2022)/01 - Steps Song.flac"
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Steps Song",
        album="Steps Album",
        artist="Steps Artist",
        isrc="USSTP2400001",
        tidal_track_id="6640",
    )
    old_sha256 = library._file_sha256(existing)
    assert old_sha256 is not None
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    _install_upgrade_step_failure(monkeypatch, step, existing)
    with migrated_factory(fresh_db_url) as factory:
        _seed_upgrade_single_album(
            factory,
            album_id="5640",
            title="Steps Album",
            artist="Steps Artist",
            isrc="USSTP2400001",
            rel_path=rel_path,
            tidal_track_id="6640",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5640"}, extra={"upgrade": True}
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.attempts = dispatch.MAX_ATTEMPTS - 1
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        assert dispatch.run_next(settings) is True

        assert existing.is_file()
        live_sha256 = library._file_sha256(existing)
        assert live_sha256 is not None
        live = FLAC(existing)
        if expected == "old":
            assert live_sha256 == old_sha256
            assert live.info.sample_rate == 44100
        else:
            assert live_sha256 != old_sha256
            assert live.info.sample_rate == 96000
            assert live.info.bits_per_sample == 24
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "failed"
            assert job.attempts == dispatch.MAX_ATTEMPTS


@pytest.mark.parametrize("step", ["b", "c", "d", "e_replace", "e_fsync", "f", "g"])
def test_upgrade_retry_from_each_step_completes(
    step: str,
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5641",
        title="Retry Steps Album",
        artist="Retry Steps Artist",
        track_id="6641",
        track_title="Retry Steps Song",
        isrc="USRTS2400001",
        mbid="rec-r07-retry-steps",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Retry Steps Artist/Retry Steps Album (2022)/"
        "01 - Retry Steps Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Retry Steps Song",
        album="Retry Steps Album",
        artist="Retry Steps Artist",
        isrc="USRTS2400001",
        tidal_track_id="6641",
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    _install_upgrade_step_failure(monkeypatch, step, existing)
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5641",
            title="Retry Steps Album",
            artist="Retry Steps Artist",
            isrc="USRTS2400001",
            rel_path=rel_path,
            tidal_track_id="6641",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5641"}, extra={"upgrade": True}
        )
        op_id = f"upgrade:{job_id}:track:{track_id}"
        with pytest.raises(OSError):
            run_job(factory, job_id, settings)
        assert existing.is_file()

        run_job(factory, job_id, settings)

        assert existing.is_file()
        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        manifest_path = library._recycle_intent_path(library_root, op_id)
        assert not manifest_path.exists()
        preserved = recycle.find(library_root, op_id)
        assert preserved is not None
        old = FLAC(preserved)
        assert old.info.sample_rate == 44100
        with factory() as db:
            row = db.get(Track, track_id)
            assert row is not None
            assert row.path == rel_path
            assert row.extra["quality"]["sample_rate"] == 96000
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job_warnings(job) == []


def test_upgrade_all_better_swapped_planned_paths_install_at_existing_paths(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(
        album_id="5613", title="Swap Album", artist="Swap Artist"
    )
    _install_upgrade_partial_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_relative = "Swap Artist/Swap Album (2022)"
    album_dir = library_root / "Swap Artist" / "Swap Album (2022)"
    planned_first = f"{album_relative}/01 - First Song.flac"
    planned_second = f"{album_relative}/02 - Second Song.flac"
    first_rel = planned_second
    second_rel = planned_first
    first = library_root / first_rel
    second = library_root / second_rel
    _write_upgrade_partial_existing(album_dir, first, second)
    write_flac(
        second,
        {
            "TITLE": "Second Song",
            "ALBUM": "Swap Album",
            "ALBUMARTIST": "Swap Artist",
            "ARTIST": "Swap Artist",
            "TRACKNUMBER": "2",
            "DISCNUMBER": "1",
            "ISRC": "USPAC2200002",
            "TIDAL_TRACK_ID": "6102",
            "COMMENT": "old-lo-res",
        },
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        first_id, second_id = _seed_upgrade_partial_album(
            factory,
            library_root,
            album_id="5613",
            title="Swap Album",
            artist="Swap Artist",
            first_rel=first_rel,
            second_rel=second_rel,
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5613"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        installed_first = FLAC(first)
        assert installed_first.info.sample_rate == 96000
        assert installed_first["isrc"] == ["USPAC2200001"]
        installed_second = FLAC(second)
        assert installed_second.info.sample_rate == 96000
        assert installed_second["isrc"] == ["USPAC2200002"]
        with factory() as db:
            rows = db.scalars(select(Track).order_by(Track.id)).all()
            assert len(rows) == 2
            first_row = db.get(Track, first_id)
            second_row = db.get(Track, second_id)
            assert first_row is not None
            assert second_row is not None
            assert first_row.path == first_rel
            assert first_row.title == "First Song"
            assert first_row.extra["quality"]["sample_rate"] == 96000
            assert second_row.path == second_rel
            assert second_row.title == "Second Song"
            assert second_row.extra["quality"]["sample_rate"] == 96000
            job = db.get(Job, job_id)
            assert job is not None
            assert job_warnings(job) == []
            assert job.extra["phase"] == "confirmed"
            assert job.extra["published"]["title"] == "Swap Album"


def test_upgrade_uncataloged_file_uses_sha1_relative_path_op_id(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5642",
        title="Unseeded OpId Album",
        artist="Unseeded OpId Artist",
        track_id="6642",
        track_title="Unseeded OpId Song",
        isrc="USUOP2400001",
        mbid="rec-r07-unseeded-opid",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Unseeded OpId Artist/Unseeded OpId Album (2022)/"
        "01 - Unseeded OpId Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Unseeded OpId Song",
        album="Unseeded OpId Album",
        artist="Unseeded OpId Artist",
        isrc="USUOP2400001",
        tidal_track_id="6642",
    )
    expected_digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:16]
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            assert db.scalars(select(Track)).all() == []
        job_id = create_job(
            factory, "download", {"tidal_id": "5642"}, extra={"upgrade": True}
        )
        expected_op_id = f"upgrade:{job_id}:file:{expected_digest}"
        run_job(factory, job_id, settings)

        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert not library._recycle_intent_path(
            library_root, expected_op_id
        ).exists()
        preserved = recycle.find(library_root, expected_op_id)
        assert preserved is not None
        old = FLAC(preserved)
        assert old.info.sample_rate == 44100
        with factory() as db:
            row = db.scalar(select(Track).where(Track.path == rel_path))
            assert row is not None
            assert isinstance(row.extra["quality"], dict)
            assert row.extra["quality"]["sample_rate"] == 96000
            job = db.get(Job, job_id)
            assert job is not None
            assert job.extra["phase"] == "confirmed"
            assert job_warnings(job) == []


def test_upgrade_op_id_collision_conflicts_before_any_write(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(
        album_id="5643", title="Collision Album", artist="Collision Artist"
    )
    _install_upgrade_partial_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_relative = "Collision Artist/Collision Album (2022)"
    first_rel = f"{album_relative}/01 - First Song.flac"
    second_rel = f"{album_relative}/02 - Second Song.flac"
    first = library_root / first_rel
    second = library_root / second_rel
    _write_upgrade_partial_existing(
        library_root / album_relative, first, second
    )
    first_before = first.read_bytes()
    second_before = second.read_bytes()
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )

    def colliding_op_id(
        job_id: int | None, root: Path, existing: Any
    ) -> str:
        del root, existing
        return f"upgrade:{job_id}:track:dup"

    monkeypatch.setattr(library, "_upgrade_op_id", colliding_op_id)
    events: list[str] = []
    original_preserve = library.recycle.preserve_copy

    def tracking_preserve(*args: Any, **kwargs: Any) -> Path:
        events.append("preserve_copy")
        return original_preserve(*args, **kwargs)

    original_replace = library.os.replace

    def tracking_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(dst).absolute() in {first.absolute(), second.absolute()}:
            events.append("replace")
        original_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(library.recycle, "preserve_copy", tracking_preserve)
    monkeypatch.setattr(library.os, "replace", tracking_replace)
    with migrated_factory(fresh_db_url) as factory:
        _seed_upgrade_partial_album(
            factory,
            library_root,
            album_id="5643",
            title="Collision Album",
            artist="Collision Artist",
            first_rel=first_rel,
            second_rel=second_rel,
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5643"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        assert first.read_bytes() == first_before
        assert second.read_bytes() == second_before
        assert events == []
        assert not (library_root / ".recycle").exists()
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status != "failed"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job.extra.get("upgrade_manifest_conflict") is True
            warnings = job_warnings(job)
            assert any("duplicate op id" in warning for warning in warnings)
            assert any("manual reconciliation needed" in w for w in warnings)


def test_upgrade_foreign_file_at_live_path_on_retry_is_untouched(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5644",
        title="Foreign Album",
        artist="Foreign Artist",
        track_id="6644",
        track_title="Foreign Song",
        isrc="USFOR2400001",
        mbid="rec-r07-foreign",
    )

    class FakePlexLibrary:
        def __init__(self) -> None:
            self.scanned: list[Path] = []
            self.confirmed: list[tuple[Path, str, str | None]] = []

        def scan_album(self, path: Path) -> None:
            self.scanned.append(Path(path))

        def confirm_album(
            self, path: Path, *, title: str, artist: str | None = None
        ) -> bool:
            self.confirmed.append((Path(path), title, artist))
            return True

    fake_plex = FakePlexLibrary()
    monkeypatch.setattr(
        library, "plex_library_provider_for", lambda settings: fake_plex
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = "Foreign Artist/Foreign Album (2022)/01 - Foreign Song.flac"
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Foreign Song",
        album="Foreign Album",
        artist="Foreign Artist",
        isrc="USFOR2400001",
        tidal_track_id="6644",
    )
    old_sha256 = library._file_sha256(existing)
    assert old_sha256 is not None
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5644",
            title="Foreign Album",
            artist="Foreign Artist",
            isrc="USFOR2400001",
            rel_path=rel_path,
            tidal_track_id="6644",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5644"}, extra={"upgrade": True}
        )
        op_id = f"upgrade:{job_id}:track:{track_id}"
        manifest_path = library._write_recycle_intent(
            library_root,
            op_id,
            existing,
            old_sha256=old_sha256,
            new_sha256="0" * 64,
        )
        recycle.preserve_copy(existing, op_id, library_root=library_root)
        _write_single_upgrade_existing(
            existing,
            title="Foreign Song",
            album="Foreign Album",
            artist="Foreign Artist",
            isrc="USFOR2400001",
            tidal_track_id="6644",
            comment="foreign-live",
        )
        foreign_bytes = existing.read_bytes()
        manifest_before = manifest_path.read_text(encoding="utf-8")
        recycle_dir = library_root / ".recycle"
        entries_before = sorted(
            entry.name for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME
        )

        run_job(factory, job_id, settings)

        assert existing.read_bytes() == foreign_bytes
        assert manifest_path.read_text(encoding="utf-8") == manifest_before
        entries_after = sorted(
            entry.name for entry in recycle_dir.iterdir() if entry.name != LOCK_NAME
        )
        assert entries_after == entries_before
        assert fake_plex.scanned == []
        assert fake_plex.confirmed == []
        with factory() as db:
            row = db.get(Track, track_id)
            assert row is not None
            assert row.extra["quality"] == "OLD-LO"
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status != "failed"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job.extra.get("upgrade_manifest_conflict") is True
            assert job_warnings(job) == [
                f"upgrade manifest mismatch for track {track_id}; "
                "manual reconciliation needed"
            ]


def test_upgrade_missing_uncataloged_live_file_manifest_conflicts(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5645",
        title="Missing File Album",
        artist="Missing File Artist",
        track_id="6645",
        track_title="Missing File Song",
        isrc="USMIS2400001",
        mbid="rec-r07-missing",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Missing File Artist/Missing File Album (2022)/"
        "01 - Missing File Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Missing File Song",
        album="Missing File Album",
        artist="Missing File Artist",
        isrc="USMIS2400001",
        tidal_track_id="6645",
    )
    old_sha256 = library._file_sha256(existing)
    assert old_sha256 is not None
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            assert db.scalars(select(Track)).all() == []
        job_id = create_job(
            factory, "download", {"tidal_id": "5645"}, extra={"upgrade": True}
        )
        digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:16]
        op_id = f"upgrade:{job_id}:file:{digest}"
        manifest_path = library._write_recycle_intent(
            library_root,
            op_id,
            existing,
            old_sha256=old_sha256,
            new_sha256="0" * 64,
        )
        recycle.preserve_copy(existing, op_id, library_root=library_root)
        existing.unlink()
        manifest_before = manifest_path.read_text(encoding="utf-8")
        preserved = recycle.find(library_root, op_id)
        assert preserved is not None

        run_job(factory, job_id, settings)

        assert not existing.exists()
        assert manifest_path.read_text(encoding="utf-8") == manifest_before
        assert recycle.find(library_root, op_id) == preserved
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status != "failed"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job.extra.get("upgrade_manifest_conflict") is True
            warnings = job_warnings(job)
            assert any("upgrade manifest mismatch" in warning for warning in warnings)


def test_upgrade_preserve_copy_conflict_keeps_live_original_and_removes_temp(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5646",
        title="Preserve Conflict Album",
        artist="Preserve Conflict Artist",
        track_id="6646",
        track_title="Preserve Conflict Song",
        isrc="USPRC2400001",
        mbid="rec-r07-preserve-conflict",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Preserve Conflict Artist/Preserve Conflict Album (2022)/"
        "01 - Preserve Conflict Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Preserve Conflict Song",
        album="Preserve Conflict Album",
        artist="Preserve Conflict Artist",
        isrc="USPRC2400001",
        tidal_track_id="6646",
    )
    old_bytes = existing.read_bytes()
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5646",
            title="Preserve Conflict Album",
            artist="Preserve Conflict Artist",
            isrc="USPRC2400001",
            rel_path=rel_path,
            tidal_track_id="6646",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5646"}, extra={"upgrade": True}
        )
        op_id = f"upgrade:{job_id}:track:{track_id}"
        spare = library_root / "spare-conflict.flac"
        spare.write_bytes(b"different-audio")
        preserved = recycle.preserve_copy(
            spare, op_id, library_root=library_root
        )

        run_job(factory, job_id, settings)

        assert existing.read_bytes() == old_bytes
        assert FLAC(existing).info.sample_rate == 44100
        assert preserved.read_bytes() == b"different-audio"
        assert recycle.find(library_root, op_id) == preserved
        assert [
            entry
            for entry in existing.parent.iterdir()
            if ".upgrade-" in entry.name
        ] == []
        manifest_path = library._recycle_intent_path(library_root, op_id)
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["state"] == "preserving"
        assert manifest["path"] == rel_path
        assert manifest["old_sha256"] == library._file_sha256(existing)
        assert manifest["new_sha256"]
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status != "failed"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job.extra.get("upgrade_manifest_conflict") is True
            assert job_warnings(job) == [
                f"upgrade manifest mismatch for track {track_id}; "
                "manual reconciliation needed"
            ]


def test_upgrade_partial_conflict_keeps_installed_track_results(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(
        album_id="5647",
        title="Partial Conflict Album",
        artist="Partial Conflict Artist",
    )
    _install_upgrade_partial_doubles(monkeypatch, album)

    class FakePlexLibrary:
        def __init__(self) -> None:
            self.scanned: list[Path] = []
            self.confirmed: list[tuple[Path, str, str | None]] = []

        def scan_album(self, path: Path) -> None:
            self.scanned.append(Path(path))

        def confirm_album(
            self, path: Path, *, title: str, artist: str | None = None
        ) -> bool:
            self.confirmed.append((Path(path), title, artist))
            return True

    fake_plex = FakePlexLibrary()
    monkeypatch.setattr(
        library, "plex_library_provider_for", lambda settings: fake_plex
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_relative = "Partial Conflict Artist/Partial Conflict Album (2022)"
    first_rel = f"{album_relative}/01 - First Song.flac"
    second_rel = f"{album_relative}/02 - Second Song.flac"
    first = library_root / first_rel
    second = library_root / second_rel
    _write_single_upgrade_existing(
        first,
        title="First Song",
        album="Partial Conflict Album",
        artist="Partial Conflict Artist",
        isrc="USPAC2200001",
        tidal_track_id="6101",
    )
    _write_single_upgrade_existing(
        second,
        title="Second Song",
        album="Partial Conflict Album",
        artist="Partial Conflict Artist",
        isrc="USPAC2200002",
        tidal_track_id="6102",
    )
    old_first_sha256 = library._file_sha256(first)
    second_bytes = second.read_bytes()
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        first_id, second_id = _seed_upgrade_partial_album(
            factory,
            library_root,
            album_id="5647",
            title="Partial Conflict Album",
            artist="Partial Conflict Artist",
            first_rel=first_rel,
            second_rel=second_rel,
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5647"}, extra={"upgrade": True}
        )
        first_op_id = f"upgrade:{job_id}:track:{first_id}"
        second_op_id = f"upgrade:{job_id}:track:{second_id}"
        spare = library_root / "spare-partial-conflict.flac"
        spare.write_bytes(b"different-audio")
        preserve_spare = recycle.preserve_copy(
            spare, second_op_id, library_root=library_root
        )

        run_job(factory, job_id, settings)

        installed = FLAC(first)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        assert library._file_sha256(first) not in (None, old_first_sha256)
        assert second.read_bytes() == second_bytes
        assert not library._recycle_intent_path(library_root, first_op_id).exists()
        second_manifest_path = library._recycle_intent_path(
            library_root, second_op_id
        )
        assert second_manifest_path.is_file()
        second_manifest = json.loads(
            second_manifest_path.read_text(encoding="utf-8")
        )
        assert second_manifest["state"] == "preserving"
        assert second_manifest["path"] == second_rel
        assert recycle.find(library_root, second_op_id) == preserve_spare
        recycled_dirs = [
            entry
            for entry in (library_root / ".recycle").iterdir()
            if entry.is_dir() and entry.name != recycle.LOCK_NAME
        ]
        rejected_staged_second = Path(second_rel).relative_to(album_relative)
        rejected_staged_first = Path(first_rel).relative_to(album_relative)
        assert recycled_dirs
        assert not any(
            (directory / rejected_staged_second).exists()
            for directory in recycled_dirs
        )
        assert any(
            (directory / rejected_staged_first).is_file()
            for directory in recycled_dirs
        )
        assert fake_plex.scanned == []
        assert fake_plex.confirmed == []
        with factory() as db:
            first_row = db.get(Track, first_id)
            second_row = db.get(Track, second_id)
            assert first_row is not None
            assert second_row is not None
            assert first_row.path == first_rel
            assert first_row.title == "First Song"
            assert isinstance(first_row.extra["quality"], dict)
            assert first_row.extra["quality"]["sample_rate"] == 96000
            assert second_row.path == second_rel
            assert second_row.title == "Old Second"
            assert second_row.extra["quality"] == "OLD-HI"
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status != "failed"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job.extra.get("upgrade_manifest_conflict") is True
            assert job_warnings(job) == [
                f"upgrade manifest mismatch for track {second_id}; "
                "manual reconciliation needed"
            ]


def test_upgrade_partial_conflict_cleanup_failure_keeps_committed_results_and_warns(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(
        album_id="5649",
        title="Cleanup Partial Album",
        artist="Cleanup Partial Artist",
    )
    _install_upgrade_partial_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_relative = "Cleanup Partial Artist/Cleanup Partial Album (2022)"
    first_rel = f"{album_relative}/01 - First Song.flac"
    second_rel = f"{album_relative}/02 - Second Song.flac"
    first = library_root / first_rel
    second = library_root / second_rel
    _write_single_upgrade_existing(
        first,
        title="First Song",
        album="Cleanup Partial Album",
        artist="Cleanup Partial Artist",
        isrc="USPAC2200001",
        tidal_track_id="6101",
    )
    _write_single_upgrade_existing(
        second,
        title="Second Song",
        album="Cleanup Partial Album",
        artist="Cleanup Partial Artist",
        isrc="USPAC2200002",
        tidal_track_id="6102",
    )
    old_first_sha256 = library._file_sha256(first)
    second_bytes = second.read_bytes()
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        first_id, second_id = _seed_upgrade_partial_album(
            factory,
            library_root,
            album_id="5649",
            title="Cleanup Partial Album",
            artist="Cleanup Partial Artist",
            first_rel=first_rel,
            second_rel=second_rel,
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5649"}, extra={"upgrade": True}
        )
        first_op_id = f"upgrade:{job_id}:track:{first_id}"
        second_op_id = f"upgrade:{job_id}:track:{second_id}"
        spare = library_root / "spare-cleanup-partial-conflict.flac"
        spare.write_bytes(b"different-audio")
        preserve_spare = recycle.preserve_copy(
            spare, second_op_id, library_root=library_root
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        cleanup_calls = 0

        def failing_staging_cleanup(*args: Any, **kwargs: Any) -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(
            library, "_recycle_rejected_staging", failing_staging_cleanup
        )
        assert dispatch.run_next(settings) is True

        assert cleanup_calls == 1
        installed = FLAC(first)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        assert library._file_sha256(first) not in (None, old_first_sha256)
        assert second.read_bytes() == second_bytes
        assert not library._recycle_intent_path(library_root, first_op_id).exists()
        second_manifest_path = library._recycle_intent_path(
            library_root, second_op_id
        )
        assert second_manifest_path.is_file()
        second_manifest = json.loads(
            second_manifest_path.read_text(encoding="utf-8")
        )
        assert second_manifest["state"] == "preserving"
        assert second_manifest["path"] == second_rel
        assert recycle.find(library_root, second_op_id) == preserve_spare
        assert (staging_root / f".job-{job_id}").is_dir()
        with factory() as db:
            first_row = db.get(Track, first_id)
            second_row = db.get(Track, second_id)
            assert first_row is not None
            assert second_row is not None
            assert first_row.path == first_rel
            assert first_row.title == "First Song"
            assert isinstance(first_row.extra["quality"], dict)
            assert first_row.extra["quality"]["sample_rate"] == 96000
            assert second_row.path == second_rel
            assert second_row.title == "Old Second"
            assert second_row.extra["quality"] == "OLD-HI"
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job.extra.get("upgrade_manifest_conflict") is True
            assert job_warnings(job) == [
                f"upgrade manifest mismatch for track {second_id}; "
                "manual reconciliation needed",
                "staging cleanup failed: OSError; "
                "leftover staging files can be removed manually",
            ]


def test_upgrade_success_staging_cleanup_failure_keeps_committed_upgrade_and_warns(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5650",
        title="Cleanup Success Album",
        artist="Cleanup Success Artist",
        track_id="6650",
        track_title="Cleanup Success Song",
        isrc="USCSU2400001",
        mbid="rec-r09-cleanup-success",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Cleanup Success Artist/Cleanup Success Album (2022)/"
        "01 - Cleanup Success Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Cleanup Success Song",
        album="Cleanup Success Album",
        artist="Cleanup Success Artist",
        isrc="USCSU2400001",
        tidal_track_id="6650",
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5650",
            title="Cleanup Success Album",
            artist="Cleanup Success Artist",
            isrc="USCSU2400001",
            rel_path=rel_path,
            tidal_track_id="6650",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5650"}, extra={"upgrade": True}
        )
        op_id = f"upgrade:{job_id}:track:{track_id}"
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        job_staging = staging_root / f".job-{job_id}"
        original_rmtree = shutil.rmtree
        cleanup_calls = 0

        def failing_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal cleanup_calls
            if Path(path).name == f".job-{job_id}":
                cleanup_calls += 1
                raise OSError(errno.ENOSPC, "No space left on device")
            original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(library.shutil, "rmtree", failing_rmtree)
        assert dispatch.run_next(settings) is True

        assert cleanup_calls == 1
        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        assert not library._recycle_intent_path(library_root, op_id).exists()
        assert job_staging.is_dir()
        with factory() as db:
            row = db.get(Track, track_id)
            assert row is not None
            assert row.path == rel_path
            assert row.title == "Cleanup Success Song"
            assert isinstance(row.extra["quality"], dict)
            assert row.extra["quality"]["sample_rate"] == 96000
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job_warnings(job) == [
                "staging cleanup failed: OSError; "
                "leftover staging files can be removed manually"
            ]


def test_upgrade_cleanup_and_warning_commit_failures_keep_committed_results_and_finish_job(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5651",
        title="Warning Commit Album",
        artist="Warning Commit Artist",
        track_id="6651",
        track_title="Warning Commit Song",
        isrc="USWRN2400001",
        mbid="rec-r10-warning-commit",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Warning Commit Artist/Warning Commit Album (2022)/"
        "01 - Warning Commit Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Warning Commit Song",
        album="Warning Commit Album",
        artist="Warning Commit Artist",
        isrc="USWRN2400001",
        tidal_track_id="6651",
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5651",
            title="Warning Commit Album",
            artist="Warning Commit Artist",
            isrc="USWRN2400001",
            rel_path=rel_path,
            tidal_track_id="6651",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5651"}, extra={"upgrade": True}
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        original_rmtree = shutil.rmtree

        def failing_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            if Path(path).name == f".job-{job_id}":
                raise OSError(errno.ENOSPC, "No space left on device")
            original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(library.shutil, "rmtree", failing_rmtree)

        original_commit = Session.commit
        original_rollback = Session.rollback
        state = {"commit_failed": False, "rollbacks": 0}

        def failing_commit(self: Session) -> None:
            if not state["commit_failed"]:
                for obj in list(self.identity_map.values()):
                    if isinstance(obj, Job) and any(
                        "staging cleanup failed" in warning
                        for warning in job_warnings(obj)
                    ):
                        state["commit_failed"] = True
                        raise RuntimeError("warning commit failed")
            original_commit(self)

        def tracking_rollback(self: Session) -> None:
            state["rollbacks"] += 1
            original_rollback(self)

        monkeypatch.setattr(Session, "commit", failing_commit)
        monkeypatch.setattr(Session, "rollback", tracking_rollback)
        assert dispatch.run_next(settings) is True

        assert state["commit_failed"] is True
        assert state["rollbacks"] >= 1
        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        with factory() as db:
            row = db.get(Track, track_id)
            assert row is not None
            assert row.path == rel_path
            assert row.title == "Warning Commit Song"
            assert isinstance(row.extra["quality"], dict)
            assert row.extra["quality"]["sample_rate"] == 96000
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"


def test_upgrade_real_rmtree_failure_records_cleanup_warning(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5652",
        title="Rmtree Failure Album",
        artist="Rmtree Failure Artist",
        track_id="6652",
        track_title="Rmtree Failure Song",
        isrc="USRMT2400001",
        mbid="rec-r10-rmtree-failure",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Rmtree Failure Artist/Rmtree Failure Album (2022)/"
        "01 - Rmtree Failure Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Rmtree Failure Song",
        album="Rmtree Failure Album",
        artist="Rmtree Failure Artist",
        isrc="USRMT2400001",
        tidal_track_id="6652",
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5652",
            title="Rmtree Failure Album",
            artist="Rmtree Failure Artist",
            isrc="USRMT2400001",
            rel_path=rel_path,
            tidal_track_id="6652",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5652"}, extra={"upgrade": True}
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        job_staging = staging_root / f".job-{job_id}"
        original_unlink = os.unlink

        def failing_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            if Path(path).name == "01 - Rmtree Failure Song.flac":
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            original_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", failing_unlink)
        assert dispatch.run_next(settings) is True

        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        assert job_staging.is_dir()
        with factory() as db:
            row = db.get(Track, track_id)
            assert row is not None
            assert row.path == rel_path
            assert row.title == "Rmtree Failure Song"
            assert isinstance(row.extra["quality"], dict)
            assert row.extra["quality"]["sample_rate"] == 96000
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job_warnings(job) == [
                "staging cleanup failed: PermissionError; "
                "leftover staging files can be removed manually"
            ]


def test_upgrade_cleanup_missing_staging_directory_records_no_warning(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5653",
        title="Missing Staging Album",
        artist="Missing Staging Artist",
        track_id="6653",
        track_title="Missing Staging Song",
        isrc="USMSG2400001",
        mbid="rec-r11-missing-staging",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Missing Staging Artist/Missing Staging Album (2022)/"
        "01 - Missing Staging Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Missing Staging Song",
        album="Missing Staging Album",
        artist="Missing Staging Artist",
        isrc="USMSG2400001",
        tidal_track_id="6653",
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5653",
            title="Missing Staging Album",
            artist="Missing Staging Artist",
            isrc="USMSG2400001",
            rel_path=rel_path,
            tidal_track_id="6653",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5653"}, extra={"upgrade": True}
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "queued"
            job.claim_token = None
            job.next_run = utcnow()
            db.commit()

        job_staging = staging_root / f".job-{job_id}"
        original_remove_manifest = library._remove_install_manifest
        deleted = {"staging": False}

        def remove_manifest_and_staging(root: Path, op_id: str) -> None:
            original_remove_manifest(root, op_id)
            if not deleted["staging"] and job_staging.exists():
                shutil.rmtree(job_staging)
                deleted["staging"] = True

        monkeypatch.setattr(
            library, "_remove_install_manifest", remove_manifest_and_staging
        )
        assert dispatch.run_next(settings) is True

        assert deleted["staging"] is True
        assert not job_staging.exists()
        installed = FLAC(existing)
        assert installed.info.sample_rate == 96000
        assert installed.info.bits_per_sample == 24
        with factory() as db:
            row = db.get(Track, track_id)
            assert row is not None
            assert row.path == rel_path
            assert row.title == "Missing Staging Song"
            assert isinstance(row.extra["quality"], dict)
            assert row.extra["quality"]["sample_rate"] == 96000
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.progress == 100
            assert job.extra["phase"] == "confirmed"
            assert job_warnings(job) == []


def test_upgrade_retry_after_preserve_copy_fsync_failure_fsyncs_before_replace(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_single_upgrade_doubles(
        monkeypatch,
        album_id="5648",
        title="Fsync Retry Album",
        artist="Fsync Retry Artist",
        track_id="6648",
        track_title="Fsync Retry Song",
        isrc="USFSY2400001",
        mbid="rec-r08-fsync-retry",
    )
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    rel_path = (
        "Fsync Retry Artist/Fsync Retry Album (2022)/"
        "01 - Fsync Retry Song.flac"
    )
    existing = library_root / rel_path
    _write_single_upgrade_existing(
        existing,
        title="Fsync Retry Song",
        album="Fsync Retry Album",
        artist="Fsync Retry Artist",
        isrc="USFSY2400001",
        tidal_track_id="6648",
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        track_id = _seed_upgrade_single_album(
            factory,
            album_id="5648",
            title="Fsync Retry Album",
            artist="Fsync Retry Artist",
            isrc="USFSY2400001",
            rel_path=rel_path,
            tidal_track_id="6648",
        )
        job_id = create_job(
            factory, "download", {"tidal_id": "5648"}, extra={"upgrade": True}
        )
        op_id = f"upgrade:{job_id}:track:{track_id}"
        preserved = recycle.preserve_copy(
            existing, op_id, library_root=library_root
        )
        preserved_manifest = preserved.with_name(
            preserved.name + recycle.MANIFEST_SUFFIX
        )
        recycle_dir_inode = os.stat(preserved.parent).st_ino
        preserved_inode = os.stat(preserved).st_ino
        preserved_manifest_inode = os.stat(preserved_manifest).st_ino
        original_fsync = os.fsync
        failed = {"once": False}

        def failing_directory_fsync(fd: int) -> None:
            info = os.fstat(fd)
            if (
                not failed["once"]
                and stat.S_ISDIR(info.st_mode)
                and info.st_ino == recycle_dir_inode
            ):
                failed["once"] = True
                raise OSError(errno.EIO, "recycle directory fsync failed")
            original_fsync(fd)

        monkeypatch.setattr(recycle.os, "fsync", failing_directory_fsync)
        with pytest.raises(OSError):
            recycle.preserve_copy(
                existing, op_id, library_root=library_root
            )
        assert failed["once"] is True

        events: list[str] = []

        def spy_fsync(fd: int) -> None:
            info = os.fstat(fd)
            if info.st_ino == preserved_inode and not stat.S_ISDIR(info.st_mode):
                events.append("preserved-file")
            elif (
                info.st_ino == preserved_manifest_inode
                and not stat.S_ISDIR(info.st_mode)
            ):
                events.append("preserved-manifest")
            elif stat.S_ISDIR(info.st_mode) and info.st_ino == recycle_dir_inode:
                events.append("recycle-dir")
            original_fsync(fd)

        original_replace = os.replace

        def spy_replace(
            src: Any, dst: Any, *args: Any, **kwargs: Any
        ) -> None:
            if Path(dst).absolute() == existing.absolute():
                events.append("replace")
            original_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(recycle.os, "fsync", spy_fsync)
        monkeypatch.setattr(library.os, "replace", spy_replace)
        run_job(factory, job_id, settings)

        assert existing.is_file()
        assert FLAC(existing).info.sample_rate == 96000
        assert "preserved-file" in events
        assert "preserved-manifest" in events
        assert "replace" in events
        file_index = events.index("preserved-file")
        manifest_index = events.index("preserved-manifest")
        replace_index = events.index("replace")
        assert file_index < manifest_index < replace_index
        assert "recycle-dir" in events[manifest_index:replace_index]


def test_plex_scan_and_confirmation_use_configured_plex_library_path(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource(
        [
            single_track_album(
                title="Plex Album",
                artist="Plex Artist",
                track_title="Plex Song",
                isrc="USPLX2400001",
            )
        ]
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USPLX2400001": "plex-mbid-1"}
    )

    class FakePlexLibrary:
        def __init__(self) -> None:
            self.scanned: list[Path] = []
            self.confirmed: list[tuple[Path, str, str | None]] = []

        def scan_album(self, path: Path) -> None:
            self.scanned.append(Path(path))

        def confirm_album(
            self, path: Path, *, title: str, artist: str | None = None
        ) -> bool:
            self.confirmed.append((Path(path), title, artist))
            return True

    fake_plex = FakePlexLibrary()
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(
        library, "plex_library_provider_for", lambda settings: fake_plex
    )
    monkeypatch.setattr(library, "process_track", write_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
        plex_url="http://plex.test",
        plex_token="plex-token",
        plex_section="Music",
        plex_library_path="/plex/music",
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5001"})
        run_job(factory, job_id, settings)

        worker_album = library_root / "Plex Artist" / "Plex Album (2022)"
        plex_album = Path("/plex/music/Plex Artist/Plex Album (2022)")
        assert (worker_album / "01 - Plex Song.flac").is_file()
        assert fake_plex.scanned == [plex_album]
        assert fake_plex.confirmed == [(plex_album, "Plex Album", "Plex Artist")]


def test_plex_provider_maps_worker_path_and_compares_plex_namespace_prefixes(
    tmp_path: Path,
) -> None:
    library_root = tmp_path / "library"
    worker_album = library_root / "Plex Artist" / "Plex Album (2022)"
    worker_album.mkdir(parents=True)

    class FakeTrack:
        locations = ["/plex/music/Plex Artist/Plex Album (2022)/01 - Song.flac"]

    class FakeAlbum:
        def tracks(self) -> list[FakeTrack]:
            return [FakeTrack()]

    class FakeSection:
        def __init__(self) -> None:
            self.updated: list[str] = []

        def update(self, *, path: str) -> None:
            self.updated.append(path)

        def search(self, *, title: str, libtype: str) -> list[FakeAlbum]:
            return [FakeAlbum()]

    section = FakeSection()
    provider = PlexApiLibraryProvider(
        url="http://plex.test",
        token="plex-token",
        section="Music",
        confirm_attempts=1,
        confirm_interval=0,
        library_path=str(library_root),
        plex_library_path="/plex/music",
    )
    def get_section() -> FakeSection:
        return section

    provider._get_section = get_section  # type: ignore[method-assign]

    provider.scan_album(worker_album)
    assert section.updated == ["/plex/music/Plex Artist/Plex Album (2022)"]
    assert provider.confirm_album(
        worker_album, title="Plex Album", artist="Plex Artist"
    )
    assert provider.confirm_album(
        Path("/plex/music/Plex Artist/Plex Album (2022)"),
        title="Plex Album",
        artist="Plex Artist",
    )


def test_musicbrainz_provider_uses_ua_shared_postgres_cache_and_rate_lock(
    fresh_db_url: str,
    settings_factory: Any,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = str(request.url)
        if "USAAA2400001" in url:
            return httpx.Response(
                200,
                json={
                    "recordings": [
                        {
                            "id": "mb-recording-1",
                            "title": "Provider Track",
                            "length": 200000,
                            "artist-credit": [{"name": "Provider Artist"}],
                        }
                    ]
                },
            )
        if "USAAA2400002" in url:
            return httpx.Response(
                200,
                json={
                    "recordings": [
                        {
                            "id": "mb-recording-2",
                            "title": "Another",
                            "length": 180000,
                            "artist-credit": [{"name": "Provider Artist"}],
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"recordings": []})

    sleeps: list[float] = []
    transport = httpx.MockTransport(handler)
    settings = settings_factory(
        database_url=fresh_db_url,
        version="9.9.9",
        musicbrainz_url="https://musicbrainz.test",
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            client = MusicBrainzClient(
                db,
                settings,
                transport=transport,
                sleep=sleeps.append,
                now=lambda: 1000.0,
            )
            try:
                match = client.match_recording(
                    isrc="USAAA2400001",
                    title="Provider Track",
                    artist="Provider Artist",
                    duration=200.0,
                )
                assert match.mbid == "mb-recording-1"
                assert match.matched_by == "isrc"
                assert requests[0].headers["User-Agent"] == (
                    "MusicBuddy/9.9.9 ( https://github.com/sepffuzzball/music-buddy )"
                )
                assert sleeps == []

                cached = client.match_recording(
                    isrc="USAAA2400001",
                    title="Provider Track",
                    artist="Provider Artist",
                    duration=200.0,
                )
                assert cached.mbid == "mb-recording-1"
                assert len(requests) == 1
                assert sleeps == []

                client.match_recording(
                    isrc="USAAA2400002",
                    title="Another",
                    artist="Provider Artist",
                    duration=None,
                )
                assert len(requests) == 2
                assert sleeps == [1.0]
            finally:
                client.close()

            # A new client reuses the shared Postgres cache without HTTP calls.
            def fail_handler(request: httpx.Request) -> httpx.Response:
                raise AssertionError(f"unexpected HTTP call: {request.url}")

            cached_client = MusicBrainzClient(
                db,
                settings,
                transport=httpx.MockTransport(fail_handler),
                sleep=sleeps.append,
                now=lambda: 1000.0,
            )
            try:
                assert (
                    cached_client.match_recording(
                        isrc="USAAA2400002",
                        title="Another",
                        artist="Provider Artist",
                        duration=None,
                    ).mbid
                    == "mb-recording-2"
                )
            finally:
                cached_client.close()


def two_track_album(
    *,
    album_id: str = "5101",
    title: str = "Pacing Album",
    artist: str = "Pacing Artist",
    album_dir: str = "Pacing Album (2022)",
) -> dict[str, Any]:
    album = single_track_album(
        album_id=album_id,
        title=title,
        artist=artist,
        track_id="6101",
        track_title="First Song",
        isrc="USPAC2200001",
    )
    album["tracks"].append(
        {
            "id": "6102",
            "title": "Second Song",
            "artist": artist,
            "artists": [artist],
            "disc": 1,
            "discs": 1,
            "track": 2,
            "isrc": "USPAC2200002",
        }
    )
    album["track_count"] = 2
    return album


def install_download_doubles(
    monkeypatch: pytest.MonkeyPatch,
    album: dict[str, Any],
) -> tuple[CompletingSource, list[tuple[Path, dict[str, Any]]], list[tuple[Path, Path]]]:
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USPAC2200001": "rec-pacing-1",
            "USPAC2200002": "rec-pacing-2",
        }
    )
    processed: list[tuple[Path, dict[str, Any]]] = []
    published: list[tuple[Path, Path]] = []

    def fake_process_track(
        source_file: Path,
        target: Path,
        metadata: dict[str, Any],
        cover: bytes | None = None,
    ) -> None:
        assert Path(source_file).is_file()
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(TINY_FLAC)
        processed.append((Path(target), dict(metadata)))

    def fake_publish_album(staged: Path, destination: Path) -> None:
        assert Path(staged).is_dir()
        assert not Path(destination).exists()
        shutil.copytree(staged, destination)
        published.append((Path(staged), Path(destination)))

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", fake_process_track)
    monkeypatch.setattr(library, "publish_album", fake_publish_album)
    return source, processed, published


def test_download_pacing_usage_quota_bytes_and_album_gate(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album()
    album["tracks"][0]["title"] = "First Song"
    source, processed, published = install_download_doubles(monkeypatch, album)
    sleeps: list[float] = []
    uniform_calls: list[tuple[float, float]] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def fake_uniform(low: float, high: float) -> float:
        uniform_calls.append((low, high))
        return 3.0 if high == 8.0 else 40.0

    monkeypatch.setattr(library, "sleep", fake_sleep)
    monkeypatch.setattr(library, "uniform", fake_uniform)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    before = datetime.now(UTC)
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5101"})
        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            first_bytes = len(fake_transfer_payload("6101"))
            second_bytes = len(fake_transfer_payload("6102"))
            assert job.extra["bytes"] == first_bytes + second_bytes
            usage_rows = db.scalars(select(UsageDaily)).all()
            assert len(usage_rows) == 1
            usage = usage_rows[0]
            assert usage.provider == "tidal"
            assert usage.tracks == 2
            assert usage.bytes == first_bytes + second_bytes
            gate = db.get(SchedulerRun, "download_gate")
            assert gate is not None
            assert gate.next_run is not None
            lower = before + timedelta(seconds=35)
            upper = datetime.now(UTC) + timedelta(seconds=45)
            assert lower <= gate.next_run <= upper

    assert [track_id for track_id, _path in source.downloads] == ["6101", "6102"]
    assert len(processed) == 2
    assert len(published) == 1
    assert sum(sleeps) == pytest.approx(3.0 + 3.0 + 40.0)
    assert all(0.0 < slice_seconds <= 0.5 for slice_seconds in sleeps)
    assert uniform_calls == [(2.0, 8.0), (2.0, 8.0), (30.0, 90.0)]


def test_download_defers_mid_album_on_caps_and_resumes_staged_tracks(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5102")
    source, processed, published = install_download_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            from musicbuddy.core import settings_store

            settings_store.update(db, {"daily_tracks": 1})
        job_id = create_job(factory, "download", {"tidal_id": "5102"})
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            with pytest.raises(JobStopped) as stopped:
                library.handle(db, job, settings)
            assert stopped.value.status == "queued"

        # First track is staged and counted; staging is kept for the resume.
        assert [track_id for track_id, _path in source.downloads] == ["6101"]
        assert len(processed) == 1
        assert published == []
        staged_album = staging_root / f".job-{job_id}" / "album"
        assert staged_album.is_dir()
        assert any(staged_album.rglob("*.flac"))
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            first_bytes = len(fake_transfer_payload("6101"))
            assert job.extra["bytes"] == first_bytes
            usage = db.scalars(select(UsageDaily)).one()
            assert usage.tracks == 1
            assert usage.bytes == first_bytes
            from musicbuddy.core import settings_store

            settings_store.update(db, {"daily_tracks": 10})

        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status = "running"
            job.claim_token = "resume-token"
            db.commit()
            library.handle(db, job, settings)
            job_row = db.get(Job, job_id)
            assert job_row is not None
            assert job_row.progress == 100
            usage = db.scalars(select(UsageDaily)).one()
            assert usage.tracks == 2
            assert usage.bytes == len(fake_transfer_payload("6101")) + len(
                fake_transfer_payload("6102")
            )

        # The staged first track was reused rather than downloaded twice.
        assert [track_id for track_id, _path in source.downloads] == ["6101", "6102"]
        assert len(processed) == 2
        assert len(published) == 1


def test_download_calls_calendar_supersede_after_publish(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5103")
    install_download_doubles(monkeypatch, album)
    calls: list[tuple[int, str, Any]] = []

    def supersede_after_album(db: Session, album_row: Album, settings: Any) -> None:
        calls.append((album_row.id, str(album_row.tidal_id), settings))

    singles_module = types.ModuleType("musicbuddy.calendar.singles")
    singles_module.supersede_after_album = supersede_after_album  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "musicbuddy.calendar.singles", singles_module)

    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5103"})
        run_job(factory, job_id, settings)
    assert len(calls) == 1
    assert calls[0][0] is not None
    assert calls[0][1] == "5103"
    assert calls[0][2] is settings


def test_download_records_warning_when_calendar_supersede_fails(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5105")
    _source, _processed, published = install_download_doubles(monkeypatch, album)

    def failing_supersede(db: Session, album_row: Album, settings: Any) -> None:
        raise RuntimeError("supersede boom https://calendar.test/x?token=secret-token")

    singles_module = types.ModuleType("musicbuddy.calendar.singles")
    singles_module.supersede_after_album = failing_supersede  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "musicbuddy.calendar.singles", singles_module)

    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5105"})
        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.progress == 100
            warnings = job_warnings(job)
            assert len(warnings) == 1
            assert "Singles supersede failed: RuntimeError: supersede boom" in warnings[0]
            assert "token=secret-token" not in warnings[0]
            assert "https://calendar.test/x" in warnings[0]
    assert len(published) == 1


def test_shutdown_mid_download_requeues_and_keeps_staging(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5104")
    source, processed, published = install_download_doubles(monkeypatch, album)
    event = threading.Event()
    event.set()
    monkeypatch.setattr(control, "_shutdown_event", event)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5104"})
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            # A queued job is claimed by run_next, which creates a fresh claim.
            job.status = "queued"
            job.claim_token = None
            db.commit()
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.claim_token is None
            assert job.progress == 0
        assert source.downloads == []
        assert published == []
        assert (staging_root / f".job-{job_id}").is_dir()


def _queue_download_job(
    factory: sessionmaker[Session],
    tidal_id: str,
    *,
    user_id: int | None = None,
    extra: dict[str, Any] | None = None,
) -> int:
    job_id = create_job(
        factory,
        "download",
        {"tidal_id": tidal_id},
        extra=extra,
    )
    with factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        job.status = "queued"
        job.claim_token = None
        job.next_run = utcnow()
        job.user_id = user_id
        db.commit()
    return job_id


def test_download_published_phase_retries_only_plex_confirmation(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5201")
    source, processed, published = install_download_doubles(monkeypatch, album)

    class FlakyPlex:
        def __init__(self) -> None:
            self.scans: list[Path] = []
            self.confirmations: list[tuple[Path, str, str | None]] = []
            self.fail_first = True

        def scan_album(self, path: Path) -> None:
            self.scans.append(Path(path))

        def confirm_album(
            self, path: Path, *, title: str, artist: str | None = None
        ) -> bool:
            self.confirmations.append((Path(path), title, artist))
            if self.fail_first:
                self.fail_first = False
                return False
            return True

    plex = FlakyPlex()
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: plex)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(factory, "5201")
        assert dispatch.run_next(settings) is True
        assert [track_id for track_id, _path in source.downloads] == ["6101", "6102"]
        assert len(processed) == 2
        assert len(published) == 1
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 1
            assert job.extra.get("phase") == "published"
            assert "Plex did not confirm" in (job.error or "")
            album_row = db.scalar(select(Album).where(Album.tidal_id == "5201"))
            assert album_row is not None
            assert album_row.status == "owned"
            job.next_run = utcnow()
            db.commit()

        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.attempts == 2
            assert job.extra.get("phase") == "confirmed"
            album_row = db.scalar(select(Album).where(Album.tidal_id == "5201"))
            assert album_row is not None
            assert album_row.extra.get("plex_confirmed") is True
            runs = db.scalars(
                select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.id)
            ).all()
            assert [run.status for run in runs] == ["failed", "done"]

    assert [track_id for track_id, _path in source.downloads] == ["6101", "6102"]
    assert len(processed) == 2
    assert len(published) == 1
    assert len(plex.scans) == 2
    assert len(plex.confirmations) == 2
    assert list(staging_root.iterdir()) == []


def test_download_marks_matching_release_downloaded(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(album_id="5301")
    install_download_doubles(monkeypatch, album)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(name="Single Artist", extra={})
            db.add(artist)
            db.flush()
            release = Release(
                artist_id=artist.id,
                title="Single Album",
                source="tidal",
                tidal_id="5301",
                status="queued",
            )
            db.add(release)
            db.commit()
            release_id = release.id
        job_id = create_job(factory, "download", {"tidal_id": "5301"})
        run_job(factory, job_id, settings)
        with factory() as db:
            album_row = db.scalar(select(Album).where(Album.tidal_id == "5301"))
            assert album_row is not None
            assert album_row.status == "owned"
            release_row = db.get(Release, release_id)
            assert release_row is not None
            assert release_row.status == "downloaded"
            assert release_row.album_id == album_row.id


def test_download_prefers_release_from_job_extra_over_tidal_fallback(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(album_id="5302")
    install_download_doubles(monkeypatch, album)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(name="Single Artist", extra={})
            db.add(artist)
            db.flush()
            origin_release = Release(
                artist_id=artist.id,
                title="Single Album",
                source="musicbrainz",
                tidal_id=None,
                status="queued",
            )
            edition_release = Release(
                artist_id=artist.id,
                title="Single Album",
                source="tidal",
                tidal_id="5302",
                status="queued",
            )
            db.add_all([origin_release, edition_release])
            db.commit()
            origin_release_id = int(origin_release.id)
            edition_release_id = int(edition_release.id)
        job_id = create_job(factory, "download", {"tidal_id": "5302"})
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.extra = {"release_id": origin_release_id}
            db.commit()
        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            published = job.extra.get("published")
            assert isinstance(published, dict)
            assert published.get("release_id") == origin_release_id
            assert job.extra.get("release_id") == origin_release_id
            album_row = db.scalar(select(Album).where(Album.tidal_id == "5302"))
            assert album_row is not None
            origin_row = db.get(Release, origin_release_id)
            assert origin_row is not None
            assert origin_row.status == "downloaded"
            assert origin_row.album_id == album_row.id
            edition_row = db.get(Release, edition_release_id)
            assert edition_row is not None
            assert edition_row.status == "downloaded"
            assert edition_row.album_id == album_row.id


def test_download_deleted_job_extra_release_falls_back_to_valid_payload_release(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(album_id="5303")
    install_download_doubles(monkeypatch, album)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(name="Single Artist", extra={})
            db.add(artist)
            db.flush()
            payload_release = Release(
                artist_id=artist.id,
                title="Single Album",
                source="musicbrainz",
                tidal_id=None,
                status="queued",
            )
            db.add(payload_release)
            db.commit()
            payload_release_id = int(payload_release.id)
        job_id = create_job(
            factory,
            "download",
            {"tidal_id": "5303", "release_id": payload_release_id},
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.extra = {"release_id": payload_release_id + 9999}
            db.commit()
        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            published = job.extra.get("published")
            assert isinstance(published, dict)
            assert published.get("release_id") == payload_release_id
            release_row = db.get(Release, payload_release_id)
            assert release_row is not None
            assert release_row.status == "downloaded"
            assert release_row.album_id is not None


def test_download_defers_mid_album_when_weekly_quota_reached(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5401")
    source, processed, published = install_download_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    zone = ZoneInfo("America/New_York")
    expected_local_date = utcnow().astimezone(zone).date() + timedelta(days=1)
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            settings_store.update(db, {"timezone": "America/New_York"})
            user = User(
                name="Quota Member",
                role="member",
                auth_source="bootstrap",
                quota_gb_week=1,
            )
            db.add(user)
            db.flush()
            first_bytes = len(fake_transfer_payload("6101"))
            db.add(
                UsageLedger(
                    user_id=user.id,
                    kind="download_bytes",
                    amount=GIB - first_bytes - 5,
                    job_id=None,
                )
            )
            second_bytes = len(fake_transfer_payload("6102"))
            db.commit()
            user_id = int(user.id)
        job_id = _queue_download_job(factory, "5401", user_id=user_id)
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.claim_token is None
            assert job.extra.get("phase") == "staging"
            # The crossing chunk from the second track is counted before deferring.
            assert job.extra.get("bytes") == first_bytes + second_bytes
            assert job.next_run > utcnow()
            local_next = job.next_run.astimezone(zone)
            assert local_next.date() == expected_local_date
            assert (local_next.hour, local_next.minute, local_next.second) == (0, 0, 0)
            runs = db.scalars(select(JobRun).where(JobRun.job_id == job_id)).all()
            assert len(runs) == 1
            assert runs[0].status == "deferred"
            usage = db.scalars(select(UsageDaily)).one()
            assert usage.tracks == 1
            assert usage.bytes == first_bytes + second_bytes

    assert [track_id for track_id, _path in source.downloads] == ["6101"]
    assert len(processed) == 1
    assert published == []
    staged_album = staging_root / f".job-{job_id}" / "album"
    assert staged_album.is_dir()
    assert any(staged_album.rglob("*.flac"))


def test_shutdown_during_track_pacing_requeues_quickly(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5501")
    source, processed, published = install_download_doubles(monkeypatch, album)
    event = threading.Event()
    monkeypatch.setattr(control, "_shutdown_event", event)
    sleeps: list[float] = []
    interrupt_next = [True]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if interrupt_next[0]:
            interrupt_next[0] = False
            event.set()

    monkeypatch.setattr(library, "sleep", fake_sleep)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(factory, "5501")
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.claim_token is None
            assert job.extra.get("phase") == "staging"
            assert job.extra.get("bytes") == len(fake_transfer_payload("6101"))
        assert [track_id for track_id, _path in source.downloads] == ["6101"]
        assert len(processed) == 1
        assert published == []
        assert len(sleeps) == 1
        assert sleeps[0] <= 0.5
        staged_album = staging_root / f".job-{job_id}" / "album"
        assert any(staged_album.rglob("*.flac"))

        event.clear()
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.attempts == 1
        assert [track_id for track_id, _path in source.downloads] == ["6101", "6102"]
        assert len(processed) == 2
        assert len(published) == 1


def test_inflight_fake_transfer_interrupted_by_shutdown_resumes_and_completes(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5601",
        title="Resume Album",
        artist="Resume Artist",
        track_id="6601",
        track_title="Resume Song",
        isrc="USRES2400001",
    )

    class ResumingSource(CompletingSource):
        def __init__(self, albums: list[dict[str, Any]]) -> None:
            super().__init__(albums)
            self.offsets: list[int] = []
            self.calls: list[str] = []

        def download(
            self,
            track_id: str,
            target: Path,
            *,
            on_bytes: Callable[[int], None] | None = None,
        ) -> None:
            destination = Path(target)
            existing = destination.read_bytes() if destination.is_file() else b""
            self.offsets.append(len(existing))
            self.calls.append(track_id)
            payload = TINY_FLAC
            if len(self.offsets) == 1:
                cut = len(payload) // 2
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(payload[:cut])
                if on_bytes is not None:
                    on_bytes(cut)
                control.request_shutdown()
                raise ShutdownRequested()
            assert payload.startswith(existing)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(existing + payload[len(existing) :])
            if on_bytes is not None:
                on_bytes(len(payload) - len(existing))
            self.downloads.append((track_id, destination))

    source = ResumingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USRES2400001": "resume-mbid-1"}
    )
    processed: list[tuple[Path, dict[str, Any]]] = []
    published: list[tuple[Path, Path]] = []

    def fake_process(
        source_file: Path,
        target: Path,
        metadata: dict[str, Any],
        cover: bytes | None = None,
    ) -> None:
        assert Path(source_file).is_file()
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(TINY_FLAC)
        processed.append((Path(target), dict(metadata)))

    def fake_publish(staged: Path, destination: Path) -> None:
        assert Path(staged).is_dir()
        assert not Path(destination).exists()
        shutil.copytree(staged, destination)
        published.append((Path(staged), Path(destination)))

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(
        library, "musicbrainz_provider_for", lambda db, settings: fake_mb
    )
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", fake_process)
    monkeypatch.setattr(library, "publish_album", fake_publish)
    event = threading.Event()
    monkeypatch.setattr(control, "_shutdown_event", event)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    cut = len(TINY_FLAC) // 2
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            user = User(
                name="Resume Member",
                role="member",
                auth_source="bootstrap",
                quota_gb_week=1,
            )
            db.add(user)
            db.commit()
            resume_user_id = int(user.id)
        job_id = _queue_download_job(factory, "5601", user_id=resume_user_id)
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.claim_token is None
            assert job.extra.get("bytes") == cut
            runs = db.scalars(
                select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.id)
            ).all()
            assert [run.status for run in runs] == ["stopped"]
            first_token = runs[0].claim_token
            usage = db.scalars(select(UsageDaily)).one()
            assert usage.tracks == 0
            assert usage.bytes == cut
            ledger_rows = db.scalars(
                select(UsageLedger)
                .where(UsageLedger.kind == "download_bytes")
                .order_by(UsageLedger.id)
            ).all()
            assert len(ledger_rows) == 1
            assert ledger_rows[0].dedupe_key == f"xfer:{first_token}:6601:0"
            assert ledger_rows[0].amount == cut
        assert source.offsets == [0]
        partial_files = list((staging_root / f".job-{job_id}" / "sources").rglob("*.audio"))
        assert len(partial_files) == 1
        assert partial_files[0].stat().st_size == cut
        assert published == []

        event.clear()
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.attempts == 1
            assert job.extra.get("bytes") == len(TINY_FLAC)
            assert "partial_bytes" not in job.extra
            runs = db.scalars(
                select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.id)
            ).all()
            assert [run.status for run in runs] == ["stopped", "done"]
            second_token = runs[1].claim_token
            usage = db.scalars(select(UsageDaily)).one()
            assert usage.tracks == 1
            assert usage.bytes == len(TINY_FLAC)
            ledger_rows = db.scalars(
                select(UsageLedger)
                .where(UsageLedger.kind == "download_bytes")
                .order_by(UsageLedger.id)
            ).all()
            assert len(ledger_rows) == 2
            assert [row.dedupe_key for row in ledger_rows] == [
                f"xfer:{first_token}:6601:0",
                f"xfer:{second_token}:6601:0",
            ]
            assert [row.amount for row in ledger_rows] == [
                cut,
                len(TINY_FLAC) - cut,
            ]
            assert sum(row.amount for row in ledger_rows) == len(TINY_FLAC)
    assert source.offsets == [0, cut]
    assert len(processed) == 1
    assert len(published) == 1
    assert list(staging_root.iterdir()) == []
    assert list((library_root / "Resume Artist" / "Resume Album (2022)").glob("*.flac"))


def test_large_track_exceeding_remaining_quota_stops_mid_transfer(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5701",
        title="Quota Album",
        artist="Quota Artist",
        track_id="6701",
        track_title="Quota Song",
        isrc="USQTA2400001",
    )
    chunks = [b"a" * 40, b"b" * 40, b"c" * 40]

    class ChunkedSource(CompletingSource):
        def download(
            self,
            track_id: str,
            target: Path,
            *,
            on_bytes: Callable[[int], None] | None = None,
        ) -> None:
            destination = Path(target)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as handle:
                for chunk in chunks:
                    if on_bytes is not None:
                        on_bytes(len(chunk))
                    handle.write(chunk)
            self.downloads.append((track_id, destination))

    source = ChunkedSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USQTA2400001": "quota-mbid-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            user = User(
                name="Quota Mid Transfer",
                role="member",
                auth_source="bootstrap",
                quota_gb_week=1,
            )
            db.add(user)
            db.flush()
            db.add(
                UsageLedger(
                    user_id=user.id,
                    kind="download_bytes",
                    amount=GIB - 70,
                    job_id=None,
                )
            )
            db.commit()
            user_id = int(user.id)
        job_id = _queue_download_job(factory, "5701", user_id=user_id)
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.claim_token is None
            assert job.extra.get("phase") == "staging"
            crossed_bytes = len(chunks[0]) + len(chunks[1])
            assert job.extra.get("bytes") == crossed_bytes
            assert job.next_run > utcnow()
            runs = db.scalars(
                select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.id)
            ).all()
            assert [run.status for run in runs] == ["deferred"]
            deferred_token = runs[0].claim_token
            total = db.scalar(
                select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(
                    UsageLedger.user_id == user_id,
                    UsageLedger.kind == "download_bytes",
                )
            )
            assert total == (GIB - 70) + crossed_bytes
            transfer_rows = db.scalars(
                select(UsageLedger).where(
                    UsageLedger.user_id == user_id,
                    UsageLedger.kind == "download_bytes",
                    UsageLedger.dedupe_key.is_not(None),
                )
            ).all()
            assert len(transfer_rows) == 1
            assert transfer_rows[0].amount == crossed_bytes
            assert (
                transfer_rows[0].dedupe_key
                == f"xfer:{deferred_token}:6701:0"
            )
            usage = db.scalars(select(UsageDaily)).one()
            assert usage.tracks == 0
            assert usage.bytes == crossed_bytes
        partial = staging_root / f".job-{job_id}" / "sources" / "6701.audio"
        assert partial.is_file()
        assert partial.read_bytes() == chunks[0]


def test_transfer_meter_counts_crossing_chunk_before_raising(
    fresh_db_url: str,
) -> None:
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            user = User(
                name="Meter Member",
                role="member",
                auth_source="bootstrap",
                quota_gb_week=1,
            )
            db.add(user)
            db.flush()
            job = Job(
                kind="download",
                payload={},
                status="running",
                progress=0,
                user_id=int(user.id),
                claim_token="tok-cross",
            )
            db.add(job)
            db.commit()
            user_id = int(user.id)
            job_id = int(job.id)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            meter = library._TransferMeter(db, job, "t-cross", remaining=5)
            meter.on_bytes(3)
            with pytest.raises(QuotaExceeded):
                meter.on_bytes(3)
            assert meter.transferred == 6
            meter.flush()
        with factory() as db:
            rows = db.scalars(
                select(UsageLedger).where(UsageLedger.user_id == user_id)
            ).all()
            assert len(rows) == 1
            assert rows[0].amount == 6
            assert rows[0].dedupe_key == "xfer:tok-cross:t-cross:0"


def test_transfer_meter_duplicate_flush_key_not_double_counted(
    fresh_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from musicbuddy.core import quota as quota_module

    original_record_bytes = quota_module.record_bytes
    keys: list[str | None] = []

    def duplicate_record_bytes(
        db: Session,
        user_id: int | None,
        amount: int,
        job_id: int | None,
        *,
        key: str | None = None,
    ) -> None:
        keys.append(key)
        original_record_bytes(db, user_id, amount, job_id, key=key)
        original_record_bytes(db, user_id, amount, job_id, key=key)

    monkeypatch.setattr(library.quota, "record_bytes", duplicate_record_bytes)
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            user = User(
                name="Dup Member",
                role="member",
                auth_source="bootstrap",
                quota_gb_week=1,
            )
            db.add(user)
            db.flush()
            job = Job(
                kind="download",
                payload={},
                status="running",
                progress=0,
                user_id=int(user.id),
                claim_token="tok-dup",
            )
            db.add(job)
            db.commit()
            user_id = int(user.id)
            job_id = int(job.id)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            meter = library._TransferMeter(db, job, "t-dup", remaining=None)
            meter.on_bytes(10)
            meter.flush()
            meter.flush()
        assert keys == ["xfer:tok-dup:t-dup:0"]
        with factory() as db:
            rows = db.scalars(
                select(UsageLedger).where(UsageLedger.user_id == user_id)
            ).all()
            assert len(rows) == 1
            assert rows[0].amount == 10
            assert rows[0].dedupe_key == "xfer:tok-dup:t-dup:0"


def test_deferred_then_retried_transfer_after_aging_counts_in_current_window(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from musicbuddy.core import quota as quota_module

    album = single_track_album(
        album_id="5801",
        title="Aged Album",
        artist="Aged Artist",
        track_id="6801",
        track_title="Aged Song",
        isrc="USAGD2400001",
    )
    chunks = [b"a" * 4, b"b" * 4, b"c" * 4]

    class ChunkedSource(CompletingSource):
        def download(
            self,
            track_id: str,
            target: Path,
            *,
            on_bytes: Callable[[int], None] | None = None,
        ) -> None:
            destination = Path(target)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as handle:
                for chunk in chunks:
                    if on_bytes is not None:
                        on_bytes(len(chunk))
                    handle.write(chunk)
            self.downloads.append((track_id, destination))

    source = ChunkedSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USAGD2400001": "aged-mbid-1"}
    )

    def fake_publish(staged: Path, destination: Path) -> None:
        shutil.copytree(staged, destination)

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)
    monkeypatch.setattr(library, "publish_album", fake_publish)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            user = User(
                name="Aged Member",
                role="member",
                auth_source="bootstrap",
                quota_gb_week=1,
            )
            db.add(user)
            db.flush()
            db.add(
                UsageLedger(
                    user_id=user.id,
                    kind="download_bytes",
                    amount=GIB - 5,
                    job_id=None,
                )
            )
            db.commit()
            user_id = int(user.id)
        job_id = _queue_download_job(factory, "5801", user_id=user_id)
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.extra.get("phase") == "staging"
            assert job.extra.get("bytes") == 8
            rows = db.scalars(
                select(UsageLedger).where(UsageLedger.user_id == user_id)
            ).all()
            aged = utcnow() - timedelta(days=8)
            for row in rows:
                row.created_at = aged
            job.next_run = utcnow()
            db.commit()
            assert quota_module.used(db, user_id, "download_bytes") == 0
        before_retry = utcnow()
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.extra.get("bytes") == 8 + 12
            transfer_rows = db.scalars(
                select(UsageLedger)
                .where(
                    UsageLedger.user_id == user_id,
                    UsageLedger.kind == "download_bytes",
                    UsageLedger.dedupe_key.is_not(None),
                )
                .order_by(UsageLedger.id)
            ).all()
            assert [row.amount for row in transfer_rows] == [8, 12]
            assert len({row.dedupe_key for row in transfer_rows}) == 2
            assert transfer_rows[0].created_at < transfer_rows[1].created_at
            assert transfer_rows[1].created_at >= before_retry
            assert quota_module.used(db, user_id, "download_bytes") == 12


def test_staged_tracks_are_not_quota_gated_or_recharged(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = single_track_album(
        album_id="5751",
        title="Staged Album",
        artist="Staged Artist",
        track_id="6751",
        track_title="Staged Song",
        isrc="USSTG2400001",
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSTG2400001": "staged-mbid-1"}
    )

    def fake_publish(staged: Path, destination: Path) -> None:
        assert Path(staged).is_dir()
        assert not Path(destination).exists()
        shutil.copytree(staged, destination)

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)
    monkeypatch.setattr(library, "publish_album", fake_publish)
    event = threading.Event()
    monkeypatch.setattr(control, "_shutdown_event", event)

    def interrupting_sleep(seconds: float) -> None:
        event.set()

    monkeypatch.setattr(library, "sleep", interrupting_sleep)
    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    track_bytes = len(fake_transfer_payload("6751"))
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            user = User(
                name="Staged Member",
                role="member",
                auth_source="bootstrap",
                quota_gb_week=1,
            )
            db.add(user)
            db.commit()
            user_id = int(user.id)
        job_id = _queue_download_job(factory, "5751", user_id=user_id)
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.extra.get("phase") == "staging"
            assert job.extra.get("bytes") == track_bytes
            db.add(
                UsageLedger(
                    user_id=user_id,
                    kind="download_bytes",
                    amount=GIB,
                    job_id=None,
                )
            )
            db.commit()
            exhausted = db.scalar(
                select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(
                    UsageLedger.user_id == user_id,
                    UsageLedger.kind == "download_bytes",
                )
            )
            assert exhausted == GIB + track_bytes
        assert len(source.downloads) == 1

        event.clear()
        monkeypatch.setattr(library, "sleep", lambda seconds: None)
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "done"
            assert job.progress == 100
            assert job.extra.get("phase") == "confirmed"
            total = db.scalar(
                select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(
                    UsageLedger.user_id == user_id,
                    UsageLedger.kind == "download_bytes",
                )
            )
            assert total == GIB + track_bytes
        assert len(source.downloads) == 1
        assert (library_root / "Staged Artist" / "Staged Album (2022)").is_dir()


@pytest.mark.parametrize("include_release_id", [False, True])
def test_download_marks_origin_and_chosen_release_for_alternate_edition(
    include_release_id: bool,
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = single_track_album(
        album_id="8101",
        title="Edition Album",
        artist="Edition Artist",
        track_id="9101",
        track_title="Standard Track",
        isrc="USEDI2400001",
    )
    requested.update(
        {
            "date": "2021-01-01",
            "year": 2021,
            "explicit": False,
            "quality": "LOSSLESS",
            "deluxe": False,
            "track_count": 1,
        }
    )
    alternate = single_track_album(
        album_id="8102",
        title="Edition Album",
        artist="Edition Artist",
        track_id="9102",
        track_title="Deluxe Track",
        isrc="USEDI2400002",
    )
    alternate.update(
        {
            "date": "2021-06-01",
            "year": 2021,
            "explicit": True,
            "quality": "HI_RES_LOSSLESS",
            "deluxe": True,
            "track_count": 1,
        }
    )
    source = CompletingSource([requested, alternate])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={
            "USEDI2400001": "rec-edition-std",
            "USEDI2400002": "rec-edition-del",
        }
    )

    def fake_publish(staged: Path, destination: Path) -> None:
        assert Path(staged).is_dir()
        assert not Path(destination).exists()
        shutil.copytree(staged, destination)

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)
    monkeypatch.setattr(library, "publish_album", fake_publish)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(name="Edition Artist", extra={})
            db.add(artist)
            db.flush()
            origin = Release(
                artist_id=artist.id,
                title="Edition Album",
                source="tidal",
                tidal_id="8101",
                status="queued",
            )
            chosen = Release(
                artist_id=artist.id,
                title="Edition Album",
                source="tidal",
                tidal_id="8102",
                status="queued",
            )
            db.add_all([origin, chosen])
            db.commit()
            origin_id = int(origin.id)
            chosen_id = int(chosen.id)
        payload: dict[str, Any] = {"tidal_id": "8101"}
        if include_release_id:
            payload["release_id"] = origin_id
        job_id = create_job(factory, "download", payload)
        run_job(factory, job_id, settings)
        with factory() as db:
            origin_row = db.get(Release, origin_id)
            chosen_row = db.get(Release, chosen_id)
            assert origin_row is not None
            assert chosen_row is not None
            assert origin_row.status == "downloaded"
            assert chosen_row.status == "downloaded"
            album_row = db.scalar(select(Album).where(Album.tidal_id == "8102"))
            assert album_row is not None
            assert origin_row.album_id == album_row.id
            assert chosen_row.album_id == album_row.id
            album_8101 = db.scalar(select(Album).where(Album.tidal_id == "8101"))
            assert album_8101 is None


def test_provider_blocked_during_edition_selection_defers_job(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    until = utcnow() + timedelta(minutes=5)
    album = single_track_album(
        album_id="8201",
        title="Blocked Album",
        artist="Blocked Artist",
        track_id="9201",
        track_title="Blocked Song",
        isrc="USBLK2400001",
    )

    class BlockedSource(CompletingSource):
        def discography(self, artist_id: str) -> list[dict[str, Any]]:
            raise ProviderBlocked("tidal", until)

    source = BlockedSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USBLK2400001": "blocked-mbid-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(factory, "8201")
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.claim_token is None
            assert job.started_at is None
            assert job.next_run == until
            runs = db.scalars(
                select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.id)
            ).all()
            assert [run.status for run in runs] == ["deferred"]
    assert source.downloads == []


def test_tidal_artwork_uses_fetch_tidal_artwork(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cover_url = "https://resources.tidal.com/images/cover.jpg?token=secret"
    album = single_track_album(
        album_id="5901",
        title="Art Album",
        artist="Art Artist",
        track_id="6901",
        track_title="Art Song",
        isrc="USART2400001",
        cover=cover_url,
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USART2400001": "art-mbid-1"}
    )

    def fake_publish(staged: Path, destination: Path) -> None:
        shutil.copytree(staged, destination)

    artwork_calls: list[tuple[Any, Any, str, int]] = []

    def fake_tidal_artwork(
        db: Session,
        settings: Any,
        url: str,
        *,
        max_bytes: int,
    ) -> bytes:
        artwork_calls.append((db, settings, url, max_bytes))
        return b"\xff\xd8\xfftidal-cover"

    def unexpected_fetch(*args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("fetch_bytes must not handle TIDAL artwork")

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)
    monkeypatch.setattr(library, "publish_album", fake_publish)
    monkeypatch.setattr(library, "fetch_tidal_artwork", fake_tidal_artwork)
    monkeypatch.setattr(library, "fetch_bytes", unexpected_fetch)
    library_root = tmp_path / "library"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(factory, "download", {"tidal_id": "5901"})
        run_job(factory, job_id, settings)
    assert len(artwork_calls) == 1
    _db, called_settings, called_url, max_bytes = artwork_calls[0]
    assert called_settings is settings
    assert called_url == cover_url
    assert max_bytes == library.MAX_ARTWORK_BYTES
    album_dir = library_root / "Art Artist" / "Art Album (2022)"
    assert (album_dir / "cover.jpg").read_bytes() == b"\xff\xd8\xfftidal-cover"


def test_download_start_fills_empty_album_cover(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cover_url = "https://resources.tidal.com/images/filled-cover.jpg"
    album = single_track_album(
        album_id="5902",
        title="Cover Fill Album",
        artist="Cover Fill Artist",
        track_id="6902",
        track_title="Cover Fill Song",
        isrc="USFILL240001",
        cover=cover_url,
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USFILL240001": "fill-cover-mbid-1"}
    )

    def fake_publish(staged: Path, destination: Path) -> None:
        shutil.copytree(staged, destination)

    library_root = tmp_path / "library"
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(
                name="Cover Fill Artist",
                tidal_id="7001",
                monitored=False,
                policy="all",
                extra={},
            )
            db.add(artist)
            db.flush()
            db.add(
                Album(
                    artist_id=artist.id,
                    title="Cover Fill Album",
                    tidal_id="5902",
                    kind="album",
                    status="wanted",
                    cover=None,
                    extra={},
                )
            )
            db.commit()

        seen_covers: list[str | None] = []

        def checking_process_track(
            source_file: Path,
            target: Path,
            metadata: dict[str, Any],
            cover: bytes | None = None,
        ) -> None:
            with factory() as check_db:
                row = check_db.scalar(
                    select(Album).where(Album.tidal_id == "5902")
                )
                seen_covers.append(row.cover if row is not None else None)
            write_processed_flac(source_file, target, metadata, cover)

        monkeypatch.setattr(library, "source_for", lambda db, settings: source)
        monkeypatch.setattr(
            library, "musicbrainz_provider_for", lambda db, settings: fake_mb
        )
        monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
        monkeypatch.setattr(library, "process_track", checking_process_track)
        monkeypatch.setattr(library, "publish_album", fake_publish)
        monkeypatch.setattr(
            library,
            "_fetch_cover",
            lambda db, url, settings: b"\xff\xd8\xffcover",
        )
        job_id = create_job(factory, "download", {"tidal_id": "5902"})
        run_job(factory, job_id, settings)

        assert seen_covers == [cover_url]
        with factory() as db:
            row = db.scalar(select(Album).where(Album.tidal_id == "5902"))
            assert row is not None
            assert row.cover == cover_url


def test_provider_blocked_during_artwork_defers_job(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    until = utcnow() + timedelta(minutes=9)
    album = single_track_album(
        album_id="5951",
        title="Art Block Album",
        artist="Art Block Artist",
        track_id="6951",
        track_title="Art Block Song",
        isrc="USARB2400001",
        cover="https://resources.tidal.com/images/blocked.jpg",
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USARB2400001": "art-block-mbid-1"}
    )

    def blocked_artwork(
        db: Session,
        settings: Any,
        url: str,
        *,
        max_bytes: int,
    ) -> bytes:
        raise ProviderBlocked("tidal", until)

    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_processed_flac)
    monkeypatch.setattr(library, "fetch_tidal_artwork", blocked_artwork)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(factory, "5951")
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.next_run == until
            runs = db.scalars(
                select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.id)
            ).all()
            assert [run.status for run in runs] == ["deferred"]
    assert source.downloads == []


def test_download_start_cover_backfill_lost_claim_writes_nothing(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cover_url = "https://resources.tidal.com/images/lost-claim-cover.jpg"
    album = single_track_album(
        album_id="5903",
        title="Lost Claim Album",
        artist="Lost Claim Artist",
        track_id="6903",
        track_title="Lost Claim Song",
        isrc="USLOST240001",
        cover=cover_url,
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USLOST240001": "lost-claim-mbid-1"}
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(
                name="Lost Claim Artist",
                tidal_id="7001",
                monitored=False,
                policy="all",
                extra={},
            )
            db.add(artist)
            db.flush()
            db.add(
                Album(
                    artist_id=artist.id,
                    title="Lost Claim Album",
                    tidal_id="5903",
                    kind="album",
                    status="wanted",
                    cover=None,
                    extra={},
                )
            )
            db.commit()
        job_id = create_job(factory, "download", {"tidal_id": "5903"})

        class LosingClaimSource(CompletingSource):
            def album(self, album_id: str) -> dict[str, Any]:
                detail = super().album(album_id)
                with factory() as other:
                    row = other.get(Job, job_id)
                    assert row is not None
                    row.status = "cancelled"
                    other.commit()
                return detail

        source = LosingClaimSource([album])
        monkeypatch.setattr(library, "source_for", lambda db, settings: source)
        monkeypatch.setattr(
            library, "musicbrainz_provider_for", lambda db, settings: fake_mb
        )
        monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)

        with pytest.raises(JobStopped) as excinfo:
            run_job(factory, job_id, settings)
        assert excinfo.value.status == "cancelled"
        with factory() as db:
            row = db.scalar(select(Album).where(Album.tidal_id == "5903"))
            assert row is not None
            assert row.cover is None


def test_download_start_cover_backfill_stops_on_shutdown(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cover_url = "https://resources.tidal.com/images/shutdown-cover.jpg"
    album = single_track_album(
        album_id="5904",
        title="Shutdown Cover Album",
        artist="Shutdown Cover Artist",
        track_id="6904",
        track_title="Shutdown Cover Song",
        isrc="USSHUT240001",
        cover=cover_url,
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USSHUT240001": "shutdown-cover-mbid-1"}
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(
                name="Shutdown Cover Artist",
                tidal_id="7001",
                monitored=False,
                policy="all",
                extra={},
            )
            db.add(artist)
            db.flush()
            db.add(
                Album(
                    artist_id=artist.id,
                    title="Shutdown Cover Album",
                    tidal_id="5904",
                    kind="album",
                    status="wanted",
                    cover=None,
                    extra={},
                )
            )
            db.commit()
        job_id = create_job(factory, "download", {"tidal_id": "5904"})
        event = threading.Event()
        event.set()
        monkeypatch.setattr(control, "_shutdown_event", event)
        monkeypatch.setattr(library, "source_for", lambda db, settings: source)
        monkeypatch.setattr(
            library, "musicbrainz_provider_for", lambda db, settings: fake_mb
        )
        monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)

        with pytest.raises(ShutdownRequested):
            run_job(factory, job_id, settings)
        with factory() as db:
            row = db.scalar(select(Album).where(Album.tidal_id == "5904"))
            assert row is not None
            assert row.cover is None


def test_download_start_cover_backfill_stops_on_shutdown_after_claim_lock(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cover_url = "https://resources.tidal.com/images/late-shutdown-cover.jpg"
    album = single_track_album(
        album_id="5905",
        title="Late Shutdown Album",
        artist="Late Shutdown Artist",
        track_id="6905",
        track_title="Late Shutdown Song",
        isrc="USLATE240001",
        cover=cover_url,
    )
    source = CompletingSource([album])
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USLATE240001": "late-shutdown-mbid-1"}
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(
                name="Late Shutdown Artist",
                tidal_id="7001",
                monitored=False,
                policy="all",
                extra={},
            )
            db.add(artist)
            db.flush()
            db.add(
                Album(
                    artist_id=artist.id,
                    title="Late Shutdown Album",
                    tidal_id="5905",
                    kind="album",
                    status="wanted",
                    cover=None,
                    extra={},
                )
            )
            db.commit()
        job_id = create_job(factory, "download", {"tidal_id": "5905"})
        event = threading.Event()
        monkeypatch.setattr(control, "_shutdown_event", event)
        original_revalidate = library._revalidate_job_claim

        def revalidate_then_shutdown(
            db: Session, job: Job, expected_token: str | None
        ) -> None:
            original_revalidate(db, job, expected_token)
            event.set()

        monkeypatch.setattr(
            library, "_revalidate_job_claim", revalidate_then_shutdown
        )
        monkeypatch.setattr(library, "source_for", lambda db, settings: source)
        monkeypatch.setattr(
            library, "musicbrainz_provider_for", lambda db, settings: fake_mb
        )
        monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)

        with pytest.raises(ShutdownRequested):
            run_job(factory, job_id, settings)
        with factory() as db:
            row = db.scalar(select(Album).where(Album.tidal_id == "5905"))
            assert row is not None
            assert row.cover is None


def test_upgrade_install_preserves_existing_file_mode(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = CompletingSource(
        [
            single_track_album(
                album_id="5910",
                track_id="6910",
                title="Mode Album",
                artist="Mode Artist",
                track_title="Mode Song",
                isrc="USMOD2400001",
            )
        ]
    )
    fake_mb = FakeMusicBrainzProvider(
        recordings_by_isrc={"USMOD2400001": "mode-mbid-1"}
    )
    monkeypatch.setattr(library, "source_for", lambda db, settings: source)
    monkeypatch.setattr(library, "musicbrainz_provider_for", lambda db, settings: fake_mb)
    monkeypatch.setattr(library, "plex_library_provider_for", lambda settings: None)
    monkeypatch.setattr(library, "process_track", write_hi_res_processed_flac)

    library_root = tmp_path / "library"
    staging_root = tmp_path / "staging"
    album_dir = library_root / "Mode Artist" / "Mode Album (2022)"
    existing = album_dir / "01 - Mode Song.flac"
    write_flac(
        existing,
        {
            "TITLE": "Mode Song",
            "ALBUM": "Mode Album",
            "ALBUMARTIST": "Mode Artist",
            "ARTIST": "Mode Artist",
            "ISRC": "USMOD2400001",
            "TIDAL_TRACK_ID": "6910",
        },
    )
    existing.chmod(0o640)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(staging_root),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = create_job(
            factory, "download", {"tidal_id": "5910"}, extra={"upgrade": True}
        )
        run_job(factory, job_id, settings)

        assert FLAC(existing).info.sample_rate == 96000
        assert stat.S_IMODE(existing.stat().st_mode) == 0o640


def test_set_installed_mode_errno_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "installed.flac"
    path.write_bytes(b"x")
    fd = os.open(path, os.O_RDONLY)
    try:
        def raise_eperm(fd_arg: int, mode: int) -> None:
            raise PermissionError(errno.EPERM, "chmod not permitted")

        monkeypatch.setattr(library.os, "fchmod", raise_eperm)
        library._set_installed_mode(fd, 0o640, path)

        def raise_eacces(fd_arg: int, mode: int) -> None:
            raise PermissionError(errno.EACCES, "permission denied")

        monkeypatch.setattr(library.os, "fchmod", raise_eacces)
        with pytest.raises(PermissionError):
            library._set_installed_mode(fd, 0o640, path)
    finally:
        os.close(fd)


def test_replace_marker_is_not_treated_as_audio(tmp_path: Path) -> None:
    album = tmp_path / "Artist" / "Album"
    album.mkdir(parents=True)
    track = album / "01 - Song.flac"
    track.write_bytes(b"flac")
    marker = album / ".mb-replace-op"
    marker.write_text("job1", encoding="utf-8")

    sidecar_index: dict[str, list[str]] = {}
    found = library._iter_audio_files(album, sidecar_index)

    assert [relative.as_posix() for _path, relative in found] == [
        "01 - Song.flac"
    ]
    assert sidecar_index == {"": []}


def test_download_publish_deferred_during_resync_cleanup(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5301")
    _source, _processed, published = install_download_doubles(monkeypatch, album)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(
                name="Pacing Artist",
                tidal_id="7001",
                monitored=True,
                policy="all",
                release_types=["album"],
                extra={},
            )
            db.add(artist)
            db.flush()
            db.add(
                Job(
                    kind="artist_resync",
                    status="running",
                    priority=10,
                    payload={"artist_id": int(artist.id)},
                    extra={"stage": "cleanup", "manifest": {}, "done_album_ids": []},
                    claim_token="cleanup-claim",
                )
            )
            db.commit()
        job_id = _queue_download_job(factory, "5301")
        before = utcnow()
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.attempts == 0
            assert job.claim_token is None
            assert job.next_run is not None
            assert job.next_run > before + timedelta(minutes=4)
            assert db.scalars(select(Album)).all() == []
    assert published == []


def test_download_publish_enqueues_listen_match_in_publish_transaction(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5321")
    install_download_doubles(monkeypatch, album)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(factory, "5321")
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None and job.status == "done", (job.error, job.extra)
            matches = db.scalars(
                select(Job).where(Job.kind == "listen_match")
            ).all()
            assert len(matches) == 1
            assert matches[0].payload == {
                "trigger": "download",
                "job_id": job_id,
            }


def test_download_publish_rolls_back_listen_match_with_publish_commit(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5331")
    install_download_doubles(monkeypatch, album)
    original_enqueue = library.enqueue

    def failing_enqueue(
        db: Session,
        kind: str,
        owner_id: int | None,
        payload: dict[str, Any],
        *,
        priority: int = 0,
    ) -> Any:
        if kind == "listen_match":
            raise RuntimeError("listen enqueue boom")
        return original_enqueue(
            db, kind, owner_id, payload, priority=priority
        )

    monkeypatch.setattr(library, "enqueue", failing_enqueue)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(factory, "5331")
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert "listen enqueue boom" in (job.error or "")
            assert db.scalars(select(Album)).all() == []
            matches = db.scalars(
                select(Job).where(Job.kind == "listen_match")
            ).all()
            assert matches == []


def test_download_published_recovery_enqueues_listen_match(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5341")
    install_download_doubles(monkeypatch, album)

    class FlakyPlex:
        def __init__(self) -> None:
            self.fail_first = True

        def scan_album(self, path: Path) -> None:
            del path

        def confirm_album(
            self, path: Path, *, title: str, artist: str | None = None
        ) -> bool:
            del path, title, artist
            if self.fail_first:
                self.fail_first = False
                return False
            return True

    plex = FlakyPlex()
    monkeypatch.setattr(
        library, "plex_library_provider_for", lambda settings: plex
    )
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(factory, "5341")
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "queued"
            assert job.extra.get("phase") == "published"
            matches = db.scalars(
                select(Job).where(Job.kind == "listen_match")
            ).all()
            assert len(matches) == 1
            assert matches[0].payload == {
                "trigger": "download",
                "job_id": job_id,
            }
            for match in matches:
                db.delete(match)
            job.next_run = utcnow()
            db.commit()
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None and job.status == "done", (job.error, job.extra)
            matches = db.scalars(
                select(Job).where(Job.kind == "listen_match")
            ).all()
            assert len(matches) == 1
            assert matches[0].payload == {
                "trigger": "download",
                "job_id": job_id,
            }


def test_resync_download_publish_fails_when_destination_folder_is_non_empty(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5352")
    _source, _processed, published = install_download_doubles(monkeypatch, album)
    library_root = tmp_path / "library"
    destination = library_root / "Pacing Artist" / "Pacing Album (2022)"
    destination.mkdir(parents=True)
    (destination / "existing.txt").write_text("keep", encoding="utf-8")
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        job_id = _queue_download_job(
            factory, "5352", extra={"resync_job_id": 99}
        )
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.attempts = dispatch.MAX_ATTEMPTS - 1
            db.commit()
        assert dispatch.run_next(settings) is True
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.status == "failed"
            assert "Destination folder already has files; not replacing" in (
                job.error or ""
            )
    assert published == []
    assert (destination / "existing.txt").read_text(encoding="utf-8") == "keep"


def test_resync_cleanup_and_download_queued_mid_cleanup_both_complete(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5351")
    _source, _processed, published = install_download_doubles(monkeypatch, album)
    resync_source = FakeSourceProvider(
        artists=[{"id": "7001", "name": "Pacing Artist"}],
        albums=[album],
    )

    class _NoScan:
        def scan_album(self, path: Path) -> None:
            del path

    monkeypatch.setattr(
        resync, "library_provider_for", lambda settings_arg: _NoScan()
    )
    monkeypatch.setattr(
        resync,
        "source_for",
        lambda db, settings_arg, max_wait=None: resync_source,
    )
    library_root = tmp_path / "library"
    library_root.mkdir()
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(library_root),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    track_relative = "Pacing Artist/Pacing Album (2022)/01 - First Song.flac"
    track_path = library_root / track_relative
    track_path.parent.mkdir(parents=True, exist_ok=True)
    track_path.write_bytes(TINY_FLAC)
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(
                name="Pacing Artist",
                tidal_id="7001",
                monitored=True,
                policy="all",
                release_types=["album"],
                extra={},
            )
            db.add(artist)
            db.flush()
            db.add(Link(key=DOWNLOAD_LINK_KEY, secret="secret", extra={}))
            owned = Album(
                artist_id=artist.id,
                title="Pacing Album",
                tidal_id="5351",
                status="owned",
                kind="album",
                release_date=date(2022, 4, 5),
                extra={},
            )
            db.add(owned)
            db.flush()
            db.add(
                Track(
                    album_id=owned.id,
                    title="First Song",
                    path=track_relative,
                    confidence=1.0,
                    extra={},
                )
            )
            db.commit()
            artist_id = int(artist.id)
            preview = resync.build_preview(
                db,
                db.get(Artist, artist_id),
                settings,
                discography=resync_source.discography("7001"),
            )
            assert preview.blockers == []
            resync_job = Job(
                kind="artist_resync",
                status="queued",
                priority=0,
                payload={"artist_id": artist_id, "version": preview.version},
                extra={
                    "stage": "cleanup",
                    "done_album_ids": [],
                    "manifest": preview.manifest,
                    "expected_version": preview.version,
                },
            )
            db.add(resync_job)
            db.commit()
            resync_job_id = int(resync_job.id)

        queued: list[int] = []
        original_blocking = resync._cleanup_blocking_download_exists

        def queue_download_then_check(
            db: Session,
            artist_id_arg: int,
            *,
            extra_tidal_ids: set[str] | None = None,
        ) -> bool:
            if not queued:
                with factory() as other:
                    download = Job(
                        kind="download",
                        status="queued",
                        priority=0,
                        payload={"tidal_id": "5351"},
                        extra={},
                        attempts=0,
                        progress=0,
                        next_run=utcnow(),
                    )
                    other.add(download)
                    other.commit()
                    queued.append(int(download.id))
            return original_blocking(
                db, artist_id_arg, extra_tidal_ids=extra_tidal_ids
            )

        monkeypatch.setattr(
            resync, "_cleanup_blocking_download_exists", queue_download_then_check
        )
        assert dispatch.run_next(settings) is True
        assert len(queued) == 1
        with factory() as db:
            row = db.get(Job, resync_job_id)
            assert row is not None and row.status == "done", (row.error, row.extra)
            download = db.get(Job, queued[0])
            assert download is not None
            assert download.status == "queued"
            assert download.payload == {"tidal_id": "5351"}
            assert download.extra.get("resync_job_id") == resync_job_id

        assert dispatch.run_next(settings) is True
        with factory() as db:
            download = db.get(Job, queued[0])
            assert download is not None and download.status == "done", (
                download.error,
                download.extra,
            )
            row = db.get(Job, resync_job_id)
            assert row is not None and row.status == "done"
    assert len(published) == 1

def test_select_album_edition_exact_requested_id_disables_substitution() -> None:
    def edition(album_id: str, title: str, track_id: str, **overrides: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": album_id,
            "title": title,
            "artist": "Edition Artist",
            "artist_id": "7001",
            "cover": None,
            "date": "2020-01-01",
            "kind": "album",
            "year": 2020,
            "barcode": "0123456789012",
            "explicit": False,
            "quality": "LOSSLESS",
            "immersive": False,
            "deluxe": False,
            "complete": True,
            "tracks": [
                {
                    "id": track_id,
                    "title": "Song",
                    "artist": "Edition Artist",
                    "artists": ["Edition Artist"],
                    "disc": 1,
                    "discs": 1,
                    "track": 1,
                    "isrc": "USEDT2400001",
                }
            ],
        }
        row.update(overrides)
        return row

    source = FakeSourceProvider(
        artists=[{"id": "7001", "name": "Edition Artist"}],
        albums=[
            edition("8001", "Shared Title", "9001"),
            edition(
                "8002",
                "Shared Title",
                "9002",
                date="2021-02-03",
                year=2021,
                explicit=True,
                quality="HI_RES_LOSSLESS",
                deluxe=True,
            ),
        ],
    )
    raw = source.album("8001")

    chosen = library._select_album_edition(source, raw)
    assert chosen["id"] == "8002"

    exact = library._select_album_edition(source, raw, requested_id="8001")
    assert exact["id"] == "8001"
    assert [track["id"] for track in exact["tracks"]] == ["9001"]

    with pytest.raises(
        library.LibraryJobError,
        match="TIDAL no longer offers this exact release",
    ):
        library._select_album_edition(source, raw, requested_id="8002")


def test_resync_download_uses_exact_release_and_publishes_into_reserved_row(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5361")
    _source, processed, published = install_download_doubles(monkeypatch, album)
    original_select = library._select_album_edition
    selected_exact: list[str | None] = []

    def select_spy(
        source_arg: Any, album_arg: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        selected_exact.append(kwargs.get("requested_id"))
        return original_select(source_arg, album_arg, **kwargs)

    monkeypatch.setattr(library, "_select_album_edition", select_spy)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            artist = Artist(
                name="Pacing Artist",
                tidal_id="7001",
                monitored=True,
                policy="all",
                release_types=["album"],
                extra={},
            )
            db.add(artist)
            db.flush()
            reserved = Album(
                artist_id=artist.id,
                title="Pacing Album",
                tidal_id="5361",
                status="wanted",
                kind="album",
                release_date=date(2022, 4, 5),
                extra={},
            )
            db.add(reserved)
            db.commit()
            artist_id = int(artist.id)
            reserved_id = int(reserved.id)
        job_id = create_job(
            factory,
            "download",
            {"tidal_id": "5361"},
            extra={"resync_job_id": 77, "resync_album_id": reserved_id},
        )
        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None and job.extra.get("phase") == "confirmed", job.extra
            row = db.get(Album, reserved_id)
            assert row is not None
            assert row.status == "owned"
            assert row.tidal_id == "5361"
            assert int(row.artist_id) == artist_id
            assert db.scalars(select(Album).where(Album.tidal_id == "5361")).all() == [row]
            tracks = db.scalars(select(Track).where(Track.album_id == reserved_id)).all()
            assert len(tracks) == 2
            assert not [w for w in job_warnings(job) if "keeping the reserved artist" in w]
    assert selected_exact == ["5361"]
    assert [track_id for track_id, _path in _source.downloads] == ["6101", "6102"]
    assert len(processed) == 2
    assert len(published) == 1


def test_resync_download_keeps_reserved_artist_and_warns_on_canonical_mismatch(
    fresh_db_url: str,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    album = two_track_album(album_id="5362")
    album["artist"] = "Canonical Artist"
    album["artist_id"] = "7002"
    _source, _processed, published = install_download_doubles(monkeypatch, album)
    settings = settings_factory(
        database_url=fresh_db_url,
        library_path=str(tmp_path / "library"),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    with migrated_factory(fresh_db_url) as factory:
        with factory() as db:
            reserved_artist = Artist(
                name="Reserved Artist",
                tidal_id="7001",
                monitored=True,
                policy="all",
                release_types=["album"],
                extra={},
            )
            canonical_artist = Artist(
                name="Canonical Artist",
                tidal_id="7002",
                monitored=False,
                policy="all",
                release_types=["album"],
                extra={},
            )
            db.add_all([reserved_artist, canonical_artist])
            db.flush()
            reserved = Album(
                artist_id=reserved_artist.id,
                title="Pacing Album",
                tidal_id="5362",
                status="wanted",
                kind="album",
                release_date=date(2022, 4, 5),
                extra={},
            )
            db.add(reserved)
            db.commit()
            reserved_artist_id = int(reserved_artist.id)
            canonical_artist_id = int(canonical_artist.id)
            reserved_id = int(reserved.id)
        job_id = create_job(
            factory,
            "download",
            {"tidal_id": "5362"},
            extra={"resync_job_id": 78, "resync_album_id": reserved_id},
        )
        run_job(factory, job_id, settings)
        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None and job.extra.get("phase") == "confirmed", job.extra
            row = db.get(Album, reserved_id)
            assert row is not None
            assert int(row.artist_id) == reserved_artist_id
            assert row.status == "owned"
            assert db.get(Artist, canonical_artist_id) is not None
            warnings = job_warnings(job)
            assert any("keeping the reserved artist" in item for item in warnings), warnings
            tracks = db.scalars(select(Track).where(Track.album_id == reserved_id)).all()
            assert len(tracks) == 2
    assert len(published) == 1
