from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
import respx
from conftest import bootstrap_login, mutation_headers
from fastapi.testclient import TestClient
from sqlalchemy import select

from musicbuddy.core.recycle import LOCK_NAME
from musicbuddy.db.music import Album, Artist, Job, Release, Track
from musicbuddy.jobs import dispatch
from musicbuddy.jobs import library as library_jobs
from musicbuddy.main import create_app
from musicbuddy.providers.plex import FakePlexProvider

SINGLE_ISRC = "USABC2500001"
ALBUM_ISRC_TWO = "USABC2500002"
SINGLE_TRACK_ID = "track-single-1"
ALBUM_TRACK_ONE_ID = "track-album-1"
ALBUM_TRACK_TWO_ID = "track-album-2"
SINGLE_MBID = {
    SINGLE_ISRC: ("22222222-2222-4222-8222-222222222201", "Lead Single"),
    ALBUM_ISRC_TWO: ("22222222-2222-4222-8222-222222222202", "Second Song"),
}
TRACK_FREQUENCIES = {
    SINGLE_TRACK_ID: 440,
    ALBUM_TRACK_ONE_ID: 440,
    ALBUM_TRACK_TWO_ID: 660,
}


@pytest.fixture(autouse=True)
def _isolate_music_tables(database_url: str) -> Iterator[None]:
    def clean() -> None:
        with psycopg.connect(database_url, autocommit=True) as conn:
            conn.execute(
                "TRUNCATE TABLE tracks, albums, artists, links, jobs RESTART IDENTITY CASCADE"
            )
            for table in ("musicbrainz_cache", "musicbrainz_rate_state"):
                if conn.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()[0]:
                    conn.execute(f"DELETE FROM {table}")

    clean()
    yield
    clean()


class GeneratedFlacTidalSource:
    """Fake TIDAL source serving a single and the later album that covers it."""

    def __init__(self) -> None:
        self.album_calls: list[str] = []
        self.discography_calls: list[str] = []
        self.downloads: list[tuple[str, Path]] = []

    def search(self, query: str) -> dict[str, Any]:
        return {"artists": [], "albums": []}

    def discography(self, artist_id: str) -> list[dict[str, Any]]:
        self.discography_calls.append(artist_id)
        return []

    def _catalog(self) -> dict[str, dict[str, Any]]:
        return {
            "1001": {
                "id": "1001",
                "title": "Lead Single",
                "artist": "Flow Artist",
                "artist_id": "artist-123",
                "cover": None,
                "date": "2025-01-10",
                "kind": "single",
                "year": 2025,
                "barcode": None,
                "explicit": False,
                "quality": "LOSSLESS",
                "immersive": False,
                "deluxe": False,
                "complete": True,
                "track_count": 1,
                "label": "Flow Records",
                "tracks": [
                    {
                        "id": SINGLE_TRACK_ID,
                        "title": "Lead Single",
                        "artist": "Flow Artist",
                        "artists": ["Flow Artist"],
                        "disc": 1,
                        "discs": 1,
                        "track": 1,
                        "isrc": SINGLE_ISRC,
                    }
                ],
            },
            "1002": {
                "id": "1002",
                "title": "Flow Album",
                "artist": "Flow Artist",
                "artist_id": "artist-123",
                "cover": None,
                "date": "2025-05-03",
                "kind": "album",
                "year": 2025,
                "barcode": None,
                "explicit": False,
                "quality": "LOSSLESS",
                "immersive": False,
                "deluxe": False,
                "complete": True,
                "track_count": 2,
                "label": "Flow Records",
                "tracks": [
                    {
                        "id": ALBUM_TRACK_ONE_ID,
                        "title": "Lead Single",
                        "artist": "Flow Artist",
                        "artists": ["Flow Artist"],
                        "disc": 1,
                        "discs": 1,
                        "track": 1,
                        "isrc": SINGLE_ISRC,
                    },
                    {
                        "id": ALBUM_TRACK_TWO_ID,
                        "title": "Second Song",
                        "artist": "Flow Artist",
                        "artists": ["Flow Artist"],
                        "disc": 1,
                        "discs": 1,
                        "track": 2,
                        "isrc": ALBUM_ISRC_TWO,
                    },
                ],
            },
        }

    def album(self, album_id: str) -> dict[str, Any]:
        self.album_calls.append(album_id)
        catalog = self._catalog()
        if album_id not in catalog:
            raise AssertionError(f"Unexpected TIDAL album request: {album_id}")
        return catalog[album_id]

    def download(
        self,
        track_id: str,
        target: Path,
        *,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        frequency = TRACK_FREQUENCIES.get(track_id)
        if frequency is None:
            raise AssertionError(f"Unexpected TIDAL track download: {track_id}")
        destination = Path(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={frequency}:duration=0.25:sample_rate=44100",
                "-ac",
                "2",
                "-c:a",
                "flac",
                "-f",
                "flac",
                str(destination),
            ],
            check=True,
        )
        if on_bytes is not None:
            on_bytes(destination.stat().st_size)
        self.downloads.append((track_id, destination))


