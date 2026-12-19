from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.calendar import singles
from musicbuddy.core import recycle, settings_store
from musicbuddy.core.config import Settings
from musicbuddy.db.music import Album, Artist, Release, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def _make_file(library: Path, relative: str, data: bytes = b"audio") -> Path:
    path = library / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _add_album(
    db: Session,
    artist: Artist,
    title: str,
    *,
    kind: str = "album",
    release_date: date | None = None,
    status: str = "owned",
) -> Album:
    album = Album(
        artist_id=artist.id,
        title=title,
        kind=kind,
        status=status,
        release_date=release_date,
        extra={},
    )
    db.add(album)
    db.flush()
    return album


def _add_track(
    db: Session,
    album: Album,
    title: str,
    path: str,
    isrc: str | None,
) -> Track:
    track = Track(
        album_id=album.id,
        title=title,
        path=path,
        isrc=isrc,
        confidence=1.0,
        extra={},
    )
    db.add(track)
    db.flush()
    return track


def _recycled_dirs(library: Path) -> dict[str, Path]:
    recycle_dir = library / ".recycle"
    if not recycle_dir.exists():
        return {}
    return {
        entry.name: entry
        for entry in recycle_dir.iterdir()
        if not entry.name.endswith(".json") and entry.name != recycle.LOCK_NAME
    }


def test_supersede_moves_single_files_to_recycle_and_updates_db(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Single Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()

    single = _add_album(
        db,
        artist,
        "Old Single",
        kind="single",
        release_date=date(2025, 1, 10),
    )
    single_relative = "Single Artist/Old Single (2025)/01 - Song.flac"
    single_file = _make_file(library, single_relative)
    single_cover = _make_file(library, "Single Artist/Old Single (2025)/cover.jpg", b"jpeg")
    _add_track(db, single, "Song", single_relative, "USAAA2500001")
    release = Release(
        artist_id=artist.id,
        title="Old Single",
        kind="single",
        release_date=date(2025, 1, 10),
        source="tidal",
        tidal_id="tidal-single",
        status="downloaded",
        album_id=single.id,
        next_check=datetime(2026, 1, 1, tzinfo=UTC),
        extra={},
    )
    db.add(release)

    album = _add_album(
        db,
        artist,
        "New Album",
        kind="album",
        release_date=date(2025, 6, 1),
    )
    album_relative = "Single Artist/New Album (2025)/01 - Song.flac"
    album_file = _make_file(library, album_relative)
    _add_track(db, album, "Song", album_relative, "usaaa2500001")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert release.status == "superseded"
    assert release.next_check is None
    assert db.scalars(select(Track).where(Track.album_id == single.id)).all() == []
    assert album.status == "owned"
    assert album_file.exists()
    assert not single_file.exists()
    assert not single_cover.exists()
    assert not (library / "Single Artist" / "Old Single (2025)").exists()

    recycled = _recycled_dirs(library)
    assert len(recycled) == 2
    recycled_names = sorted(recycled)
    assert any(name.endswith("-01 - Song.flac") for name in recycled_names)
    assert any(name.endswith("-cover.jpg") for name in recycled_names)
    recorded = single.extra["recycled"]
    assert isinstance(recorded, list)
    assert len(recorded) == 2
    for destination in recorded:
        destination_path = Path(destination)
        manifest = destination_path.parent / (destination_path.name + ".json")
        assert destination_path.exists()
        assert manifest.is_file()
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        assert payload["original_path"].startswith("Single Artist/Old Single (2025)/")
        assert payload["recycled_at"]
    assert singles.single_covered(db, artist.id, ["usaaa2500001"]) is True


def test_ep_is_not_superseded(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="EP Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    ep = _add_album(
        db, artist, "Old EP", kind="ep", release_date=date(2025, 1, 1)
    )
    ep_relative = "EP Artist/Old EP (2025)/01 - Song.flac"
    _make_file(library, ep_relative)
    _add_track(db, ep, "Song", ep_relative, "USAAA2500010")
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "EP Artist/Album (2025)/01 - Song.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "Song", album_relative, "USAAA2500010")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert ep.status == "owned"
    assert (library / ep_relative).exists()
    assert "recycled" not in ep.extra
    assert not (library / ".recycle").exists()


def test_later_dated_single_is_not_superseded(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Date Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    later_single = _add_album(
        db, artist, "Later Single", kind="single", release_date=date(2025, 9, 1)
    )
    relative = "Date Artist/Later Single (2025)/01 - Song.flac"
    _make_file(library, relative)
    _add_track(db, later_single, "Song", relative, "USAAA2500020")
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Date Artist/Album (2025)/01 - Song.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "Song", album_relative, "USAAA2500020")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert later_single.status == "owned"
    assert (library / relative).exists()


def test_partially_covered_single_is_not_superseded(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Partial Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Partial Single", kind="single", release_date=date(2025, 1, 1)
    )
    first = "Partial Artist/Partial Single (2025)/01 - One.flac"
    second = "Partial Artist/Partial Single (2025)/02 - Two.flac"
    _make_file(library, first)
    _make_file(library, second)
    _add_track(db, single, "One", first, "USAAA2500030")
    _add_track(db, single, "Two", second, "USAAA2500031")
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Partial Artist/Album (2025)/01 - One.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "One", album_relative, "USAAA2500030")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "owned"
    assert (library / first).exists()
    assert (library / second).exists()
    assert not (library / ".recycle").exists()


