from __future__ import annotations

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
from mutagen.flac import FLAC
from sqlalchemy import select

from musicbuddy.db.music import Album, Job, Track
from musicbuddy.jobs import dispatch
from musicbuddy.jobs import library as library_jobs
from musicbuddy.main import create_app
from musicbuddy.providers.plex import FakePlexProvider

ALBUM_MBID = "11111111-1111-4111-8111-111111111111"
TRACK_MBIDS = {
    "track-101": "22222222-2222-4222-8222-222222222222",
    "track-102": "33333333-3333-4333-8333-333333333333",
}
TRACK_ISRCS = {
    "track-101": "USABC2400001",
    "track-102": "USABC2400002",
}
TRACK_SPECS = [
    {
        "id": "track-101",
        "title": "First Song",
        "track": 1,
        "frequency": 440,
    },
    {
        "id": "track-102",
        "title": "Second Song",
        "track": 2,
        "frequency": 660,
    },
]
EXPECTED_FILES = [
    "Flow Artist/Flow Album (2024)/01 - First Song.flac",
    "Flow Artist/Flow Album (2024)/02 - Second Song.flac",
]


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
    """Fake TIDAL source that produces a fresh stereo FLAC with ffmpeg per track."""

    def __init__(self) -> None:
        self.album_calls: list[str] = []
        self.discography_calls: list[str] = []
        self.downloads: list[tuple[str, Path]] = []

    def search(self, query: str) -> dict[str, Any]:
        return {"artists": [], "albums": []}

    def discography(self, artist_id: str) -> list[dict[str, Any]]:
        self.discography_calls.append(artist_id)
        if artist_id != "artist-123":
            return []
        return [
            {
                "id": "123",
                "title": "Flow Album",
                "artist": "Flow Artist",
                "artist_id": "artist-123",
                "cover": None,
                "date": "2024-05-03",
                "kind": "album",
                "quality": "LOSSLESS",
                "explicit": True,
                "immersive": False,
                "deluxe": False,
                "track_count": len(TRACK_SPECS),
            }
        ]

    def album(self, album_id: str) -> dict[str, Any]:
        self.album_calls.append(album_id)
        if album_id != "123":
            raise AssertionError(f"Unexpected TIDAL album request: {album_id}")
        return {
            "id": "123",
            "title": "Flow Album",
            "artist": "Flow Artist",
            "artist_id": "artist-123",
            "cover": None,
            "date": "2024-05-03",
            "kind": "album",
            "year": 2024,
            "barcode": "0123456789012",
            "explicit": True,
            "quality": "LOSSLESS",
            "immersive": False,
            "deluxe": False,
            "complete": True,
            "track_count": len(TRACK_SPECS),
            "label": "Flow Records",
            "tracks": [
                {
                    "id": spec["id"],
                    "title": spec["title"],
                    "artist": "Flow Artist",
                    "artists": ["Flow Artist"],
                    "disc": 1,
                    "discs": 1,
                    "track": spec["track"],
                    "isrc": TRACK_ISRCS[spec["id"]],
                }
                for spec in TRACK_SPECS
            ],
        }

    def download(
        self,
        track_id: str,
        target: Path,
        *,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        spec = next((item for item in TRACK_SPECS if item["id"] == track_id), None)
        if spec is None:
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
                (
                    f"sine=frequency={spec['frequency']}:duration=0.25:"
                    "sample_rate=44100"
                ),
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


class StubPlexLibrary:
    """Plex library stub that asserts the album is complete before scanning."""

    def __init__(self, expected_album_dir: Path) -> None:
        self.expected_album_dir = expected_album_dir
        self.scans: list[Path] = []
        self.confirmations: list[tuple[Path, str, str | None]] = []

    def scan_album(self, path: Path) -> None:
        scanned = Path(path)
        assert scanned == self.expected_album_dir
        assert sorted(
            item.relative_to(scanned).as_posix() for item in scanned.rglob("*") if item.is_file()
        ) == [
            "01 - First Song.flac",
            "02 - Second Song.flac",
        ]
        self.scans.append(scanned)

    def confirm_album(
        self, path: Path, *, title: str, artist: str | None = None
    ) -> bool:
        self.confirmations.append((Path(path), title, artist))
        return True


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

    album_dir = library_dir / "Flow Artist" / "Flow Album (2024)"
    plex = StubPlexLibrary(album_dir)
    monkeypatch.setattr(
        library_jobs, "plex_library_provider_for", lambda settings_arg: plex
    )

    app = create_app(settings, plex_provider=fake_provider)
    with TestClient(app) as client:
        yield SimpleNamespace(
            settings=settings,
            app=app,
            client=client,
            source=source,
            plex=plex,
            library_dir=library_dir,
            staging_dir=staging_dir,
            album_dir=album_dir,
        )


def _musicbrainz_response(request: httpx.Request) -> httpx.Response:
    query = request.url.params.get("query", "")
    if request.url.path == "/ws/2/release":
        if query == "barcode:0123456789012":
            return httpx.Response(200, json={"releases": [{"id": ALBUM_MBID}]})
        return httpx.Response(200, json={"releases": []})
    if request.url.path == "/ws/2/recording":
        for spec in TRACK_SPECS:
            track_id = spec["id"]
            if TRACK_ISRCS[track_id] in query:
                return httpx.Response(
                    200,
                    json={
                        "recordings": [
                            {
                                "id": TRACK_MBIDS[track_id],
                                "title": spec["title"],
                                "length": 250,
                                "artist-credit": [{"name": "Flow Artist"}],
                            }
                        ]
                    },
                )
        return httpx.Response(200, json={"recordings": []})
    raise AssertionError(f"Unexpected MusicBrainz request: {request.url}")


def _assert_tagged_album(album_dir: Path) -> None:
    files = sorted(album_dir.glob("*.flac"))
    assert [path.relative_to(album_dir).as_posix() for path in files] == [
        "01 - First Song.flac",
        "02 - Second Song.flac",
    ]
    for path, spec in zip(files, TRACK_SPECS, strict=True):
        track_id = spec["id"]
        flac = FLAC(path)
        assert flac["title"] == [spec["title"]]
        assert flac["album"] == ["Flow Album"]
        assert flac["albumartist"] == ["Flow Artist"]
        assert flac["artist"] == ["Flow Artist"]
        assert list(flac["artists"]) == ["Flow Artist"]
        assert flac["date"] == ["2024"]
        assert flac["tracknumber"] == [str(spec["track"])]
        assert flac["discnumber"] == ["1"]
        assert flac["disctotal"] == ["1"]
        assert flac["isrc"] == [TRACK_ISRCS[track_id]]
        assert flac["barcode"] == ["0123456789012"]
        assert flac["label"] == ["Flow Records"]
        assert flac["explicit"] == ["1"]
        assert flac["compilation"] == ["0"]
        assert flac["tidal_track_id"] == [track_id]
        assert flac["tidal_album_id"] == ["123"]
        assert flac["musicbrainz_albumid"] == [ALBUM_MBID]
        assert flac["musicbrainz_trackid"] == [TRACK_MBIDS[track_id]]
        assert flac["musicbrainz_recordingid"] == [TRACK_MBIDS[track_id]]
        assert flac.pictures == []


def _assert_no_partial_destination(ctx: SimpleNamespace) -> None:
    assert ctx.library_dir.is_dir()
    assert sorted(
        path.name for path in ctx.library_dir.iterdir() if path.name != ".recycle"
    ) == ["Flow Artist"]
    artist_dir = ctx.album_dir.parent
    assert sorted(path.name for path in artist_dir.iterdir()) == ["Flow Album (2024)"]
    assert sorted(
        path.relative_to(ctx.library_dir).as_posix()
        for path in ctx.library_dir.rglob("*")
        if path.is_file() and ".recycle" not in path.relative_to(ctx.library_dir).parts
    ) == EXPECTED_FILES
    assert ctx.staging_dir.is_dir()
    assert list(ctx.staging_dir.iterdir()) == []
    assert sorted(path.name for path in ctx.album_dir.iterdir()) == [
        "01 - First Song.flac",
        "02 - Second Song.flac",
    ]


def test_album_download_flow_publishes_tagged_tracks_and_repeats_stably(
    flow: SimpleNamespace,
) -> None:
    assert not flow.library_dir.exists()
    login = bootstrap_login(flow.client)
    assert login.status_code == 200, login.text
    headers = mutation_headers(login.json()["csrf"])

    with respx.mock(assert_all_called=False) as mock:
        release_route = mock.get("https://musicbrainz.test/ws/2/release").mock(
            side_effect=_musicbrainz_response
        )
        recording_route = mock.get("https://musicbrainz.test/ws/2/recording").mock(
            side_effect=_musicbrainz_response
        )

        requested = flow.client.post(
            "/api/downloads",
            json={"tidal_id": "123"},
            headers=headers,
        )
        assert requested.status_code == 200, requested.text
        job_id = requested.json()["id"]

        queued_jobs = flow.client.get("/api/jobs")
        assert queued_jobs.status_code == 200, queued_jobs.text
        assert queued_jobs.json()["downloads_enabled"] is True
        assert len(queued_jobs.json()["jobs"]) == 1
        queued = queued_jobs.json()["jobs"][0]
        assert queued["id"] == job_id
        assert queued["kind"] == "download"
        assert queued["title"] == "Download"
        assert queued["status"] == "queued"
        assert queued["progress"] == 0
        assert queued["error"] is None

        assert dispatch.run_next(flow.settings) is True
        with flow.app.state.session_factory() as db:
            follow_up = db.scalars(
                select(Job).where(Job.kind == "listen_match")
            ).one()
            assert follow_up.status == "queued"
            assert follow_up.payload == {"trigger": "download", "job_id": job_id}
        assert dispatch.run_next(flow.settings) is True
        assert dispatch.run_next(flow.settings) is False

        assert release_route.call_count == 1
        assert recording_route.call_count == 2
        assert flow.source.album_calls == ["123"]
        assert [track_id for track_id, _path in flow.source.downloads] == [
            "track-101",
            "track-102",
        ]
        assert flow.plex.scans == [flow.album_dir]
        assert flow.plex.confirmations == [
            (flow.album_dir, "Flow Album", "Flow Artist")
        ]

        _assert_no_partial_destination(flow)
        _assert_tagged_album(flow.album_dir)

        jobs = flow.client.get("/api/jobs")
        assert jobs.status_code == 200, jobs.text
        jobs_payload = jobs.json()
        assert jobs_payload["downloads_enabled"] is True
        assert sorted(item["kind"] for item in jobs_payload["jobs"]) == [
            "download",
            "listen_match",
        ]
        done = next(item for item in jobs_payload["jobs"] if item["id"] == job_id)
        assert done["id"] == job_id
        assert done["kind"] == "download"
        assert done["title"] == "Flow Album"
        assert done["status"] == "done"
        assert done["progress"] == 100
        assert done["error"] is None
        assert done["finished_at"] is not None

        library = flow.client.get("/api/library")
        assert library.status_code == 200, library.text
        library_payload = library.json()
        assert library_payload["total"] == 1
        assert len(library_payload["artists"]) == 1
        assert library_payload["artists"][0]["name"] == "Flow Artist"
        assert library_payload["artists"][0]["tidal_id"] == "artist-123"
        assert len(library_payload["albums"]) == 1
        album = library_payload["albums"][0]
        assert album["title"] == "Flow Album"
        assert album["artist"] == "Flow Artist"
        assert album["tidal_id"] == "123"
        assert album["date"] == "2024-05-03"
        assert album["kind"] == "album"
        assert album["status"] == "owned"
        assert album["tracks"] == 2
        assert album["quality"] == "LOSSLESS"
        assert album["cover"] is None
        assert library_payload["review"] == []
        assert library_payload["review_total"] == 0

        with flow.app.state.session_factory() as db:
            album_rows = db.scalars(select(Album)).all()
            assert len(album_rows) == 1
            assert album_rows[0].mbid == ALBUM_MBID
            assert album_rows[0].extra["plex_confirmed"] is True
            track_rows = db.scalars(select(Track).order_by(Track.path)).all()
            assert [row.path for row in track_rows] == EXPECTED_FILES
            assert [row.mbid for row in track_rows] == [
                TRACK_MBIDS["track-101"],
                TRACK_MBIDS["track-102"],
            ]
            assert [row.isrc for row in track_rows] == [
                TRACK_ISRCS["track-101"],
                TRACK_ISRCS["track-102"],
            ]
            assert [row.confidence for row in track_rows] == [0.95, 0.95]
            job_rows = db.scalars(select(Job)).all()
            assert len(job_rows) == 2
            download_rows = [row for row in job_rows if row.kind == "download"]
            assert len(download_rows) == 1
            assert download_rows[0].status == "done"
            assert download_rows[0].attempts == 1
            assert download_rows[0].payload == {"tidal_id": "123"}
            assert download_rows[0].error is None

        first_files = {
            path.relative_to(flow.album_dir).as_posix(): path.read_bytes()
            for path in flow.album_dir.glob("*.flac")
        }
        first_library = library_payload

        repeated = flow.client.post(
            "/api/downloads",
            json={"tidal_id": "123"},
            headers=headers,
        )
        assert repeated.status_code == 200, repeated.text
        repeat_job_id = repeated.json()["id"]
        assert repeat_job_id != job_id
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
                "job_id": repeat_job_id,
            }
        assert dispatch.run_next(flow.settings) is True
        assert dispatch.run_next(flow.settings) is False

        assert release_route.call_count == 1
        assert recording_route.call_count == 2
        assert flow.source.album_calls == ["123", "123"]
        assert len(flow.source.downloads) == 2
        assert flow.plex.scans == [flow.album_dir, flow.album_dir]
        assert len(flow.plex.confirmations) == 2

        _assert_no_partial_destination(flow)
        _assert_tagged_album(flow.album_dir)
        assert {
            path.relative_to(flow.album_dir).as_posix(): path.read_bytes()
            for path in flow.album_dir.glob("*.flac")
        } == first_files

        library_after = flow.client.get("/api/library")
        assert library_after.status_code == 200, library_after.text
        assert library_after.json() == first_library

        jobs_after = flow.client.get("/api/jobs")
        assert jobs_after.status_code == 200, jobs_after.text
        jobs_after_payload = jobs_after.json()
        assert jobs_after_payload["downloads_enabled"] is True
        assert sorted(item["kind"] for item in jobs_after_payload["jobs"]) == [
            "download",
            "download",
            "listen_match",
            "listen_match",
        ]
        download_jobs = [
            item for item in jobs_after_payload["jobs"] if item["kind"] == "download"
        ]
        assert {item["id"] for item in download_jobs} == {
            job_id,
            repeat_job_id,
        }
        for item in download_jobs:
            assert item["kind"] == "download"
            assert item["title"] == "Flow Album"
            assert item["status"] == "done"
            assert item["progress"] == 100
            assert item["error"] is None
            assert item["finished_at"] is not None

        with flow.app.state.session_factory() as db:
            assert len(db.scalars(select(Album)).all()) == 1
            assert len(db.scalars(select(Track)).all()) == 2
            job_rows = db.scalars(select(Job)).all()
            assert len(job_rows) == 4
            assert sorted(row.kind for row in job_rows) == [
                "download",
                "download",
                "listen_match",
                "listen_match",
            ]
