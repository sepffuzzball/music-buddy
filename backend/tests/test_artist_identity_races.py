"""Regression tests for stale artist TIDAL identity writers (LIB-09)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session, sessionmaker

from musicbuddy.db.discovery import Recommendation
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.discovery import actions
from musicbuddy.discovery.scoring import artist_key
from musicbuddy.discovery.sources import DiscoveryProviders
from musicbuddy.jobs import library


@pytest.fixture
def factory(database_url: str) -> Iterator[sessionmaker[Session]]:
    engine = create_engine_from_url(database_url)
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


def add_member(db: Session, name: str = "Race Member") -> User:
    user = User(
        name=name,
        role="member",
        theme="system",
        auth_source="bootstrap",
        username=name.lower().replace(" ", "-"),
    )
    db.add(user)
    db.flush()
    return user


def make_rec(name: str, *, tidal_id: str | None = None) -> Recommendation:
    return Recommendation(
        user_id=None,
        artist_key=artist_key(None, tidal_id, name),
        name=name,
        artist_mbid=None,
        tidal_id=tidal_id,
        score=70,
        raw_score=1.0,
    )


def minimal_album_meta(
    *,
    artist: str,
    artist_id: str,
    album_id: str,
    title: str,
) -> dict[str, object]:
    return {
        "artist": artist,
        "artist_id": artist_id,
        "album_id": album_id,
        "title": title,
        "kind": "album",
    }


def test_store_downloaded_album_preserves_manual_tidal_link(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with factory() as setup:
        artist = Artist(name="Race Download Artist", tidal_id=None, extra={})
        setup.add(artist)
        setup.commit()
        artist_id = int(artist.id)

    original_find = library._find_artist

    def find_then_admin_link(db: Session, name: str) -> Artist | None:
        stale = original_find(db, name)
        assert stale is not None
        with factory() as admin:
            row = admin.get(Artist, artist_id)
            assert row is not None
            row.tidal_id = "manual-tidal"
            admin.commit()
        return stale

    monkeypatch.setattr(library, "_find_artist", find_then_admin_link)

    with factory() as worker:
        library._store_downloaded_album(
            worker,
            [],
            minimal_album_meta(
                artist="Race Download Artist",
                artist_id="candidate-tidal",
                album_id="race-album-1",
                title="Race Album",
            ),
            installed_tracks=[],
        )
        worker.commit()

    with factory() as reader:
        stored = reader.get(Artist, artist_id)
        assert stored is not None
        assert stored.tidal_id == "manual-tidal"


def test_store_downloaded_album_fills_unset_tidal_id_without_race(
    factory: sessionmaker[Session],
) -> None:
    with factory() as setup:
        artist = Artist(name="Fill Download Artist", tidal_id=None, extra={})
        setup.add(artist)
        setup.commit()
        artist_id = int(artist.id)

    with factory() as worker:
        library._store_downloaded_album(
            worker,
            [],
            minimal_album_meta(
                artist="Fill Download Artist",
                artist_id="candidate-tidal",
                album_id="fill-album-1",
                title="Fill Album",
            ),
            installed_tracks=[],
        )
        worker.commit()

    with factory() as reader:
        stored = reader.get(Artist, artist_id)
        assert stored is not None
        assert stored.tidal_id == "candidate-tidal"


def test_apply_artist_ids_preserves_manual_tidal_link(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with factory() as setup:
        user = add_member(setup, "Race Discovery Member")
        artist = Artist(
            name="Race Discovery Artist",
            tidal_id=None,
            owner_id=user.id,
            extra={},
        )
        setup.add(artist)
        setup.commit()
        user_id = int(user.id)
        artist_id = int(artist.id)

    original_find = actions._find_artist_by_name

    def find_then_admin_link(db: Session, normalized: str) -> Artist | None:
        stale = original_find(db, normalized)
        assert stale is not None
        with factory() as admin:
            row = admin.get(Artist, artist_id)
            assert row is not None
            row.tidal_id = "manual-tidal"
            admin.commit()
        return stale

    monkeypatch.setattr(actions, "_find_artist_by_name", find_then_admin_link)

    with factory() as worker:
        user = worker.get(User, user_id)
        assert user is not None
        resolved = actions._find_or_create_artist(
            worker,
            user,
            make_rec("Race Discovery Artist", tidal_id="candidate-tidal"),
            DiscoveryProviders(),
        )
        worker.commit()
        assert int(resolved.id) == artist_id

    with factory() as reader:
        stored = reader.get(Artist, artist_id)
        assert stored is not None
        assert stored.tidal_id == "manual-tidal"


def test_apply_artist_ids_fills_unset_tidal_id_without_race(
    factory: sessionmaker[Session],
) -> None:
    with factory() as setup:
        user = add_member(setup, "Fill Discovery Member")
        artist = Artist(
            name="Fill Discovery Artist",
            tidal_id=None,
            owner_id=user.id,
            extra={},
        )
        setup.add(artist)
        setup.commit()
        user_id = int(user.id)
        artist_id = int(artist.id)

    with factory() as worker:
        user = worker.get(User, user_id)
        assert user is not None
        resolved = actions._find_or_create_artist(
            worker,
            user,
            make_rec("Fill Discovery Artist", tidal_id="candidate-tidal"),
            DiscoveryProviders(),
        )
        worker.commit()
        assert int(resolved.id) == artist_id

    with factory() as reader:
        stored = reader.get(Artist, artist_id)
        assert stored is not None
        assert stored.tidal_id == "candidate-tidal"