def test_single_without_isrc_is_not_superseded(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="NoISRC Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "No ISRC Single", kind="single", release_date=date(2025, 1, 1)
    )
    relative = "NoISRC Artist/No ISRC Single (2025)/01 - Song.flac"
    _make_file(library, relative)
    _add_track(db, single, "Song", relative, None)
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "NoISRC Artist/Album (2025)/01 - Song.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "Song", album_relative, "USAAA2500040")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "owned"
    assert (library / relative).exists()


def test_incomplete_or_unowned_album_does_not_supersede(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Incomplete Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Single", kind="single", release_date=date(2025, 1, 1)
    )
    relative = "Incomplete Artist/Single (2025)/01 - Song.flac"
    _make_file(library, relative)
    _add_track(db, single, "Song", relative, "USAAA2500050")
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Incomplete Artist/Album (2025)/01 - Song.flac"
    _add_track(db, album, "Song", album_relative, "USAAA2500050")
    db.flush()

    # Track is missing on disk.
    singles.supersede_after_album(db, album, settings)
    db.flush()
    assert single.status == "owned"

    _make_file(library, album_relative)
    album.status = "queued"
    db.flush()
    singles.supersede_after_album(db, album, settings)
    db.flush()
    assert single.status == "owned"


def test_keep_both_policy_is_noop(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    settings_store.update(db, {"singles_policy": "keep_both"})
    artist = Artist(name="Keep Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Kept Single", kind="single", release_date=date(2025, 1, 1)
    )
    relative = "Keep Artist/Kept Single (2025)/01 - Song.flac"
    _make_file(library, relative)
    _add_track(db, single, "Song", relative, "USAAA2500060")
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Keep Artist/Album (2025)/01 - Song.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "Song", album_relative, "USAAA2500060")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "owned"
    assert (library / relative).exists()
    assert len(db.scalars(select(Track).where(Track.album_id == single.id)).all()) == 1
    assert not (library / ".recycle").exists()


def test_shared_parent_dir_leaves_siblings_and_new_album_untouched(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Shared Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Shared Single", kind="single", release_date=date(2025, 1, 1)
    )
    single_relative = "Shared Artist/Shared/01 - Song.flac"
    _make_file(library, single_relative)
    single_cover = _make_file(library, "Shared Artist/Shared/cover.jpg", b"jpeg")
    _add_track(db, single, "Song", single_relative, "USAAA2500070")

    sibling = _add_album(
        db, artist, "Sibling Album", kind="album", release_date=date(2024, 1, 1)
    )
    sibling_relative = "Shared Artist/Shared/Sibling.flac"
    _make_file(library, sibling_relative)
    _add_track(db, sibling, "Sibling", sibling_relative, "USAAA2500099")

    album = _add_album(
        db, artist, "New Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Shared Artist/New Album (2025)/01 - Song.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "Song", album_relative, "USAAA2500070")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert sibling.status == "owned"
    assert album.status == "owned"
    assert not (library / single_relative).exists()
    assert (library / sibling_relative).read_bytes() == b"audio"
    assert (library / album_relative).read_bytes() == b"audio"
    assert single_cover.read_bytes() == b"jpeg"
    assert (library / "Shared Artist" / "Shared").is_dir()
    assert len(_recycled_dirs(library)) == 1


def test_single_directory_that_is_album_ancestor_is_kept(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Ancestor Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Ancestor", kind="single", release_date=date(2025, 1, 1)
    )
    # Single track sits directly in the artist folder, which is an ancestor of
    # the album folder.
    single_relative = "Ancestor Artist/Single.flac"
    _make_file(library, single_relative)
    single_cover = _make_file(library, "Ancestor Artist/cover.jpg", b"jpeg")
    _add_track(db, single, "Song", single_relative, "USAAA2500080")
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Ancestor Artist/Album/01 - Song.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "Song", album_relative, "USAAA2500080")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert (library / "Ancestor Artist").is_dir()
    assert single_cover.read_bytes() == b"jpeg"
    assert (library / album_relative).exists()