@pytest.fixture
def flow(
    settings_factory: Any,
    fake_provider: FakePlexProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[SimpleNamespace]:
    library_dir = tmp_path / "library"
    staging_dir = tmp_path / "staging"
    settings = settings_factory(
        library_path=str(library_dir),
        staging_path=str(staging_dir),
        downloads_enabled=True,
        musicbrainz_url="https://musicbrainz.test",
    )
    source = GeneratedFlacTidalSource()
    monkeypatch.setattr(library_jobs, "source_for", lambda db, settings_arg: source)
    monkeypatch.setattr(library_jobs, "sleep", lambda seconds: None)
    monkeypatch.setattr(library_jobs, "uniform", lambda low, high: 0.0)
    monkeypatch.setattr(library_jobs, "plex_library_provider_for", lambda settings_arg: None)

    app = create_app(settings, plex_provider=fake_provider)
    with TestClient(app) as client:
        yield SimpleNamespace(
            settings=settings,
            app=app,
            client=client,
            source=source,
            library_dir=library_dir,
            staging_dir=staging_dir,
        )


def _musicbrainz_response(request: httpx.Request) -> httpx.Response:
    query = request.url.params.get("query", "")
    if request.url.path == "/ws/2/release":
        return httpx.Response(200, json={"releases": []})
    if request.url.path == "/ws/2/recording":
        for isrc, (mbid, title) in SINGLE_MBID.items():
            if isrc in query:
                return httpx.Response(
                    200,
                    json={
                        "recordings": [
                            {
                                "id": mbid,
                                "title": title,
                                "length": 250,
                                "artist-credit": [{"name": "Flow Artist"}],
                            }
                        ]
                    },
                )
        return httpx.Response(200, json={"recordings": []})
    raise AssertionError(f"Unexpected MusicBrainz request: {request.url}")


def test_single_download_then_album_download_recycles_single(
    flow: SimpleNamespace,
) -> None:
    login = bootstrap_login(flow.client)
    assert login.status_code == 200, login.text
    headers = mutation_headers(login.json()["csrf"])

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://musicbrainz.test/ws/2/recording").mock(
            side_effect=_musicbrainz_response
        )

        single_request = flow.client.post(
            "/api/downloads",
            json={"tidal_id": "1001"},
            headers=headers,
        )
        assert single_request.status_code == 200, single_request.text
        single_job_id = single_request.json()["id"]
        assert dispatch.run_next(flow.settings) is True
        with flow.app.state.session_factory() as db:
            follow_up = db.scalars(
                select(Job).where(Job.kind == "listen_match")
            ).one()
            assert follow_up.status == "queued"
            assert follow_up.payload == {
                "trigger": "download",
                "job_id": single_job_id,
            }
        assert dispatch.run_next(flow.settings) is True
        assert dispatch.run_next(flow.settings) is False

        single_dir = flow.library_dir / "Flow Artist" / "Lead Single (2025)"
        single_file = single_dir / "01 - Lead Single.flac"
        assert single_file.is_file()

        with flow.app.state.session_factory() as db:
            single_artist = db.scalar(select(Artist).where(Artist.tidal_id == "artist-123"))
            assert single_artist is not None
            single_album = db.scalar(select(Album).where(Album.tidal_id == "1001"))
            assert single_album is not None
            assert single_album.kind == "single"
            assert single_album.status == "owned"
            db.add(
                Release(
                    artist_id=single_artist.id,
                    title="Lead Single",
                    kind="single",
                    source="tidal",
                    tidal_id="1001",
                    status="downloaded",
                    album_id=single_album.id,
                    extra={},
                )
            )
            db.commit()

        album_request = flow.client.post(
            "/api/downloads",
            json={"tidal_id": "1002"},
            headers=headers,
        )
        assert album_request.status_code == 200, album_request.text
        album_job_id = album_request.json()["id"]
        assert dispatch.run_next(flow.settings) is True
        with flow.app.state.session_factory() as db:
            follow_up = db.scalars(
                select(Job)
                .where(Job.kind == "listen_match")
                .order_by(Job.id)
            ).all()
            assert len(follow_up) == 2
            assert follow_up[-1].status == "queued"
            assert follow_up[-1].payload == {
                "trigger": "download",
                "job_id": album_job_id,
            }
        assert dispatch.run_next(flow.settings) is True
        assert dispatch.run_next(flow.settings) is False

    album_dir = flow.library_dir / "Flow Artist" / "Flow Album (2025)"
    assert sorted(path.name for path in album_dir.iterdir()) == [
        "01 - Lead Single.flac",
        "02 - Second Song.flac",
    ]
    assert not single_file.exists()
    assert not single_dir.exists()

    recycle_dir = flow.library_dir / ".recycle"
    entries = sorted(
        path.name for path in recycle_dir.iterdir() if path.name != LOCK_NAME
    )
    manifests = [name for name in entries if name.endswith(".json")]
    recycled = [name for name in entries if not name.endswith(".json")]
    assert len(recycled) == 1
    assert len(manifests) == 1
    recycled_file = recycle_dir / recycled[0]
    assert recycled[0].endswith("-01 - Lead Single.flac")
    assert recycled_file.is_file()
    assert manifests[0] == recycled[0] + ".json"
    payload = json.loads((recycle_dir / manifests[0]).read_text(encoding="utf-8"))
    assert payload["original_path"] == "Flow Artist/Lead Single (2025)/01 - Lead Single.flac"
    assert payload["recycled_at"]

    with flow.app.state.session_factory() as db:
        albums = db.scalars(select(Album).order_by(Album.id)).all()
        assert [(row.tidal_id, row.kind, row.status) for row in albums] == [
            ("1001", "single", "superseded"),
            ("1002", "album", "owned"),
        ]
        single_album = albums[0]
        album_album = albums[1]
        recorded = single_album.extra.get("recycled")
        assert isinstance(recorded, list)
        assert recorded == [str(recycled_file)]
        assert album_album.extra.get("recycled") is None

        tracks = db.scalars(select(Track).order_by(Track.path)).all()
        assert [row.path for row in tracks] == [
            "Flow Artist/Flow Album (2025)/01 - Lead Single.flac",
            "Flow Artist/Flow Album (2025)/02 - Second Song.flac",
        ]
        assert [row.album_id for row in tracks] == [album_album.id, album_album.id]

        releases = db.scalars(select(Release)).all()
        assert len(releases) == 1
        assert releases[0].status == "superseded"

    assert sorted(track_id for track_id, _ in flow.source.downloads) == sorted(
        [SINGLE_TRACK_ID, ALBUM_TRACK_ONE_ID, ALBUM_TRACK_TWO_ID]
    )
