from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import (
    bootstrap_login,
    complete_plex_callback,
    mutation_headers,
    start_plex,
)
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from musicbuddy.api import artists as artists_api
from musicbuddy.api.artists import ArtistResyncIn
from musicbuddy.core import recycle
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    Album,
    AppSetting,
    Artist,
    Job,
    Link,
    Release,
    ReviewItem,
    Track,
)
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import dispatch, quality, resync
from musicbuddy.jobs.control import JobStopped
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.plex import PlexAccount
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    FakeSourceProvider,
    TidalProviderError,
)


@pytest.fixture(autouse=True)
def _library_paths(app: Any, tmp_path: Path) -> None:
    app.state.settings.library_path = str(tmp_path / "library")
    app.state.settings.staging_path = str(tmp_path / "staging")


@pytest.fixture
def session_factory(database_url: str) -> Iterator[sessionmaker[Session]]:
    engine = create_engine_from_url(database_url)
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


def _admin_login(client: TestClient) -> tuple[str, int]:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    payload = response.json()
    return str(payload["csrf"]), int(payload["user"]["id"])


def _member_login(app: Any, fake_provider: Any) -> tuple[TestClient, str, int]:
    member_client = TestClient(app)
    _, auth = start_plex(member_client)
    callback = complete_plex_callback(
        member_client,
        fake_provider,
        auth,
        PlexAccount(id=222, username="Member"),
    )
    assert callback.status_code == 302
    session = member_client.get("/api/session").json()
    assert session["user"]["role"] == "member"
    return member_client, str(session["csrf"]), int(session["user"]["id"])


def _link_download(db: Session) -> None:
    db.add(Link(key=DOWNLOAD_LINK_KEY, secret="secret", extra={}))


def _write(root: Path, relative: str, payload: bytes = b"audio") -> Path:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return target


def _track(
    db: Session,
    root: Path,
    album: Album,
    relative: str,
    payload: bytes = b"audio",
    extra: dict[str, Any] | None = None,
    *,
    title: str | None = None,
    mbid: str | None = None,
    isrc: str | None = None,
) -> Track:
    _write(root, relative, payload)
    track = Track(
        album_id=album.id,
        title=title or Path(relative).stem,
        path=Path(relative).as_posix(),
        mbid=mbid,
        isrc=isrc,
        confidence=1.0,
        extra=dict(extra or {}),
    )
    db.add(track)
    db.flush()
    return track


