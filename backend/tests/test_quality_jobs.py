from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.db.listening import Listen
from musicbuddy.db.music import Album, Artist, Job, ReviewItem, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import listening, quality
from musicbuddy.jobs.control import JobStopped
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.tidal.fake import FakeSourceProvider

TINY_FLAC = base64.b64decode(
    "ZkxhQwAAACISABIAAAAQAAAQCsRC8AAACJ3qd1mm6BHm3yxYfVK3laE2hAAALg0AAABMYXZmNjIu"
    "MTIuMTAyAQAAABUAAABlbmNvZGVyPUxhdmY2Mi4xMi4xMDL/+HkYAAiccwAAAAAAAAUn"
)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _clean_tables(database_url: str) -> Iterator[None]:
    def clean() -> None:
        with psycopg.connect(database_url, autocommit=True) as conn:
            conn.execute(
                "TRUNCATE TABLE review_items, listens, tracks, albums, artists, "
                "jobs, app_settings RESTART IDENTITY CASCADE"
            )

    clean()
    yield
    clean()


def _album_meta(album_id: str, quality_name: str) -> dict[str, Any]:
    return {
        "id": album_id,
        "title": f"Album {album_id}",
        "artist": "Test Artist",
        "artist_id": "1001",
        "cover": None,
        "date": "2024-01-01",
        "kind": "album",
        "year": 2024,
        "barcode": None,
        "explicit": False,
        "quality": quality_name,
        "immersive": False,
        "deluxe": False,
        "tracks": [
            {
                "id": f"tidal-track-{album_id}",
                "title": "Tidal Track",
                "artist": "Test Artist",
                "artists": ["Test Artist"],
                "disc": 1,
                "discs": 1,
                "track": 1,
                "isrc": f"USAAA2400{album_id[-3:]}",
            }
        ],
    }


class RecordingSource(FakeSourceProvider):
    def __init__(self, *, albums: list[dict[str, Any]]) -> None:
        super().__init__(albums=albums)
        self.album_calls: list[str] = []

    def album(self, album_id: str) -> dict[str, Any]:
        self.album_calls.append(album_id)
        return super().album(album_id)


class BlockedSource(FakeSourceProvider):
    def __init__(self, until: datetime) -> None:
        super().__init__(albums=[])
        self._until = until

    def album(self, album_id: str) -> dict[str, Any]:
        del album_id
        raise ProviderBlocked("tidal", self._until)


def _artist(db: Session, name: str = "Test Artist") -> Artist:
    artist = Artist(name=name, extra={})
    db.add(artist)
    db.flush()
    return artist


def _album(
    db: Session,
    artist: Artist,
    *,
    title: str,
    tidal_id: str | None = None,
) -> Album:
    album = Album(
        artist_id=artist.id,
        title=title,
        tidal_id=tidal_id,
        kind="album",
        status="owned",
        extra={},
    )
    db.add(album)
    db.flush()
    return album


def _track(
    db: Session,
    album: Album,
    *,
    title: str,
    path: str,
    isrc: str | None = None,
    mbid: str | None = None,
    quality: dict[str, Any] | None = None,
    position: int = 1,
    disc: int = 1,
    extra: dict[str, Any] | None = None,
) -> Track:
    track_extra: dict[str, Any] = {"disc_number": disc, "track_number": position}
    if quality is not None:
        track_extra["quality"] = quality
    if extra:
        track_extra.update(extra)
    track = Track(
        album_id=album.id,
        title=title,
        path=path,
        isrc=isrc,
        mbid=mbid,
        confidence=1.0,
        extra=track_extra,
    )
    db.add(track)
    db.flush()
    return track


def _job(db: Session, kind: str) -> Job:
    job = Job(
        kind=kind,
        status="running",
        claim_token=f"{kind}-token",
        payload={},
        progress=0,
        attempts=1,
    )
    db.add(job)
    db.commit()
    return job


def _write_file(library: Path, relative: str, content: bytes) -> Path:
    target = library / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return target


LOSSY = {"format": "audio/mp4", "lossless": False, "bitrate": 320000}
LOSSLESS = {
    "format": "audio/flac",
    "lossless": True,
    "bit_depth": 16,
    "sample_rate": 44100,
}
HI_RES = {
    "format": "audio/flac",
    "lossless": True,
    "bit_depth": 24,
    "sample_rate": 192000,
}