def test_single_directory_equal_to_album_directory_keeps_cover(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Same Dir Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Same Dir Single", kind="single", release_date=date(2025, 1, 1)
    )
    single_relative = "Same Dir Artist/Release/01 - Old Single.flac"
    _make_file(library, single_relative)
    single_cover = _make_file(library, "Same Dir Artist/Release/cover.jpg", b"jpeg")
    _add_track(db, single, "Single", single_relative, "USAAA2500081")
    album = _add_album(
        db, artist, "Same Dir Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Same Dir Artist/Release/02 - Album.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "Single", album_relative, "USAAA2500081")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert single_cover.read_bytes() == b"jpeg"
    assert not (library / single_relative).exists()
    assert (library / album_relative).read_bytes() == b"audio"


def test_partial_move_failure_records_moved_files_and_leaves_db_unchanged(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Failure Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Failure Single", kind="single", release_date=date(2025, 1, 1)
    )
    first = "Failure Artist/Failure Single (2025)/01 - One.flac"
    second = "Failure Artist/Failure Single (2025)/02 - Two.flac"
    _make_file(library, first)
    # The second track is missing on disk, so its move fails after the first.
    _add_track(db, single, "One", first, "USAAA2500090")
    _add_track(db, single, "Two", second, "USAAA2500091")
    release = Release(
        artist_id=artist.id,
        title="Failure Single",
        kind="single",
        release_date=date(2025, 1, 1),
        source="tidal",
        status="downloaded",
        album_id=single.id,
        extra={},
    )
    db.add(release)
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Failure Artist/Album (2025)/01 - One.flac"
    album_relative_two = "Failure Artist/Album (2025)/02 - Two.flac"
    _make_file(library, album_relative)
    _make_file(library, album_relative_two)
    _add_track(db, album, "One", album_relative, "USAAA2500090")
    _add_track(db, album, "Two", album_relative_two, "USAAA2500091")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "owned"
    assert release.status == "downloaded"
    rows = db.scalars(select(Track).where(Track.album_id == single.id)).all()
    assert len(rows) == 2
    recorded = single.extra["recycled"]
    assert isinstance(recorded, list)
    assert len(recorded) == 1
    assert Path(recorded[0]).exists()
    assert not (library / first).exists()
    plan = single.extra["supersede"]
    assert isinstance(plan, dict)
    assert len(plan["pending"]) == 2
    assert len(plan["moved"]) == 1
    assert plan["error"]
    assert single.extra["supersede_error"] == plan["error"]


def test_partial_failure_rerun_completes_supersession(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Resume Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Resume Single", kind="single", release_date=date(2025, 1, 1)
    )
    first = "Resume Artist/Resume Single (2025)/01 - One.flac"
    second = "Resume Artist/Resume Single (2025)/02 - Two.flac"
    _make_file(library, first)
    _add_track(db, single, "One", first, "USAAA2500100")
    _add_track(db, single, "Two", second, "USAAA2500101")
    release = Release(
        artist_id=artist.id,
        title="Resume Single",
        kind="single",
        release_date=date(2025, 1, 1),
        source="tidal",
        status="downloaded",
        album_id=single.id,
        extra={},
    )
    db.add(release)
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_one = "Resume Artist/Album (2025)/01 - One.flac"
    album_two = "Resume Artist/Album (2025)/02 - Two.flac"
    _make_file(library, album_one)
    _make_file(library, album_two)
    _add_track(db, album, "One", album_one, "USAAA2500100")
    _add_track(db, album, "Two", album_two, "USAAA2500101")
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()
    assert single.status == "owned"
    assert release.status == "downloaded"
    assert len(db.scalars(select(Track).where(Track.album_id == single.id)).all()) == 2
    assert single.extra["supersede"]["error"]

    _make_file(library, second)
    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert release.status == "superseded"
    assert release.next_check is None
    assert db.scalars(select(Track).where(Track.album_id == single.id)).all() == []
    assert not (library / first).exists()
    assert not (library / second).exists()
    plan = single.extra["supersede"]
    assert isinstance(plan, dict)
    assert len(plan["pending"]) == 2
    assert len(plan["moved"]) == 2
    assert "error" not in plan
    assert "supersede_error" not in single.extra
    recorded = single.extra["recycled"]
    assert isinstance(recorded, list)
    assert len(recorded) == 2
    assert all(Path(destination).exists() for destination in recorded)
    assert not (library / "Resume Artist" / "Resume Single (2025)").exists()


def test_resume_recovers_move_completed_before_db_commit(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Crash Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Crash Single", kind="single", release_date=date(2025, 1, 1)
    )
    relative = "Crash Artist/Crash Single (2025)/01 - One.flac"
    source = _make_file(library, relative)
    _add_track(db, single, "One", relative, "USAAA2500110")
    release = Release(
        artist_id=artist.id,
        title="Crash Single",
        kind="single",
        release_date=date(2025, 1, 1),
        source="tidal",
        status="downloaded",
        album_id=single.id,
        extra={},
    )
    db.add(release)
    album = _add_album(db, artist, "Album", kind="album", release_date=date(2025, 5, 1))
    album_relative = "Crash Artist/Album (2025)/01 - One.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "One", album_relative, "USAAA2500110")
    db.flush()

    op_id = "single-op-crash"
    single.extra = {
        "supersede": {
            "pending": {str(source): op_id},
            "moved": [],
        }
    }
    db.commit()
    destination = recycle.move(library, source, op_id=op_id)
    assert not source.exists()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert release.status == "superseded"
    assert db.scalars(select(Track).where(Track.album_id == single.id)).all() == []
    plan = single.extra["supersede"]
    assert isinstance(plan, dict)
    assert plan["moved"] == [str(destination)]
    assert "error" not in plan
    assert "supersede_error" not in single.extra
    assert str(destination) in single.extra["recycled"]


def test_cover_becoming_shared_before_resume_is_not_moved(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Cover Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Cover Single", kind="single", release_date=date(2025, 1, 1)
    )
    first = "Cover Artist/Cover Single (2025)/01 - One.flac"
    second = "Cover Artist/Cover Single (2025)/02 - Two.flac"
    cover = "Cover Artist/Cover Single (2025)/cover.jpg"
    _make_file(library, first)
    _make_file(library, cover, b"jpeg")
    _add_track(db, single, "One", first, "USAAA2500120")
    _add_track(db, single, "Two", second, "USAAA2500121")
    album = _add_album(db, artist, "Album", kind="album", release_date=date(2025, 5, 1))
    album_one = "Cover Artist/Album (2025)/01 - One.flac"
    album_two = "Cover Artist/Album (2025)/02 - Two.flac"
    _make_file(library, album_one)
    _make_file(library, album_two)
    _add_track(db, album, "One", album_one, "USAAA2500120")
    _add_track(db, album, "Two", album_two, "USAAA2500121")
    db.flush()

    # First pass creates and persists the plan, then fails on the missing second track.
    singles.supersede_after_album(db, album, settings)
    db.flush()
    assert single.status == "owned"
    assert "cover" in single.extra["supersede"]["pending"] or any(
        path.endswith("cover.jpg") for path in single.extra["supersede"]["pending"]
    )

    # Before resume, the folder becomes shared with another audio track from the album.
    shared_track = "Cover Artist/Cover Single (2025)/03 - Shared.flac"
    _make_file(library, shared_track)
    _add_track(db, album, "Shared", shared_track, "USAAA2500199")
    _make_file(library, second)
    db.flush()

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert (library / cover).read_bytes() == b"jpeg"
    assert not (library / first).exists()
    assert not (library / second).exists()
    pending = single.extra["supersede"]["pending"]
    assert isinstance(pending, dict)
    assert not any(path.endswith("cover.jpg") for path in pending)
    assert len(single.extra["recycled"]) == 2


def test_resume_keeps_replacement_when_move_completed_before_db_commit(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Replacement Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Replacement Single", kind="single", release_date=date(2025, 1, 1)
    )
    relative = "Replacement Artist/Replacement Single (2025)/01 - One.flac"
    source = _make_file(library, relative)
    _add_track(db, single, "One", relative, "USAAA2500130")
    release = Release(
        artist_id=artist.id,
        title="Replacement Single",
        kind="single",
        release_date=date(2025, 1, 1),
        source="tidal",
        status="downloaded",
        album_id=single.id,
        extra={},
    )
    db.add(release)
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Replacement Artist/Album (2025)/01 - One.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "One", album_relative, "USAAA2500130")
    db.flush()

    op_id = "single-op-replacement"
    single.extra = {
        "supersede": {
            "pending": {str(source): op_id},
            "moved": [],
        }
    }
    db.commit()
    destination = recycle.move(library, source, op_id=op_id)
    _make_file(library, relative, b"replacement-audio")

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert release.status == "superseded"
    assert db.scalars(select(Track).where(Track.album_id == single.id)).all() == []
    plan = single.extra["supersede"]
    assert isinstance(plan, dict)
    assert plan["moved"] == [str(destination)]
    assert "error" not in plan
    assert "supersede_error" not in single.extra
    assert str(destination) in single.extra["recycled"]
    assert destination.read_bytes() == b"audio"
    assert (library / relative).read_bytes() == b"replacement-audio"