def _fake_album(
    tidal_id: str,
    title: str,
    date_text: str,
    kind: str,
    *,
    artist_id: str = "1001",
    artist: str = "Resync Artist",
    isrc: str = "USAAA2400001",
    tracks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rows = tracks if tracks is not None else [
        {
            "id": f"t-{tidal_id}",
            "title": "Song",
            "artist": artist,
            "artists": [artist],
            "disc": 1,
            "discs": 1,
            "track": 1,
            "isrc": isrc,
        }
    ]
    return {
        "id": tidal_id,
        "title": title,
        "artist": artist,
        "artist_id": artist_id,
        "cover": None,
        "date": date_text,
        "year": int(date_text[:4]),
        "kind": kind,
        "barcode": None,
        "explicit": False,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "tracks": rows,
    }


class _FakeLibrary:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.scans: list[Path] = []
        self.error = error

    def scan_album(self, path: Path) -> None:
        self.scans.append(Path(path))
        if self.error is not None:
            raise self.error


def _preview_app(app: Any, source: FakeSourceProvider) -> None:
    app.state.settings.downloads_enabled = True
    app.state.tidal_source_provider = source


def _manifest_job(
    session_factory: sessionmaker[Session],
    settings: Any,
    artist_id: int,
    discography: list[dict[str, Any]],
    *,
    source: Any = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
    status: str = "running",
    claim_token: str | None = "claim-1",
    attempts: int = 1,
    done_album_ids: list[int] | None = None,
) -> int:
    if source is not None and monkeypatch is not None:
        monkeypatch.setattr(
            resync,
            "source_for",
            lambda db, settings_arg, max_wait=None: source,
        )
    with session_factory() as db:
        artist = db.get(Artist, artist_id)
        assert artist is not None
        preview = resync.build_preview(
            db, artist, settings, discography=discography
        )
        assert preview.blockers == [], preview.blockers
        job = Job(
            kind="artist_resync",
            status=status,
            claim_token=claim_token if status == "running" else None,
            attempts=attempts,
            priority=PRIORITY["manual"],
            payload={"artist_id": artist_id, "version": preview.version},
            extra={
                "stage": "cleanup",
                "done_album_ids": list(done_album_ids or []),
                "manifest": preview.manifest,
                "expected_version": preview.version,
            },
        )
        db.add(job)
        db.commit()
        return int(job.id)


def test_resync_preview_counts_exclusive_manifest_and_tidal_releases(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Preview Artist"}],
        albums=[
            _fake_album(
                "2001",
                "Owned",
                "2020-01-01",
                "album",
                artist="Preview Artist",
            ),
            _fake_album(
                "2004",
                "New EP",
                "2021-06-01",
                "ep",
                artist="Preview Artist",
            ),
            _fake_album(
                "2005",
                "Future",
                "2099-01-01",
                "album",
                artist="Preview Artist",
            ),
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Preview Artist",
            tidal_id="1001",
            monitored=True,
            policy="albums_eps",
            release_types=["single"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        owned = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            release_date=date(2020, 1, 1),
            extra={},
        )
        gone = Album(
            artist_id=artist.id,
            title="Gone",
            status="superseded",
            kind="album",
            release_date=date(2019, 1, 1),
            extra={},
        )
        db.add_all([owned, gone])
        db.flush()
        _track(
            db,
            library_dir,
            owned,
            "Preview Artist/Owned (2020)/01.flac",
            b"one",
            extra={"size": 1000},
        )
        _track(
            db,
            library_dir,
            owned,
            "Preview Artist/Owned (2020)/02.flac",
            b"two",
            extra={"size": 2000},
        )
        _track(
            db,
            library_dir,
            gone,
            "Preview Artist/Gone (2019)/01.flac",
            b"three",
            extra={"size": 500},
        )
        _write(library_dir, "Preview Artist/Owned (2020)/cover.jpg", b"jpg")
        db.commit()
        artist_id = int(artist.id)
        gone_id = int(gone.id)
        first_path = library_dir / "Preview Artist/Owned (2020)/01.flac"

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["albums"] == 2
    assert data["tracks"] == 3
    assert data["bytes"] == 3500
    assert data["paths"] == [
        "Preview Artist/Owned (2020)",
        "Preview Artist/Gone (2019)",
    ]
    assert data["blockers"] == []
    assert data["policy"] == "albums_eps"
    assert data["release_types"] == ["single"]
    assert data["will_download"] == [
        {
            "tidal_id": "2001",
            "title": "Owned",
            "kind": "album",
            "release_date": "2020-01-01",
        },
        {
            "tidal_id": "2004",
            "title": "New EP",
            "kind": "ep",
            "release_date": "2021-06-01",
        },
    ]
    assert data["not_returning"] == [{"id": gone_id, "title": "Gone"}]
    assert len(data["version"]) == 64

    first_path.write_bytes(b"one-changed")
    changed = client.get(f"/api/artists/{artist_id}/resync")
    assert changed.status_code == 200, changed.text
    assert changed.json()["version"] != data["version"]

    with app.state.session_factory() as db:
        # The manifest is only stored on POST, so build it here to verify shape.
        artist = db.get(Artist, artist_id)
        assert artist is not None
        preview = resync.build_preview(
            db, artist, app.state.settings, discography=source.discography("1001")
        )
        assert set(preview.manifest) == {
            "artist_id",
            "tidal_id",
            "policy",
            "release_types",
            "albums",
            "downloads",
        }
        assert preview.manifest["artist_id"] == artist_id
        assert preview.manifest["tidal_id"] == "1001"
        album_entry = next(
            item
            for item in preview.manifest["albums"]
            if item["album_id"] != gone_id
        )
        assert album_entry["dir"] == "Preview Artist/Owned (2020)"
        assert [entry["relpath"] for entry in album_entry["entries"]] == [
            "01.flac",
            "02.flac",
            "cover.jpg",
        ]
        assert all(
            isinstance(entry["fingerprint"], str)
            for entry in album_entry["entries"]
        )
        assert [item["tidal_id"] for item in preview.manifest["downloads"]] == [
            "2001",
            "2004",
        ]
        assert (
            hashlib.sha256(
                json.dumps(
                    preview.manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ).encode("ascii")
            ).hexdigest()
            == preview.version
        )


@pytest.mark.parametrize(
    ("policy", "expected_ids"),
    [
        ("albums", ["201"]),
        ("albums_eps", ["201", "202"]),
    ],
)
def test_will_download_albums_policies_ignore_release_types(
    policy: str,
    expected_ids: list[str],
    client: TestClient,
    app: Any,
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Policy Artist"}],
        albums=[
            _fake_album("201", "An Album", "2020-01-01", "album", artist="Policy Artist"),
            _fake_album("202", "An EP", "2021-01-01", "ep", artist="Policy Artist"),
            _fake_album("203", "A Single", "2019-01-01", "single", artist="Policy Artist"),
            _fake_album("204", "Future Album", "2099-01-01", "album", artist="Policy Artist"),
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Policy Artist",
            tidal_id="1001",
            monitored=True,
            policy=policy,
            release_types=["single"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Not On TIDAL",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Policy Artist/Not On TIDAL/01.flac")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    data = response.json()
    assert [item["tidal_id"] for item in data["will_download"]] == expected_ids
    assert data["not_returning"] == [{"id": album_id, "title": "Not On TIDAL"}]
    assert data["blockers"] == []


def test_resync_preview_foreign_file_and_symlink_blockers(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Files Artist"}],
        albums=[
            _fake_album("2001", "Album", "2020-01-01", "album", artist="Files Artist")
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    outside = Path(app.state.settings.staging_path) / "outside.flac"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(b"outside")
    with app.state.session_factory() as db:
        artist = Artist(
            name="Files Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(
            db,
            library_dir,
            album,
            "Files Artist/Album/01.flac",
            b"track",
        )
        _write(library_dir, "Files Artist/Album/cover.jpg", b"cover")
        _write(library_dir, "Files Artist/Album/extras.pdf", b"pdf")
        os.symlink(outside, library_dir / "Files Artist/Album/linked.flac")
        db.commit()
        artist_id = int(artist.id)

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    blockers = response.json()["blockers"]
    assert len(blockers) == 1
    assert blockers[0].startswith(
        "Files Artist/Album also contains other files (e.g. "
    )
    assert "extras.pdf" in blockers[0]
    assert "linked.flac" in blockers[0]
    assert blockers[0].endswith("move them before re-syncing")


def test_resync_preview_shared_ancestor_folder_and_unsafe_path_blockers(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Shared Artist"}],
        albums=[
            _fake_album("2001", "One", "2020-01-01", "album", artist="Shared Artist"),
            _fake_album("2002", "Two", "2021-01-01", "album", artist="Shared Artist"),
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Shared Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        one = Album(
            artist_id=artist.id,
            title="One",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        two = Album(
            artist_id=artist.id,
            title="Two",
            tidal_id="2002",
            status="owned",
            kind="album",
            extra={},
        )
        root_file = Album(
            artist_id=artist.id,
            title="Root File",
            tidal_id="2003",
            status="owned",
            kind="album",
            extra={},
        )
        db.add_all([one, two, root_file])
        db.flush()
        _track(db, library_dir, one, "Shared Artist/Shared/01.flac", b"one")
        _track(db, library_dir, two, "Shared Artist/Shared/02.flac", b"two")
        _track(db, library_dir, root_file, "root-track.flac", b"root")
        db.commit()
        artist_id = int(artist.id)

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    blockers = response.json()["blockers"]
    assert any(
        item.startswith("Shared Artist/Shared also contains other files")
        for item in blockers
    )
    assert any(
        item.startswith(". also contains other files") for item in blockers
    )

    with app.state.session_factory() as db:
        album = Album(
            artist_id=artist_id,
            title="Unsafe",
            tidal_id="2004",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        db.add(
            Track(
                album_id=album.id,
                title="Escape",
                path="../outside.flac",
                confidence=1.0,
                extra={},
            )
        )
        db.commit()
    unsafe = client.get(f"/api/artists/{artist_id}/resync")
    assert unsafe.status_code == 200, unsafe.text
    assert any("unsafe track path" in item for item in unsafe.json()["blockers"])


def test_resync_preview_blockers_for_settings_link_tidal_and_active_jobs(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Blocked Artist"}],
        albums=[
            _fake_album("2001", "Owned", "2020-01-01", "album", artist="Blocked Artist"),
            _fake_album("7777", "Manifest Only", "2021-01-01", "album", artist="Blocked Artist"),
        ],
    )
    app.state.tidal_source_provider = source
    app.state.settings.downloads_enabled = False
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Blocked Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Blocked Artist/Owned/01.flac")
        db.add_all(
            [
                Job(
                    kind="upgrade",
                    status="queued",
                    priority=PRIORITY["backfill"],
                    payload={"tidal_id": "7777"},
                    extra={},
                ),
                Job(
                    kind="discography_sync",
                    status="running",
                    priority=PRIORITY["backfill"],
                    payload={"artist_id": artist.id},
                    extra={},
                ),
            ]
        )
        db.commit()
        artist_id = int(artist.id)

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    blockers = response.json()["blockers"]
    assert "Downloads are disabled in Settings." in blockers
    assert any("shared TIDAL download account" in item for item in blockers)
    assert any("still in progress" in item for item in blockers)
    assert any("already in progress" in item for item in blockers)

    with app.state.session_factory() as db:
        _link_download(db)
        db.commit()
    app.state.settings.downloads_enabled = True
    source._albums = []  # type: ignore[attr-defined]
    no_releases = client.get(f"/api/artists/{artist_id}/resync")
    assert no_releases.status_code == 200, no_releases.text
    assert any(
        "No TIDAL releases" in item for item in no_releases.json()["blockers"]
    )

    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        row.tidal_id = None
        db.commit()
    no_tidal = client.get(f"/api/artists/{artist_id}/resync")
    assert no_tidal.status_code == 200, no_tidal.text
    assert "Link this artist to TIDAL first" in no_tidal.json()["blockers"]



def test_resync_preview_unlinked_download_account_is_blocker_not_error(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Unlinked Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Unlinked Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    blockers = response.json()["blockers"]
    assert any("shared TIDAL download account" in item for item in blockers)

def test_resync_preview_cross_artist_conflict_blocker(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Conflict Artist"}],
        albums=[
            _fake_album("2001", "Owned", "2020-01-01", "album", artist="Conflict Artist")
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Conflict Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        other = Artist(
            name="Other Artist",
            tidal_id="1002",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add_all([artist, other])
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="1999",
            status="owned",
            kind="album",
            release_date=date(2020, 1, 1),
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Conflict Artist/Owned/01.flac")
        db.add(
            Album(
                artist_id=other.id,
                title="Owned",
                tidal_id="2001",
                status="owned",
                kind="album",
                extra={},
            )
        )
        db.commit()
        artist_id = int(artist.id)

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    blockers = response.json()["blockers"]
    assert any("2001" in item and "already belongs to another artist" in item for item in blockers)
    assert response.json()["not_returning"] == []


def test_post_resync_stores_manifest_and_activates_without_sync_job(
    client: TestClient, app: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Activation Artist"}],
        albums=[
            _fake_album("2001", "Owned", "2020-01-01", "album", artist="Activation Artist")
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Activation Artist",
            tidal_id="1001",
            monitored=False,
            policy="albums_eps",
            release_types=["album", "ep"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Activation Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)

    preview = client.get(f"/api/artists/{artist_id}/resync")
    assert preview.status_code == 200, preview.text
    version = preview.json()["version"]

    response = client.post(
        f"/api/artists/{artist_id}/resync",
        json={"version": version},
        headers=mutation_headers(csrf),
    )
    assert response.status_code == 202, response.text
    job_id = int(response.json()["id"])

    with app.state.session_factory() as db:
        artist = db.get(Artist, artist_id)
        assert artist is not None
        assert artist.monitored is True
        assert artist.extra.get("monitored_at") is not None
        resync_job = db.get(Job, job_id)
        assert resync_job is not None
        assert resync_job.status == "queued"
        assert resync_job.user_id is None
        assert resync_job.payload == {"artist_id": artist_id, "version": version}
        extra = resync_job.extra
        assert extra["stage"] == "cleanup"
        assert extra["done_album_ids"] == []
        manifest = extra["manifest"]
        assert manifest["artist_id"] == artist_id
        assert manifest["tidal_id"] == "1001"
        assert manifest["policy"] == "albums_eps"
        assert manifest["release_types"] == ["album", "ep"]
        assert len(manifest["albums"]) == 1
        assert manifest["albums"][0]["dir"] == "Activation Artist/Owned"
        assert [item["tidal_id"] for item in manifest["downloads"]] == ["2001"]
        assert (
            hashlib.sha256(
                json.dumps(
                    manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ).encode("ascii")
            ).hexdigest()
            == version
        )
        assert extra["expected_version"] == version
        assert db.scalars(select(Job).where(Job.kind == "discography_sync")).all() == []

    again = client.post(
        f"/api/artists/{artist_id}/resync",
        json={"version": version},
        headers=mutation_headers(csrf),
    )
    assert again.status_code == 409
    assert "already in progress" in again.json()["detail"]

    with app.state.session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        row.status = "paused"
        db.commit()
    paused = client.post(
        f"/api/artists/{artist_id}/resync",
        json={"version": version},
        headers=mutation_headers(csrf),
    )
    assert paused.status_code == 409
    assert "already in progress" in paused.json()["detail"]

    with app.state.session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        row.status = "done"
        db.commit()
    rerun = client.post(
        f"/api/artists/{artist_id}/resync",
        json={"version": version},
        headers=mutation_headers(csrf),
    )
    assert rerun.status_code == 202, rerun.text
    second_id = int(rerun.json()["id"])
    assert second_id != job_id
    with app.state.session_factory() as db:
        second = db.get(Job, second_id)
        assert second is not None
        assert second.payload == {"artist_id": artist_id, "version": version}


def test_post_resync_rejects_stale_version_blockers_member_csrf_and_404(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Racy"}],
        albums=[_fake_album("2001", "Owned", "2020-01-01", "album", artist="Racy")],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Racy",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Racy/Owned/01.flac", b"one")
        db.commit()
        artist_id = int(artist.id)
        track = db.scalar(select(Track).where(Track.album_id == album.id))
        assert track is not None
        track_path = library_dir / track.path

    preview = client.get(f"/api/artists/{artist_id}/resync")
    assert preview.status_code == 200, preview.text
    stale_version = preview.json()["version"]

    track_path.write_bytes(b"changed-file")

    stale = client.post(
        f"/api/artists/{artist_id}/resync",
        json={"version": stale_version},
        headers=mutation_headers(csrf),
    )
    assert stale.status_code == 409
    assert "changed since you opened this" in stale.json()["detail"]

    fresh = client.get(f"/api/artists/{artist_id}/resync")
    assert fresh.status_code == 200, fresh.text
    fresh_version = fresh.json()["version"]

    with app.state.session_factory() as db:
        db.add(
            Job(
                kind="download",
                status="queued",
                priority=PRIORITY["backfill"],
                payload={"tidal_id": "2001"},
                extra={},
            )
        )
        db.commit()

    blocked_preview = client.get(f"/api/artists/{artist_id}/resync")
    assert blocked_preview.status_code == 200, blocked_preview.text
    blocker = blocked_preview.json()["blockers"][0]
    blocked = client.post(
        f"/api/artists/{artist_id}/resync",
        json={"version": fresh_version},
        headers=mutation_headers(csrf),
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == blocker

    with app.state.session_factory() as db:
        jobs = db.scalars(select(Job).where(Job.kind == "artist_resync")).all()
        assert jobs == []

    member_client, member_csrf, _member_id = _member_login(app, fake_provider)
    assert member_client.get(f"/api/artists/{artist_id}/resync").status_code == 403
    assert (
        member_client.post(
            f"/api/artists/{artist_id}/resync",
            json={"version": "v1"},
            headers=mutation_headers(member_csrf),
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/artists/{artist_id}/resync",
            json={"version": fresh_version},
        ).status_code
        == 403
    )
    assert client.get("/api/artists/99999/resync").status_code == 404
    assert (
        client.post(
            "/api/artists/99999/resync",
            json={"version": fresh_version},
            headers=mutation_headers(csrf),
        ).status_code
        == 404
    )


def test_resync_cleanup_recycles_folders_and_syncs_exact_manifest_downloads(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        plex_library_path="/plex/music",
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Resync Artist"}],
        albums=[
            _fake_album("2001", "Keep", "2020-01-01", "album", artist="Resync Artist"),
            _fake_album("2004", "New EP", "2021-06-01", "ep", artist="Resync Artist"),
        ],
    )
    plex = _FakeLibrary()
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: plex)
    with session_factory() as db:
        owner = User(name="Owner", role="member", auth_source="bootstrap")
        db.add(owner)
        db.flush()
        artist = Artist(
            name="Resync Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album", "ep"],
            owner_id=owner.id,
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        keep = Album(
            artist_id=artist.id,
            title="Keep",
            tidal_id="2001",
            kind="album",
            status="owned",
            release_date=date(2020, 1, 1),
            extra={},
        )
        exact = Album(
            artist_id=artist.id,
            title="Different Title",
            tidal_id="2004",
            kind="ep",
            status="wanted",
            extra={},
        )
        db.add_all([keep, exact])
        db.flush()
        keep_track = _track(
            db, library_dir, keep, "Resync Artist/Keep (2020)/01.flac", b"one"
        )
        _write(library_dir, "Resync Artist/Keep (2020)/cover.jpg", b"jpg")
        _write(library_dir, "Resync Artist/Keep (2020)/disc.log", b"log")
        release = Release(
            artist_id=artist.id,
            title="Keep",
            kind="album",
            release_date=date(2020, 1, 1),
            source="tidal",
            tidal_id="2001",
            status="downloaded",
            album_id=keep.id,
            extra={},
        )
        db.add(release)
        db.flush()
        db.add_all(
            [
                ReviewItem(
                    kind="duplicate",
                    status="open",
                    album_id=keep.id,
                    track_id=keep_track.id,
                    dedupe_key="resync-review-1",
                    candidates=[],
                ),
                ReviewItem(
                    kind="duplicate",
                    status="open",
                    album_id=keep.id,
                    dedupe_key="resync-review-2",
                    candidates=[],
                ),
            ]
        )
        listen = Listen(
            user_id=None,
            listened_at=utcnow(),
            source="plex_webhook",
            client="plex",
            artist_name="Resync Artist",
            track_name="one",
            plex_rating_key="rk-1",
            track_id=keep_track.id,
            artist_id=artist.id,
            match_status="matched",
            sources=[],
            extra={
                "match_attempts": 2,
                "last_match_at": "2020-01-01T00:00:00+00:00",
                "match_catalog_rev": "old",
                "kept": True,
            },
        )
        db.add(listen)
        db.add(AppSetting(key="auto_download", value=False))
        db.commit()
        artist_id = int(artist.id)
        keep_id = int(keep.id)
        exact_id = int(exact.id)
        release_id = int(release.id)
        listen_id = int(listen.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    assert dispatch.run_next(settings) is True

    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None and job.status == "done", (job.error, job.extra)
        assert job.progress == 100
        extra = job.extra
        assert extra["stage"] == "done"
        assert extra["done_album_ids"] == [keep_id]
        assert extra["removed_album_dirs"] == ["Resync Artist/Keep (2020)"]
        assert extra["sync_counts"] == {
            "albums": 2,
            "queued": 2,
            "skipped": 0,
            "available": 0,
            "downloaded": 0,
            "superseded": 0,
            "announced": 0,
        }
        assert db.get(Album, keep_id) is None
        assert db.scalars(select(ReviewItem)).all() == []
        assert db.scalars(select(Track)).all() == []
        recreated = db.scalar(select(Album).where(Album.tidal_id == "2001"))
        assert recreated is not None
        assert recreated.artist_id == artist_id
        assert recreated.status == "wanted"
        assert recreated.kind == "album"
        exact_row = db.get(Album, exact_id)
        assert exact_row is not None
        assert exact_row.tidal_id == "2004"
        assert db.scalars(select(Album).where(Album.tidal_id == "2004")).all() == [
            exact_row
        ]
        assert db.scalars(select(Album).where(Album.title == "New EP")).all() == []
        kept_release = db.get(Release, release_id)
        assert kept_release is not None
        assert kept_release.album_id == recreated.id
        assert kept_release.status == "queued"
        listen = db.get(Listen, listen_id)
        assert listen is not None
        assert listen.track_id is None
        assert listen.match_status == "pending"
        assert listen.artist_id == artist_id
        assert listen.plex_rating_key == "rk-1"
        assert listen.extra["match_attempts"] == 0
        assert "match_catalog_rev" not in listen.extra
        assert listen.extra["kept"] is True
        downloads = db.scalars(select(Job).where(Job.kind == "download")).all()
        assert {job.payload["tidal_id"] for job in downloads} == {"2001", "2004"}
        assert all(job.user_id is None for job in downloads)
        assert all(job.status == "queued" for job in downloads)
        assert all(job.priority == PRIORITY["backfill"] for job in downloads)
        assert len(
            db.scalars(select(Job).where(Job.kind == "listen_match")).all()
        ) == 1

    assert not (library_dir / "Resync Artist/Keep (2020)").exists()
    recycled = recycle.find(library_dir, f"resync:{job_id}:{keep_id}")
    assert recycled is not None
    assert sorted(path.name for path in recycled.iterdir()) == [
        "01.flac",
        "cover.jpg",
        "disc.log",
    ]
    assert plex.scans == [Path("/plex/music/Resync Artist/Keep (2020)")]


@pytest.mark.parametrize("change", ["added", "modified"])
def test_resync_manifest_mismatch_fails_before_move(
    change: str,
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Mismatch Artist"}],
        albums=[
            _fake_album("2001", "Album", "2020-01-01", "album", artist="Mismatch Artist")
        ],
    )
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: _FakeLibrary())
    with session_factory() as db:
        artist = Artist(
            name="Mismatch Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Mismatch Artist/Album/01.flac", b"one")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="running",
        claim_token="claim-mismatch",
    )
    folder = library_dir / "Mismatch Artist/Album"
    if change == "added":
        (folder / "01.flac").write_bytes(b"one")
        _write(library_dir, "Mismatch Artist/Album/added.txt", b"new")
    else:
        (folder / "01.flac").write_bytes(b"changed-content")

    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        with pytest.raises(resync.ResyncJobError, match="changed since preview"):
            resync.handle(db, job, settings)
        db.expire_all()
        failed = db.get(Job, job_id)
        assert failed is not None
        assert failed.status == "failed"
        assert "changed since preview" in (failed.error or "")

    assert folder.is_dir()
    assert recycle.find(library_dir, f"resync:{job_id}:{album_id}") is None
    with session_factory() as db:
        assert db.get(Album, album_id) is not None


def test_resync_validation_failure_moves_nothing(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    base_settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Validate Artist"}],
        albums=[
            _fake_album("2001", "Album", "2020-01-01", "album", artist="Validate Artist")
        ],
    )
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: _FakeLibrary())
    with session_factory() as db:
        artist = Artist(
            name="Validate Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Validate Artist/Album/01.flac", b"one")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    for change in ("disabled", "policy"):
        with session_factory() as db:
            job = db.get(
                Job,
                _manifest_job(
                    session_factory,
                    base_settings,
                    artist_id,
                    source.discography("1001"),
                    source=source,
                    monkeypatch=monkeypatch,
                    status="running",
                    claim_token=f"claim-{change}",
                ),
            )
            assert job is not None
            if change == "disabled":
                settings = settings_factory(
                    library_path=str(library_dir),
                    staging_path=str(tmp_path / "staging"),
                    downloads_enabled=False,
                )
                expected = "Downloads are disabled"
            else:
                row = db.get(Artist, artist_id)
                assert row is not None
                row.policy = "albums"
                db.commit()
                settings = base_settings
                expected = "policy changed"
            with pytest.raises(resync.ResyncJobError, match=expected):
                resync.handle(db, job, settings)
            db.rollback()
            row_job = db.get(Job, job.id)
            assert row_job is not None
            row_job.status = "failed"
            db.commit()
        assert (library_dir / "Validate Artist/Album/01.flac").is_file()
        assert recycle.find(library_dir, f"resync:{job.id}:{album_id}") is None
        with session_factory() as db:
            assert db.get(Album, album_id) is not None
        if change == "policy":
            with session_factory() as db:
                row = db.get(Artist, artist_id)
                assert row is not None
                row.policy = "all"
                db.commit()


def test_resync_claim_check_before_move(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Claim Artist"}],
        albums=[
            _fake_album("2001", "Album", "2020-01-01", "album", artist="Claim Artist")
        ],
    )
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: _FakeLibrary())
    with session_factory() as db:
        artist = Artist(
            name="Claim Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Claim Artist/Album/01.flac", b"one")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="running",
        claim_token="old-claim",
    )
    with session_factory() as reader:
        job = reader.get(Job, job_id)
        assert job is not None
        with session_factory() as writer:
            row = writer.get(Job, job_id)
            assert row is not None
            row.claim_token = "new-claim"
            writer.commit()
        with pytest.raises(JobStopped):
            resync.handle(reader, job, settings)

    assert (library_dir / "Claim Artist/Album/01.flac").is_file()
    assert recycle.find(library_dir, f"resync:{job_id}:{album_id}") is None


def test_resync_resume_after_recycle_before_db_delete(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Crash Artist"}],
        albums=[
            _fake_album("2001", "Album", "2020-01-01", "album", artist="Crash Artist")
        ],
    )
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: _FakeLibrary())
    with session_factory() as db:
        artist = Artist(
            name="Crash Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Crash Artist/Album/01.flac", b"one")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    original_delete = resync._delete_album_rows
    calls = {"count": 0}

    def flaky_delete(db: Session, tracks: list[Track], album: Album) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("crash after recycle")
        original_delete(db, tracks, album)

    monkeypatch.setattr(resync, "_delete_album_rows", flaky_delete)
    assert dispatch.run_next(settings) is True
    assert not (library_dir / "Crash Artist/Album").exists()
    assert recycle.find(library_dir, f"resync:{job_id}:{album_id}") is not None
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "queued"
        assert db.get(Album, album_id) is not None
        job.next_run = utcnow()
        db.commit()

    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None and job.status == "done", (job.error, job.extra)
        assert db.get(Album, album_id) is None


def test_resync_resume_processes_only_unfinished_manifest_albums(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Split Artist"}],
        albums=[
            _fake_album("2001", "One", "2020-01-01", "album", artist="Split Artist"),
            _fake_album("2002", "Two", "2021-01-01", "album", artist="Split Artist"),
        ],
    )
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: _FakeLibrary())
    with session_factory() as db:
        artist = Artist(
            name="Split Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        one = Album(
            artist_id=artist.id,
            title="One",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        two = Album(
            artist_id=artist.id,
            title="Two",
            tidal_id="2002",
            status="owned",
            kind="album",
            extra={},
        )
        db.add_all([one, two])
        db.flush()
        _track(db, library_dir, one, "Split Artist/One/01.flac", b"one")
        _track(db, library_dir, two, "Split Artist/Two/01.flac", b"two")
        db.commit()
        artist_id = int(artist.id)
        one_id = int(one.id)
        two_id = int(two.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    moved: list[str] = []
    original_move = recycle.move

    def fail_second(root: Path, source_path: Path, **kwargs: Any) -> Path:
        moved.append(Path(source_path).name)
        if Path(source_path).name == "Two":
            raise RuntimeError("move failed")
        return original_move(root, source_path, **kwargs)

    monkeypatch.setattr(recycle, "move", fail_second)
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "queued"
        assert job.extra["done_album_ids"] == [one_id]
        assert db.get(Album, one_id) is None
        assert db.get(Album, two_id) is not None
        job.next_run = utcnow()
        db.commit()

    moved.clear()
    monkeypatch.setattr(recycle, "move", original_move)
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None and job.status == "done", (job.error, job.extra)
        assert job.extra["done_album_ids"] == [one_id, two_id]
        assert db.get(Album, one_id) is None
        assert db.get(Album, two_id) is None
    assert moved == []


def test_resync_plex_scan_error_becomes_warning(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Plex Error"}],
        albums=[
            _fake_album("2001", "Album", "2020-01-01", "album", artist="Plex Error")
        ],
    )
    plex = _FakeLibrary(error=RuntimeError("plex down"))
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: plex)
    with session_factory() as db:
        artist = Artist(
            name="Plex Error",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Plex Error/Album/01.flac")
        db.commit()
        artist_id = int(artist.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None and job.status == "done", (job.error, job.extra)
        warnings = job.extra.get("warnings") or []
        assert any("Plex scan failed for Plex Error/Album" in item for item in warnings)
        assert any("plex down" in item for item in warnings)


def test_resync_cleanup_defers_on_active_album_or_manifest_download(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Busy Artist"}],
        albums=[
            _fake_album("2001", "Owned", "2020-01-01", "album", artist="Busy Artist"),
            _fake_album("7777", "Manifest Only", "2021-01-01", "album", artist="Busy Artist"),
        ],
    )
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: _FakeLibrary())
    with session_factory() as db:
        artist = Artist(
            name="Busy Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Busy Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    with session_factory() as db:
        db.add(
            Job(
                kind="upgrade",
                status="running",
                priority=50,
                payload={"tidal_id": "7777"},
                heartbeat_at=utcnow(),
                started_at=utcnow(),
                extra={},
            )
        )
        db.commit()

    before = utcnow()
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "queued"
        assert job.attempts == 0
        assert job.extra["stage"] == "cleanup"
        assert job.next_run > before
        assert db.get(Album, album_id) is not None
    assert (library_dir / "Busy Artist/Owned/01.flac").is_file()


def test_quality_duplicate_resolution_and_resync_cleanup_do_not_deadlock(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Lock Artist"}],
        albums=[
            _fake_album("2001", "Album", "2020-01-01", "album", artist="Lock Artist")
        ],
    )
    monkeypatch.setattr(resync, "library_provider_for", lambda settings_arg: _FakeLibrary())
    with session_factory() as db:
        artist = Artist(
            name="Lock Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        keeper = _track(
            db,
            library_dir,
            album,
            "Lock Artist/Album/01.flac",
            b"keeper",
            title="Song",
            isrc="USAAA2400001",
            extra={"quality": {"codec": "flac", "bit_depth": 24, "sample_rate": 96000}},
        )
        lower = _track(
            db,
            library_dir,
            album,
            "Lock Artist/Album/02.flac",
            b"lower",
            title="Song",
            isrc="USAAA2400001",
            extra={"quality": {"codec": "flac", "bit_depth": 16, "sample_rate": 44100}},
        )
        review = ReviewItem(
            kind="duplicate",
            status="open",
            album_id=album.id,
            track_id=lower.id,
            dedupe_key="deadlock-review",
            candidates=[keeper.id, lower.id],
            proposed=None,
        )
        db.add(review)
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)
        keeper_id = int(keeper.id)
        lower_id = int(lower.id)
        review_id = int(review.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="running",
        claim_token="deadlock-resync",
    )
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def run_resync() -> None:
        try:
            with session_factory() as db:
                db.execute(text("SET LOCAL lock_timeout = '2s'"))
                job = db.get(Job, job_id)
                assert job is not None
                barrier.wait(timeout=5)
                resync.handle(db, job, settings)
        except Exception as exc:  # pragma: no cover - assertion below reports
            errors.append(exc)

    def run_quality() -> None:
        try:
            with session_factory() as db:
                db.execute(text("SET LOCAL lock_timeout = '2s'"))
                item = db.get(ReviewItem, review_id)
                assert item is not None
                barrier.wait(timeout=5)
                quality.resolve_duplicate(db, settings, item, keeper_id)
        except Exception as exc:  # pragma: no cover - assertion below reports
            errors.append(exc)

    threads = [
        threading.Thread(target=run_resync),
        threading.Thread(target=run_quality),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)
    assert not any("lock timeout" in str(exc).lower() for exc in errors)
    assert not any("deadlock" in str(exc).lower() for exc in errors)
    assert not any("canceling statement" in str(exc).lower() for exc in errors)
    with session_factory() as db:
        assert db.get(Album, album_id) is None
        assert db.get(Track, keeper_id) is None
        assert db.get(Track, lower_id) is None
        assert db.get(Artist, artist_id) is not None


def test_resync_preview_sidecar_allowlist_blocks_other_files(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Sidecar Artist"}],
        albums=[
            _fake_album(
                "2001", "Owned", "2020-01-01", "album", artist="Sidecar Artist"
            )
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Sidecar Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Sidecar Artist/Owned/01.flac")
        for name in (
            "cover.jpg",
            "folder.png",
            "front.webp",
            "album.jpeg",
            "disc.cue",
            "disc.log",
            "list.m3u",
            "list.m3u8",
        ):
            _write(library_dir, f"Sidecar Artist/Owned/{name}", b"sidecar")
        db.commit()
        artist_id = int(artist.id)

    allowed = client.get(f"/api/artists/{artist_id}/resync")
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["blockers"] == []

    for name in ("back.jpg", "notes.txt", "info.nfo"):
        _write(library_dir, f"Sidecar Artist/Owned/{name}", b"other")
    blocked = client.get(f"/api/artists/{artist_id}/resync")
    assert blocked.status_code == 200, blocked.text
    blockers = blocked.json()["blockers"]
    assert len(blockers) == 1
    blocker = blockers[0]
    assert "Sidecar Artist/Owned also contains other files" in blocker
    for name in ("back.jpg", "notes.txt", "info.nfo"):
        assert name in blocker


def test_resync_preview_not_returning_matches_release_year(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Year Artist"}],
        albums=[
            _fake_album(
                "2001", "Shared", "2021-01-01", "album", artist="Year Artist"
            )
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Year Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        owned = Album(
            artist_id=artist.id,
            title="Shared",
            tidal_id="1999",
            status="owned",
            kind="album",
            release_date=date(2020, 1, 1),
            extra={},
        )
        db.add(owned)
        db.flush()
        _track(db, library_dir, owned, "Year Artist/Shared/01.flac")
        db.commit()
        artist_id = int(artist.id)
        owned_id = int(owned.id)

    mismatch = client.get(f"/api/artists/{artist_id}/resync")
    assert mismatch.status_code == 200, mismatch.text
    assert mismatch.json()["not_returning"] == [
        {"id": owned_id, "title": "Shared"}
    ]

    with app.state.session_factory() as db:
        row = db.get(Album, owned_id)
        assert row is not None
        row.release_date = date(2021, 1, 1)
        db.commit()
    matched = client.get(f"/api/artists/{artist_id}/resync")
    assert matched.status_code == 200, matched.text
    assert matched.json()["not_returning"] == []


def test_resync_preview_unmonitored_future_uses_now_as_monitoring_start(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    today = utcnow().date()
    yesterday = today - timedelta(days=1)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Future Artist"}],
        albums=[
            _fake_album(
                "2001", "Today", today.isoformat(), "album", artist="Future Artist"
            ),
            _fake_album(
                "2002",
                "Yesterday",
                yesterday.isoformat(),
                "album",
                artist="Future Artist",
            ),
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Future Artist",
            tidal_id="1001",
            monitored=False,
            policy="future",
            release_types=["album"],
            extra={"monitored_at": "2000-01-01T00:00:00+00:00"},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        owned = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="1999",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(owned)
        db.flush()
        _track(db, library_dir, owned, "Future Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)

    response = client.get(f"/api/artists/{artist_id}/resync")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert [item["tidal_id"] for item in preview["will_download"]] == ["2001"]


def test_resync_preflight_defers_on_tidal_error_and_fails_when_download_missing(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Preflight Artist"}],
        albums=[
            _fake_album(
                "2001", "Album", "2020-01-01", "album", artist="Preflight Artist"
            )
        ],
    )
    monkeypatch.setattr(
        resync, "library_provider_for", lambda settings_arg: _FakeLibrary()
    )
    with session_factory() as db:
        artist = Artist(
            name="Preflight Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Preflight Artist/Album/01.flac")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )

    def failing_discography(*args: Any, **kwargs: Any) -> Any:
        raise TidalProviderError("tidal down")

    monkeypatch.setattr(source, "discography", failing_discography)
    before = utcnow()
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "queued"
        assert job.attempts == 0
        assert job.error is None
        assert job.extra["stage"] == "cleanup"
        assert job.next_run is not None and job.next_run > before + timedelta(minutes=4)
        assert db.get(Album, album_id) is not None
    assert (library_dir / "Preflight Artist/Album/01.flac").is_file()

    monkeypatch.setattr(
        source, "discography", lambda artist_tidal_id, on_page=None: []
    )
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        job.next_run = utcnow()
        db.commit()
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "failed"
        assert "no longer has release(s) 2001" in (job.error or "")
        assert db.get(Album, album_id) is not None
    assert (library_dir / "Preflight Artist/Album/01.flac").is_file()
    assert recycle.find(library_dir, f"resync:{job_id}:{album_id}") is None


def test_resync_preflight_checks_version_and_reservation_conflict_before_move(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Reserve Artist"}],
        albums=[
            _fake_album(
                "2001", "Reissue", "2021-01-01", "album", artist="Reserve Artist"
            )
        ],
    )
    monkeypatch.setattr(
        resync, "library_provider_for", lambda settings_arg: _FakeLibrary()
    )
    with session_factory() as db:
        artist = Artist(
            name="Reserve Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        other = Artist(
            name="Other Reserve Artist",
            tidal_id="1002",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add_all([artist, other])
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="1999",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Reserve Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)
        other_id = int(other.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        version = str(job.payload["version"])
        extra = dict(job.extra)
        extra["expected_version"] = "stale-version"
        job.extra = extra
        db.commit()

    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "failed"
        assert "version does not match" in (job.error or "")
        assert db.get(Album, album_id) is not None
    assert (library_dir / "Reserve Artist/Owned/01.flac").is_file()
    assert recycle.find(library_dir, f"resync:{job_id}:{album_id}") is None

    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        job.status = "queued"
        job.claim_token = None
        job.attempts = 0
        job.started_at = None
        job.finished_at = None
        job.error = None
        job.next_run = utcnow()
        extra = dict(job.extra)
        extra["expected_version"] = version
        job.extra = extra
        db.add(
            Album(
                artist_id=other_id,
                title="Reissue",
                tidal_id="2001",
                status="owned",
                kind="album",
                extra={},
            )
        )
        db.commit()

    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "failed"
        assert "already belongs to another artist" in (job.error or "")
        assert db.get(Album, album_id) is not None
    assert (library_dir / "Reserve Artist/Owned/01.flac").is_file()
    assert recycle.find(library_dir, f"resync:{job_id}:{album_id}") is None


def test_resync_preflight_attaches_unlinked_wanted_row_and_sync_queues_reserved(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Attach Artist"}],
        albums=[
            _fake_album(
                "2001", "Album", "2020-01-01", "album", artist="Attach Artist"
            )
        ],
    )
    monkeypatch.setattr(
        resync, "library_provider_for", lambda settings_arg: _FakeLibrary()
    )
    with session_factory() as db:
        artist = Artist(
            name="Attach Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        wanted = Album(
            artist_id=artist.id,
            title="  album ",
            tidal_id=None,
            status="wanted",
            kind="album",
            extra={},
        )
        owned = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="1999",
            status="owned",
            kind="album",
            extra={},
        )
        db.add_all([wanted, owned])
        db.flush()
        _track(db, library_dir, owned, "Attach Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)
        wanted_id = int(wanted.id)
        owned_id = int(owned.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None and job.status == "done", (job.error, job.extra)
        assert db.get(Album, owned_id) is None
        wanted_row = db.get(Album, wanted_id)
        assert wanted_row is not None
        assert wanted_row.tidal_id == "2001"
        assert wanted_row.status == "wanted"
        assert db.scalars(select(Album).where(Album.tidal_id == "2001")).all() == [
            wanted_row
        ]
        downloads = db.scalars(select(Job).where(Job.kind == "download")).all()
        assert [download.payload["tidal_id"] for download in downloads] == ["2001"]
        assert downloads[0].user_id is None
        assert downloads[0].extra.get("resync_job_id") == job_id


def test_resync_resume_fails_when_recycled_source_folder_recreated(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Receipt Artist"}],
        albums=[
            _fake_album(
                "2001", "Album", "2020-01-01", "album", artist="Receipt Artist"
            )
        ],
    )
    monkeypatch.setattr(
        resync, "library_provider_for", lambda settings_arg: _FakeLibrary()
    )
    with session_factory() as db:
        artist = Artist(
            name="Receipt Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Album",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Receipt Artist/Album/01.flac", b"one")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    original_delete = resync._delete_album_rows

    def crash_delete(db: Session, tracks: list[Track], album: Album) -> None:
        del db, tracks, album
        raise RuntimeError("crash after recycle")

    monkeypatch.setattr(resync, "_delete_album_rows", crash_delete)
    assert dispatch.run_next(settings) is True
    assert recycle.find(library_dir, f"resync:{job_id}:{album_id}") is not None
    _write(library_dir, "Receipt Artist/Album/01.flac", b"back")
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "queued"
        job.next_run = utcnow()
        db.commit()

    monkeypatch.setattr(resync, "_delete_album_rows", original_delete)
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "failed"
        assert "changed since preview" in (job.error or "")
        assert db.get(Album, album_id) is not None
    assert (library_dir / "Receipt Artist/Album/01.flac").read_bytes() == b"back"


def test_resync_cleanup_defers_for_published_phase_queued_download(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Published Artist"}],
        albums=[
            _fake_album(
                "2001", "Owned", "2020-01-01", "album", artist="Published Artist"
            )
        ],
    )
    monkeypatch.setattr(
        resync, "library_provider_for", lambda settings_arg: _FakeLibrary()
    )
    with session_factory() as db:
        artist = Artist(
            name="Published Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Published Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)
        album_id = int(album.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    with session_factory() as db:
        db.add(
            Job(
                kind="download",
                status="queued",
                priority=50,
                payload={"tidal_id": "2001"},
                extra={"phase": "published"},
                attempts=0,
                progress=100,
                next_run=utcnow(),
            )
        )
        db.commit()

    before = utcnow()
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "queued"
        assert job.extra["stage"] == "cleanup"
        assert job.next_run is not None and job.next_run > before + timedelta(minutes=4)
        assert db.get(Album, album_id) is not None
    assert (library_dir / "Published Artist/Owned/01.flac").is_file()

def test_post_resync_concurrent_confirms_serialize_by_artist(
    client: TestClient,
    app: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    csrf, admin_id = _admin_login(client)
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Race Artist"}],
        albums=[
            _fake_album("2001", "Owned", "2020-01-01", "album", artist="Race Artist")
        ],
    )
    _preview_app(app, source)
    library_dir = Path(app.state.settings.library_path)
    with app.state.session_factory() as db:
        artist = Artist(
            name="Race Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album = Album(
            artist_id=artist.id,
            title="Owned",
            tidal_id="2001",
            status="owned",
            kind="album",
            extra={},
        )
        db.add(album)
        db.flush()
        _track(db, library_dir, album, "Race Artist/Owned/01.flac")
        db.commit()
        artist_id = int(artist.id)
    with session_factory() as db:
        artist_row = db.get(Artist, artist_id)
        assert artist_row is not None
        preview = resync.build_preview(
            db,
            artist_row,
            app.state.settings,
            discography=source.discography("1001"),
        )
        assert preview.blockers == [], preview.blockers
        version = preview.version

    barrier = threading.Barrier(2)

    def slow_preview(
        request: Any, db: Session, artist: Artist, settings: Any
    ) -> Any:
        del request, artist, settings
        db.commit()
        barrier.wait(timeout=10)
        return preview

    monkeypatch.setattr(artists_api, "_resync_preview", slow_preview)
    request = SimpleNamespace(app=SimpleNamespace(state=app.state))
    results: list[int] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def confirm() -> None:
        code = 0
        try:
            with session_factory() as db:
                user = db.get(User, admin_id)
                assert user is not None
                try:
                    artists_api.post_artist_resync(
                        artist_id,
                        ArtistResyncIn(version=version),
                        request,  # type: ignore[arg-type]
                        db,
                        user,
                    )
                    db.commit()
                    code = 202
                except HTTPException as exc:
                    db.rollback()
                    code = exc.status_code
            with results_lock:
                results.append(code)
        except BaseException as exc:  # pragma: no cover - assertion below reports
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=confirm) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(results) == [202, 409]
    with app.state.session_factory() as db:
        jobs = db.scalars(select(Job).where(Job.kind == "artist_resync")).all()
        assert len(jobs) == 1
        assert jobs[0].payload == {"artist_id": artist_id, "version": version}
    assert csrf


def test_resync_skips_album_that_changes_after_first_move_and_still_syncs(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(tmp_path / "staging"),
        downloads_enabled=True,
    )
    source = FakeSourceProvider(
        artists=[{"id": "1001", "name": "Skip Artist"}],
        albums=[
            _fake_album("2001", "Album A", "2020-01-01", "album", artist="Skip Artist"),
            _fake_album("2002", "Album B", "2021-01-01", "album", artist="Skip Artist"),
        ],
    )
    monkeypatch.setattr(
        resync, "library_provider_for", lambda settings_arg: _FakeLibrary()
    )
    with session_factory() as db:
        artist = Artist(
            name="Skip Artist",
            tidal_id="1001",
            monitored=True,
            policy="all",
            release_types=["album"],
            extra={},
        )
        db.add(artist)
        db.flush()
        _link_download(db)
        album_a = Album(
            artist_id=artist.id,
            title="Album A",
            tidal_id="2001",
            status="owned",
            kind="album",
            release_date=date(2020, 1, 1),
            extra={},
        )
        album_b = Album(
            artist_id=artist.id,
            title="Album B",
            tidal_id="2002",
            status="owned",
            kind="album",
            release_date=date(2021, 1, 1),
            extra={},
        )
        db.add_all([album_a, album_b])
        db.flush()
        _track(db, library_dir, album_a, "Skip Artist/Album A/01.flac", b"a")
        _track(db, library_dir, album_b, "Skip Artist/Album B/01.flac", b"b")
        db.commit()
        artist_id = int(artist.id)
        album_a_id = int(album_a.id)
        album_b_id = int(album_b.id)

    job_id = _manifest_job(
        session_factory,
        settings,
        artist_id,
        source.discography("1001"),
        source=source,
        monkeypatch=monkeypatch,
        status="queued",
        attempts=0,
    )
    original_move = resync.recycle.move

    def move_and_change_b(root_path: Path, source_path: Path, **kwargs: Any) -> Path:
        destination = original_move(root_path, source_path, **kwargs)
        if Path(source_path).name == "Album A":
            _write(library_dir, "Skip Artist/Album B/01.flac", b"changed")
        return destination

    monkeypatch.setattr(resync.recycle, "move", move_and_change_b)
    assert dispatch.run_next(settings) is True
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None and job.status == "done", (job.error, job.extra)
        warnings = [str(item) for item in (job.extra.get("warnings") or [])]
        assert any("Album B" in item for item in warnings), warnings
        assert db.get(Album, album_a_id) is None
        album_b_row = db.get(Album, album_b_id)
        assert album_b_row is not None
        assert album_b_row.status == "owned"
        tracks_b = db.scalars(select(Track).where(Track.album_id == album_b_id)).all()
        assert len(tracks_b) == 1
        new_a = db.scalars(
            select(Album).where(
                Album.artist_id == artist_id,
                Album.tidal_id == "2001",
            )
        ).all()
        assert len(new_a) == 1
        assert int(new_a[0].id) != album_a_id
        assert new_a[0].status == "wanted"
        downloads = db.scalars(select(Job).where(Job.kind == "download")).all()
        by_tidal = {str(item.payload["tidal_id"]): item for item in downloads}
        assert sorted(by_tidal) == ["2001", "2002"]
        assert by_tidal["2001"].extra.get("resync_job_id") == job_id
        assert by_tidal["2001"].extra.get("resync_album_id") == int(new_a[0].id)
        assert by_tidal["2002"].extra.get("resync_job_id") == job_id
        assert by_tidal["2002"].extra.get("resync_album_id") == album_b_id
    assert (library_dir / "Skip Artist/Album B/01.flac").read_bytes() == b"changed"
    assert not (library_dir / "Skip Artist/Album A").exists()