class TestQualityScan:
    def test_enqueues_upgrade_only_when_strictly_better(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = settings_factory(library_path=str(tmp_path / "library"))
        artist = _artist(db)
        lossy_album = _album(db, artist, title="Lossy", tidal_id="2001")
        _track(db, lossy_album, title="Lossy Track", path="a/lossy.flac", quality=LOSSY)
        lossless_album = _album(db, artist, title="Lossless", tidal_id="2002")
        _track(
            db,
            lossless_album,
            title="Lossless Track",
            path="a/lossless.flac",
            quality=LOSSLESS,
        )
        hires_album = _album(db, artist, title="HiRes", tidal_id="2003")
        _track(db, hires_album, title="HiRes Track", path="a/hires.flac", quality=LOSSLESS)
        db.commit()

        source = RecordingSource(
            albums=[
                _album_meta("2001", "LOSSLESS"),
                _album_meta("2002", "LOSSLESS"),
                _album_meta("2003", "HI_RES_LOSSLESS"),
            ]
        )
        monkeypatch.setattr(quality, "source_for", lambda db_arg, settings_arg: source)

        job = _job(db, "quality_scan")
        quality.handle(db, job, settings)

        downloads = list(
            db.scalars(select(Job).where(Job.kind == "download").order_by(Job.id)).all()
        )
        assert [download.payload for download in downloads] == [
            {"tidal_id": "2001"},
            {"tidal_id": "2003"},
        ]
        for download in downloads:
            assert download.priority == PRIORITY["upgrade"] == 40
            assert download.user_id is None
            assert download.extra.get("upgrade") is True
            assert download.status == "queued"

    def test_respects_upgrades_enabled_false(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = settings_factory(library_path=str(tmp_path / "library"))
        settings_store.update(db, {"library": {"upgrades_enabled": False}})
        artist = _artist(db)
        album = _album(db, artist, title="Lossy", tidal_id="2001")
        _track(db, album, title="Lossy Track", path="a/lossy.flac", quality=LOSSY)
        db.commit()

        source = RecordingSource(albums=[_album_meta("2001", "LOSSLESS")])
        monkeypatch.setattr(quality, "source_for", lambda db_arg, settings_arg: source)

        job = _job(db, "quality_scan")
        quality.handle(db, job, settings)

        assert source.album_calls == []
        downloads = list(db.scalars(select(Job).where(Job.kind == "download")).all())
        assert downloads == []
        assert job.progress == 100

    def test_provider_blocked_propagates_for_dispatch_deferral(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = settings_factory(library_path=str(tmp_path / "library"))
        artist = _artist(db)
        album = _album(db, artist, title="Lossy", tidal_id="2001")
        _track(db, album, title="Lossy Track", path="a/lossy.flac", quality=LOSSY)
        db.commit()

        until = datetime.now(UTC) + timedelta(minutes=10)
        monkeypatch.setattr(
            quality,
            "source_for",
            lambda db_arg, settings_arg: BlockedSource(until),
        )
        job = _job(db, "quality_scan")
        with pytest.raises(ProviderBlocked):
            quality.handle(db, job, settings)


class TestDuplicateScan:
    def _duplicates(
        self,
        db: Session,
        library: Path,
        *,
        mbid: str | None = "mbid-song-1",
        low_extra: dict[str, Any] | None = None,
        high_extra: dict[str, Any] | None = None,
    ) -> tuple[Album, Album, Track, Track]:
        artist = _artist(db)
        single = _album(db, artist, title="Single")
        full = _album(db, artist, title="Album")
        isrc = "USAAA2400001"
        single_file = _write_file(library, "Artist/Single/01 - Song.flac", TINY_FLAC)
        full_file = _write_file(library, "Artist/Album/01 - Song.flac", TINY_FLAC)
        low = _track(
            db,
            single,
            title="Song",
            path=single_file.relative_to(library).as_posix(),
            isrc=isrc,
            mbid=mbid,
            quality=LOSSY,
            extra=low_extra,
        )
        high = _track(
            db,
            full,
            title="Song",
            path=full_file.relative_to(library).as_posix(),
            isrc=isrc,
            mbid=mbid,
            quality=LOSSLESS,
            extra=high_extra,
        )
        db.commit()
        return single, full, low, high

    def test_review_policy_creates_one_item_and_refreshes(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        _single, _full, low, high = self._duplicates(db, library)

        quality.handle(db, _job(db, "duplicate_scan"), settings)
        items = list(db.scalars(select(ReviewItem)).all())
        assert len(items) == 1
        item = items[0]
        item_id = int(item.id)
        assert item.kind == "duplicate"
        assert item.status == "open"
        assert item.candidates == sorted([int(low.id), int(high.id)])
        assert item.recommended_track_id == int(high.id)
        assert item.dedupe_key.startswith("dup:")
        assert str(low.id) in item.dedupe_key
        assert str(high.id) in item.dedupe_key
        assert item.resolved_at is None
        assert (library / "Artist/Single/01 - Song.flac").is_file()
        assert (library / "Artist/Album/01 - Song.flac").is_file()

        low.extra = {
            **low.extra,
            "disc_number": 1,
            "track_number": 1,
            "quality": HI_RES,
        }
        db.commit()

        quality.handle(db, _job(db, "duplicate_scan"), settings)
        items = list(db.scalars(select(ReviewItem)).all())
        assert len(items) == 1
        refreshed = items[0]
        assert int(refreshed.id) == item_id
        assert refreshed.candidates == sorted([int(low.id), int(high.id)])
        assert refreshed.recommended_track_id == int(low.id)

    def test_keep_best_auto_resolves_to_recycle_folder(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        settings_store.update(db, {"library": {"duplicates_policy": "keep_best"}})
        single, full, low, high = self._duplicates(db, library)

        quality.handle(db, _job(db, "duplicate_scan"), settings)

        remaining = list(db.scalars(select(Track)).all())
        assert [int(track.id) for track in remaining] == [int(high.id)]
        assert db.get(Track, int(low.id)) is None
        assert db.get(Album, int(single.id)) is None
        assert db.get(Album, int(full.id)) is not None
        assert not (library / "Artist/Single/01 - Song.flac").exists()
        assert (library / "Artist/Album/01 - Song.flac").is_file()
        recycle_dir = library / ".recycle"
        recycled = [
            entry
            for entry in recycle_dir.iterdir()
            if entry.is_file() and entry.name not in (".lock",) and not entry.name.endswith(".json")
        ]
        assert len(recycled) == 1
        assert recycled[0].read_bytes() == TINY_FLAC

        items = list(db.scalars(select(ReviewItem)).all())
        assert len(items) == 1
        item = items[0]
        assert item.status == "applied"
        assert item.resolved_at is not None
        assert item.recommended_track_id == int(high.id)

    @pytest.mark.parametrize(
        ("new_status", "new_token", "stopped_status"),
        [
            ("running", "stolen-token", "running"),
            ("cancelled", "duplicate_scan-token", "cancelled"),
        ],
    )
    def test_keep_best_revalidates_job_claim_after_locks_before_moving(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
        database_url: str,
        monkeypatch: pytest.MonkeyPatch,
        new_status: str,
        new_token: str,
        stopped_status: str,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        settings_store.update(db, {"library": {"duplicates_policy": "keep_best"}})
        _single, _full, low, high = self._duplicates(db, library)
        low_id = int(low.id)
        high_id = int(high.id)
        job = _job(db, "duplicate_scan")
        job_id = int(job.id)
        original_lock_albums = quality._lock_albums
        lock_calls: list[list[int]] = []

        def lock_then_lose_claim(db_arg: Session, album_ids: list[int]) -> None:
            original_lock_albums(db_arg, album_ids)
            lock_calls.append(sorted(int(album_id) for album_id in album_ids))
            with psycopg.connect(database_url, autocommit=True) as conn:
                conn.execute(
                    "UPDATE jobs SET status = %s, claim_token = %s WHERE id = %s",
                    (new_status, new_token, job_id),
                )

        monkeypatch.setattr(quality, "_lock_albums", lock_then_lose_claim)
        with pytest.raises(JobStopped) as excinfo:
            quality.handle(db, job, settings)
        assert excinfo.value.status == stopped_status
        assert len(lock_calls) == 1
        db.rollback()

        assert db.get(Track, low_id) is not None
        assert db.get(Track, high_id) is not None
        assert (library / "Artist/Single/01 - Song.flac").is_file()
        assert (library / "Artist/Album/01 - Song.flac").is_file()
        assert not (library / ".recycle").exists()
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        assert item.status == "open"
        assert item.proposed == {
            "keep_track_id": high_id,
            "ops": [
                {
                    "track_id": low_id,
                    "op_id": f"duplicate:{int(item.id)}:{low_id}",
                }
            ],
        }

    def test_resolve_duplicate_rejects_non_candidate(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        _single, _full, low, high = self._duplicates(db, library)
        quality.handle(db, _job(db, "duplicate_scan"), settings)
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None

        with pytest.raises(ValueError):
            quality.resolve_duplicate(db, settings, item, 9999)

        db.refresh(item)
        assert item.status == "open"
        assert db.get(Track, int(low.id)) is not None
        assert db.get(Track, int(high.id)) is not None
        assert (library / "Artist/Single/01 - Song.flac").is_file()
        assert (library / "Artist/Album/01 - Song.flac").is_file()

    def test_resolve_duplicate_never_touches_files_outside_library(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        library.mkdir()
        outside = _write_file(tmp_path, "outside.flac", b"outside")
        settings = settings_factory(library_path=str(library))
        artist = _artist(db)
        album_one = _album(db, artist, title="One")
        album_two = _album(db, artist, title="Two")
        first = _track(
            db,
            album_one,
            title="Song",
            path="../outside.flac",
            isrc="USAAA2400001",
            quality=LOSSY,
        )
        second = _track(
            db,
            album_two,
            title="Song",
            path="Artist/Two/01 - Song.flac",
            isrc="USAAA2400001",
            quality=LOSSLESS,
        )
        _write_file(library, "Artist/Two/01 - Song.flac", TINY_FLAC)
        db.commit()

        quality.handle(db, _job(db, "duplicate_scan"), settings)
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        with pytest.raises(ValueError):
            quality.resolve_duplicate(db, settings, item, int(second.id))

        assert outside.read_bytes() == b"outside"
        assert db.get(Track, int(first.id)) is not None
        assert db.get(Track, int(second.id)) is not None
        count = db.scalar(select(func.count(Track.id)))
        assert count == 2

    def test_keep_best_leaves_ambiguous_group_for_review(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        settings_store.update(db, {"library": {"duplicates_policy": "keep_best"}})
        _single, _full, low, high = self._duplicates(db, library, mbid=None)

        quality.handle(db, _job(db, "duplicate_scan"), settings)

        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        assert item.status == "open"
        assert item.candidates == sorted([int(low.id), int(high.id)])
        assert {int(track.id) for track in db.scalars(select(Track)).all()} == {
            int(low.id),
            int(high.id),
        }
        assert (library / "Artist/Single/01 - Song.flac").is_file()
        assert (library / "Artist/Album/01 - Song.flac").is_file()
        assert not (library / ".recycle").exists()

    def test_keep_best_leaves_compilation_group_for_review(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        settings_store.update(db, {"library": {"duplicates_policy": "keep_best"}})
        single, _full, low, high = self._duplicates(db, library)
        single.kind = "compilation"
        db.commit()

        quality.handle(db, _job(db, "duplicate_scan"), settings)

        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        assert item.status == "open"
        assert db.get(Track, int(low.id)) is not None
        assert db.get(Track, int(high.id)) is not None

    def test_resolve_duplicate_requires_readable_keeper(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        _single, _full, low, high = self._duplicates(db, library)
        quality.handle(db, _job(db, "duplicate_scan"), settings)
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        keeper_path = library / "Artist/Album/01 - Song.flac"

        keeper_path.unlink()
        with pytest.raises(quality.KeeperMissing):
            quality.resolve_duplicate(db, settings, item, int(high.id))
        db.rollback()
        assert db.get(Track, int(low.id)) is not None
        assert (library / "Artist/Single/01 - Song.flac").is_file()

        keeper_path.write_bytes(b"not audio")
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        with pytest.raises(quality.KeeperMissing):
            quality.resolve_duplicate(db, settings, item, int(high.id))
        db.rollback()
        assert db.get(Track, int(low.id)) is not None

    def test_resolve_duplicate_rejects_keeper_outside_library(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        library.mkdir()
        outside = _write_file(tmp_path, "outside.flac", TINY_FLAC)
        settings = settings_factory(library_path=str(library))
        artist = _artist(db)
        album_one = _album(db, artist, title="One")
        album_two = _album(db, artist, title="Two")
        keeper = _track(
            db,
            album_one,
            title="Song",
            path="../outside.flac",
            isrc="USAAA2400001",
            mbid="mbid-outside",
            quality=LOSSLESS,
        )
        other = _track(
            db,
            album_two,
            title="Song",
            path="Artist/Two/01 - Song.flac",
            isrc="USAAA2400001",
            mbid="mbid-outside",
            quality=LOSSY,
        )
        _write_file(library, "Artist/Two/01 - Song.flac", TINY_FLAC)
        db.commit()

        quality.handle(db, _job(db, "duplicate_scan"), settings)
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        with pytest.raises(quality.KeeperMissing):
            quality.resolve_duplicate(db, settings, item, int(keeper.id))
        db.rollback()
        assert outside.is_file()
        assert db.get(Track, int(other.id)) is not None

    def test_resolve_duplicate_persists_proposal_and_retries_same_keeper(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        _single, _full, low, high = self._duplicates(db, library)
        quality.handle(db, _job(db, "duplicate_scan"), settings)
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None
        item_id = int(item.id)
        calls: list[str | None] = []
        original_move = quality.recycle.move

        def flaky_move(
            root: Path,
            source: Path,
            *,
            now: datetime | None = None,
            op_id: str | None = None,
        ) -> Path:
            calls.append(op_id)
            if len(calls) == 1:
                raise RuntimeError("crash before move")
            return original_move(root, source, now=now, op_id=op_id)

        monkeypatch.setattr(quality.recycle, "move", flaky_move)
        with pytest.raises(RuntimeError):
            quality.resolve_duplicate(db, settings, item, int(high.id))
        db.rollback()
        stored = db.get(ReviewItem, item_id)
        assert stored is not None
        expected_op_id = f"duplicate:{item_id}:{int(low.id)}"
        assert stored.proposed == {
            "keep_track_id": int(high.id),
            "ops": [{"track_id": int(low.id), "op_id": expected_op_id}],
        }
        assert stored.status == "open"

        with pytest.raises(quality.KeeperChanged):
            quality.resolve_duplicate(db, settings, stored, int(low.id))
        db.rollback()
        stored = db.get(ReviewItem, item_id)
        assert stored is not None
        assert stored.status == "open"

        quality.resolve_duplicate(db, settings, stored, int(high.id))
        assert calls == [expected_op_id, expected_op_id]
        db.refresh(item)
        assert item.status == "applied"
        assert db.get(Track, int(low.id)) is None
        assert db.get(Track, int(high.id)) is not None
        assert (library / "Artist/Album/01 - Song.flac").is_file()

    def test_resolve_duplicate_repoints_listens_and_keeps_alias(
        self,
        db: Session,
        settings_factory: Any,
        tmp_path: Path,
    ) -> None:
        library = tmp_path / "library"
        settings = settings_factory(library_path=str(library))
        _single, _full, low, high = self._duplicates(
            db,
            library,
            low_extra={"plex_rating_key": "rk-old"},
            high_extra={"plex_rating_key": "rk-keep"},
        )
        earlier = Listen(
            user_id=None,
            server_account_id=1,
            listened_at=datetime(2024, 1, 1, tzinfo=UTC),
            source="plex_history",
            client="plex",
            artist_name="Test Artist",
            track_name="Song",
            plex_rating_key="rk-old",
            track_id=int(low.id),
            match_status="matched",
            sources=["plex_history"],
            extra={},
        )
        later = Listen(
            user_id=None,
            server_account_id=1,
            listened_at=datetime(2024, 1, 2, tzinfo=UTC),
            source="plex_history",
            client="plex",
            artist_name="Test Artist",
            track_name="Song",
            plex_rating_key="rk-old",
            track_id=int(low.id),
            match_status="matched",
            sources=["plex_history"],
            extra={},
        )
        db.add_all([earlier, later])
        db.commit()
        quality.handle(db, _job(db, "duplicate_scan"), settings)
        item = db.scalar(select(ReviewItem).where(ReviewItem.kind == "duplicate"))
        assert item is not None

        quality.resolve_duplicate(db, settings, item, int(high.id))

        db.refresh(earlier)
        db.refresh(later)
        assert earlier.track_id == int(high.id)
        assert later.track_id == int(high.id)
        assert earlier.match_status == "matched"
        assert later.match_status == "matched"
        db.refresh(high)
        extra = high.extra if isinstance(high.extra, dict) else {}
        assert extra.get("plex_rating_key") == "rk-keep"
        assert extra.get("plex_rating_key_aliases") == ["rk-old"]
        jobs = list(
            db.scalars(select(Job).where(Job.kind == "listen_match")).all()
        )
        assert len(jobs) == 1
        assert jobs[0].status == "queued"
        assert jobs[0].priority == PRIORITY["backfill"]
        assert jobs[0].payload == {}

        webhook = Listen(
            user_id=None,
            server_account_id=1,
            listened_at=datetime(2024, 1, 3, tzinfo=UTC),
            source="plex_webhook",
            client="plex",
            artist_name="Unknown",
            track_name="Unknown",
            plex_rating_key="rk-old",
            track_id=None,
            match_status="pending",
            sources=["plex_webhook"],
            extra={},
        )
        db.add(webhook)
        db.commit()
        listening.handle(db, _job(db, "listen_match"), settings)
        db.refresh(webhook)
        assert webhook.match_status == "matched"
        assert webhook.track_id == int(high.id)
