"""Album advisory lock tests."""

from __future__ import annotations

import threading
import time

from musicbuddy.core.album_lock import (
    album_dir_for,
    album_lock,
    album_lock_for,
    normalize_album_dir,
)
from musicbuddy.db.music import Album, Artist, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory


def test_normalize_album_dir() -> None:
    assert normalize_album_dir(" Artist\\Album ") == "Artist/Album"
    assert normalize_album_dir("./Artist/Album/") == "Artist/Album"
    assert normalize_album_dir("/Artist/Album") == "Artist/Album"
    assert normalize_album_dir("Artist/Album/Disc 2") == "Artist/Album"
    assert normalize_album_dir("Artist/Album/disc 2/") == "Artist/Album"
    assert normalize_album_dir("Artist/Album/CD 1") == "Artist/Album"
    assert normalize_album_dir("Artist/Album/disc01") == "Artist/Album"
    assert normalize_album_dir(".") == ""
    assert normalize_album_dir("") == ""


def test_two_sessions_serialize_on_same_album_lock(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        acquired = threading.Event()
        started = threading.Event()
        errors: list[BaseException] = []

        def lock_in_other_session() -> None:
            try:
                started.set()
                with factory() as other:
                    album_lock(other, "Artist/Album")
                    acquired.set()
                    other.commit()
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        with factory() as holder:
            album_lock(holder, "Artist/Album")
            thread = threading.Thread(target=lock_in_other_session)
            thread.start()
            assert started.wait(5)
            time.sleep(0.3)
            assert not acquired.is_set()
            holder.commit()
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert errors == []
            assert acquired.is_set()
    finally:
        engine.dispose()


def test_album_lock_for_derives_shared_directory_from_tracks(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            artist = Artist(name="Artist", extra={})
            db.add(artist)
            db.flush()
            album = Album(
                artist_id=artist.id,
                title="Album",
                kind="album",
                status="owned",
                extra={},
            )
            db.add(album)
            db.flush()
            db.add_all(
                [
                    Track(
                        album_id=album.id,
                        title="One",
                        path="Artist/Album/Disc 1/01.flac",
                        confidence=1.0,
                        extra={},
                    ),
                    Track(
                        album_id=album.id,
                        title="Two",
                        path="Artist/Album/Disc 2/01.flac",
                        confidence=1.0,
                        extra={},
                    ),
                ]
            )
            db.commit()
            assert album_dir_for(db, int(album.id)) == "Artist/Album"
            directory = album_lock_for(db, int(album.id))
            assert directory == "Artist/Album"
            assert album_lock_for(db, 999999) is None
            db.rollback()
    finally:
        engine.dispose()


def test_root_and_disc_subdir_inputs_use_same_lock(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        acquired = threading.Event()
        started = threading.Event()
        errors: list[BaseException] = []

        def lock_disc_subdir() -> None:
            try:
                started.set()
                with factory() as other:
                    album_lock(other, "Artist/Album/Disc 2")
                    acquired.set()
                    other.commit()
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        with factory() as holder:
            album_lock(holder, "Artist/Album")
            thread = threading.Thread(target=lock_disc_subdir)
            thread.start()
            assert started.wait(5)
            time.sleep(0.3)
            assert not acquired.is_set()
            holder.commit()
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert errors == []
            assert acquired.is_set()
    finally:
        engine.dispose()


def test_album_lock_for_disc_only_subdir_resolves_album_root(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            artist = Artist(name="Artist", extra={})
            db.add(artist)
            db.flush()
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
                    title="One",
                    path="Artist/Album/Disc 2/01.flac",
                    confidence=1.0,
                    extra={},
                )
            )
            db.commit()
            assert album_dir_for(db, int(album.id)) == "Artist/Album"
            assert album_lock_for(db, int(album.id)) == "Artist/Album"
    finally:
        engine.dispose()