def test_resume_proceeds_when_manifest_is_intent_only(
    db: Session, settings_factory: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    settings: Settings = settings_factory(library_path=str(library))
    artist = Artist(name="Intent Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    single = _add_album(
        db, artist, "Intent Single", kind="single", release_date=date(2025, 1, 1)
    )
    relative = "Intent Artist/Intent Single (2025)/01 - One.flac"
    source = _make_file(library, relative)
    _add_track(db, single, "One", relative, "USAAA2500140")
    release = Release(
        artist_id=artist.id,
        title="Intent Single",
        kind="single",
        release_date=date(2025, 1, 1),
        source="tidal",
        status="downloaded",
        album_id=single.id,
        extra={},
    )
    db.add(release)
    album = _add_album(
        db, artist, "Album", kind="album", release_date=date(2025, 5, 1)
    )
    album_relative = "Intent Artist/Album (2025)/01 - One.flac"
    _make_file(library, album_relative)
    _add_track(db, album, "One", album_relative, "USAAA2500140")
    db.flush()

    op_id = "single-op-intent"
    single.extra = {
        "supersede": {
            "pending": {str(source): op_id},
            "moved": [],
        }
    }
    recycle_dir = library / ".recycle"
    recycle_dir.mkdir(parents=True)
    (recycle_dir / "intent-only.json").write_text(
        json.dumps(
            {
                "state": "moving",
                "recycled_at": datetime(2025, 1, 1, tzinfo=UTC).isoformat(),
                "original_path": relative,
                "op_id": op_id,
            }
        ),
        encoding="utf-8",
    )
    db.commit()
    assert recycle.find(library, op_id) is None

    singles.supersede_after_album(db, album, settings)
    db.flush()

    assert single.status == "superseded"
    assert release.status == "superseded"
    assert db.scalars(select(Track).where(Track.album_id == single.id)).all() == []
    assert not source.exists()
    plan = single.extra["supersede"]
    assert isinstance(plan, dict)
    assert len(plan["moved"]) == 1
    destination = Path(plan["moved"][0])
    assert destination.is_file()
    assert destination.read_bytes() == b"audio"
    assert "error" not in plan
    assert "supersede_error" not in single.extra
    assert str(destination) in single.extra["recycled"]
    assert recycle.find(library, op_id) == destination
