from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import bootstrap_login, mutation_headers
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from musicbuddy.api import artists as artists_api
from musicbuddy.core import settings_store
from musicbuddy.core.artwork import local_art_hash
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Album, Artist, Link, Release, Track
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    FakeSourceProvider,
    TidalProviderError,
    TidalSourceProvider,
)


def _admin_login(client: TestClient) -> str:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    return str(response.json()["csrf"])


def _link_download(app: Any) -> None:
    with app.state.session_factory() as db:
        existing = db.scalar(
            select(Link.id).where(Link.key == DOWNLOAD_LINK_KEY)
        )
        if existing is None:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret="download-secret",
                    extra={},
                )
            )
            db.commit()


class _FakeDownloadAuthSession:
    """Minimal tidalapi session double for the download link PKCE flow."""

    def __init__(self) -> None:
        self.config = SimpleNamespace(
            code_verifier="verifier",
            client_unique_key="unique-client-key",
            pkce_uri_redirect="https://tidal.com/android/login/auth",
        )
        self.token_type: str | None = None
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.expiry_time: datetime | None = None
        self.is_pkce = False

    def pkce_login_url(self) -> str:
        return "https://login.tidal.com/authorize?client_id=test"

    def pkce_get_auth_token(self, redirect: str) -> dict[str, Any]:
        del redirect
        return {
            "access_token": "download-access-secret",
            "refresh_token": "download-refresh-secret",
            "expires_in": 3600,
            "token_type": "Bearer",
        }

    def process_auth_token(
        self, payload: dict[str, Any], is_pkce_token: bool = True
    ) -> bool:
        self.access_token = str(payload["access_token"])
        self.refresh_token = str(payload["refresh_token"])
        self.expiry_time = datetime.now(UTC) + timedelta(
            seconds=int(payload["expires_in"])
        )
        self.token_type = str(payload["token_type"])
        self.is_pkce = is_pkce_token
        return True


def _seed_artists(app: Any) -> dict[str, int]:
    with app.state.session_factory() as db:
        alpha = Artist(
            name="alpha",
            tidal_id=None,
            mbid="mbid-alpha",
            monitored=False,
            policy="future",
            release_types=["single"],
            extra={},
        )
        beta = Artist(
            name="Beta",
            tidal_id="111",
            mbid=None,
            monitored=True,
            policy="albums",
            release_types=["album", "ep"],
            extra={},
        )
        gamma = Artist(name="gamma", extra={})
        db.add_all([alpha, beta, gamma])
        db.flush()

        local_art = {
            "source": "file",
            "name": "cover.jpg",
            "mtime": 1700000000,
            "size": 1234,
        }
        alpha_old = Album(
            artist_id=alpha.id,
            title="Alpha Old",
            release_date=date(2020, 1, 1),
            kind="album",
            status="owned",
            cover="https://covers.example/alpha-old.jpg",
            extra={"quality": "lossless"},
        )
        alpha_no_art = Album(
            artist_id=alpha.id,
            title="Alpha No Art",
            release_date=date(2024, 1, 1),
            kind="album",
            status="owned",
            cover=None,
            extra={},
        )
        alpha_local = Album(
            artist_id=alpha.id,
            title="Alpha Local Art",
            release_date=date(2025, 1, 1),
            kind="album",
            status="owned",
            cover="https://covers.example/alpha-remote.jpg",
            extra={"local_art": local_art},
        )
        alpha_newest = Album(
            artist_id=alpha.id,
            title="Alpha Newest Owned",
            release_date=date(2026, 1, 1),
            kind="album",
            status="owned",
            cover=None,
            extra={},
        )
        alpha_undated = Album(
            artist_id=alpha.id,
            title="Alpha Undated",
            release_date=None,
            kind="ep",
            status="owned",
            cover="https://covers.example/alpha-undated.jpg",
            extra={},
        )
        alpha_wanted = Album(
            artist_id=alpha.id,
            title="Alpha Wanted",
            release_date=date(2027, 1, 1),
            kind="album",
            status="wanted",
            cover="https://covers.example/alpha-wanted.jpg",
            extra={},
        )
        beta_owned = Album(
            artist_id=beta.id,
            title="Beta Owned",
            release_date=date(2022, 5, 1),
            kind="album",
            status="owned",
            cover="https://covers.example/beta.jpg",
            extra={},
        )
        db.add_all(
            [
                alpha_old,
                alpha_no_art,
                alpha_local,
                alpha_newest,
                alpha_undated,
                alpha_wanted,
                beta_owned,
            ]
        )
        db.flush()
        db.add_all(
            [
                Track(
                    album_id=alpha_local.id,
                    title="Alpha Track",
                    path="/library/alpha/01.flac",
                    confidence=1.0,
                    extra={},
                ),
                Track(
                    album_id=beta_owned.id,
                    title="Beta Track",
                    path="/library/beta/01.flac",
                    confidence=1.0,
                    extra={},
                ),
            ]
        )
        db.commit()
        return {
            "alpha": alpha.id,
            "beta": beta.id,
            "gamma": gamma.id,
            "alpha_old": alpha_old.id,
            "alpha_no_art": alpha_no_art.id,
            "alpha_local": alpha_local.id,
            "alpha_newest": alpha_newest.id,
            "alpha_undated": alpha_undated.id,
            "alpha_wanted": alpha_wanted.id,
            "beta_owned": beta_owned.id,
            "local_art_hash": local_art_hash(local_art),
        }


def test_artist_list_requires_auth_paginates_orders_and_filters(
    client: TestClient, app: Any
) -> None:
    assert client.get("/api/library/artists").status_code == 401
    assert client.get("/api/artists/1").status_code == 401
    assert client.get("/api/artists/1/tidal").status_code == 401

    _admin_login(client)
    ids = _seed_artists(app)

    response = client.get("/api/library/artists")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 3
    assert [item["name"] for item in payload["items"]] == [
        "alpha",
        "Beta",
        "gamma",
    ]

    alpha = payload["items"][0]
    assert alpha == {
        "id": ids["alpha"],
        "name": "alpha",
        "tidal_id": None,
        "mbid": "mbid-alpha",
        "monitored": False,
        "policy": "future",
        "release_types": ["single"],
        "albums": 5,
        "cover": (
            f"/api/library/albums/{ids['alpha_local']}/cover"
            f"?v={ids['local_art_hash']}"
        ),
    }
    assert payload["items"][1]["tidal_id"] == "111"
    assert payload["items"][1]["albums"] == 1
    assert payload["items"][1]["cover"] == "https://covers.example/beta.jpg"
    assert payload["items"][2]["albums"] == 0
    assert payload["items"][2]["cover"] is None

    page = client.get("/api/library/artists", params={"limit": 2, "offset": 1})
    assert page.status_code == 200, page.text
    page_payload = page.json()
    assert page_payload["total"] == 3
    assert [item["name"] for item in page_payload["items"]] == ["Beta", "gamma"]

    filtered = client.get("/api/library/artists", params={"q": "ALP"})
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["total"] == 1
    assert [item["name"] for item in filtered.json()["items"]] == ["alpha"]

    literal_percent = client.get("/api/library/artists", params={"q": "%"})
    assert literal_percent.status_code == 200
    assert literal_percent.json() == {"items": [], "total": 0}

    assert client.get("/api/library/artists", params={"limit": 0}).status_code == 422
    assert client.get("/api/library/artists", params={"limit": 101}).status_code == 422
    assert client.get("/api/library/artists", params={"offset": -1}).status_code == 422


def test_library_artists_counts_cover_without_n_plus_one(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    ids = _seed_artists(app)

    payload = client.get("/api/library/artists", params={"limit": 100}).json()
    by_name = {item["name"]: item for item in payload["items"]}
    assert by_name["alpha"]["albums"] == 5
    assert by_name["alpha"]["cover"] == (
        f"/api/library/albums/{ids['alpha_local']}/cover"
        f"?v={ids['local_art_hash']}"
    )
    assert by_name["Beta"]["albums"] == 1
    assert by_name["Beta"]["cover"] == "https://covers.example/beta.jpg"
    assert by_name["gamma"] == {
        "id": ids["gamma"],
        "name": "gamma",
        "tidal_id": None,
        "mbid": None,
        "monitored": False,
        "policy": "all",
        "release_types": ["album", "ep", "single"],
        "albums": 0,
        "cover": None,
    }


def test_library_artists_without_limit_returns_all_with_fixed_query_count(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    total_artists = 300
    with app.state.session_factory() as db:
        artists = [
            Artist(name=f"Artist {index:03d}", extra={})
            for index in range(total_artists)
        ]
        db.add_all(artists)
        db.flush()
        db.add_all(
            [
                Album(
                    artist_id=artist.id,
                    title=f"Album {index:03d}",
                    kind="album",
                    status="owned",
                    cover=None,
                    extra={},
                )
                for index, artist in enumerate(artists)
            ]
        )
        db.commit()

    response = client.get("/api/library/artists")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == total_artists
    assert len(payload["items"]) == total_artists
    assert [item["name"] for item in payload["items"]] == [
        f"Artist {index:03d}" for index in range(total_artists)
    ]
    assert all(item["albums"] == 1 for item in payload["items"])

    offset_page = client.get("/api/library/artists", params={"offset": 250})
    assert offset_page.status_code == 200, offset_page.text
    offset_payload = offset_page.json()
    assert offset_payload["total"] == total_artists
    assert len(offset_payload["items"]) == 50
    assert offset_payload["items"][0]["name"] == "Artist 250"

    limited = client.get("/api/library/artists", params={"limit": 100})
    assert limited.status_code == 200, limited.text
    assert len(limited.json()["items"]) == 100
    assert limited.json()["total"] == total_artists

    assert client.get("/api/library/artists", params={"limit": 0}).status_code == 422
    assert client.get("/api/library/artists", params={"limit": 101}).status_code == 422

    with app.state.session_factory() as db:
        bind = db.get_bind()

    def count_queries(params: dict[str, Any] | None) -> list[str]:
        statements: list[str] = []

        def capture(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: Any,
        ) -> None:
            statements.append(statement)

        event.listen(bind, "before_cursor_execute", capture)
        try:
            counted = client.get("/api/library/artists", params=params)
        finally:
            event.remove(bind, "before_cursor_execute", capture)
        assert counted.status_code == 200, counted.text
        return statements

    all_statements = count_queries(None)
    one_statements = count_queries({"q": "Artist 000"})
    assert len(all_statements) == len(one_statements)
    assert len(all_statements) <= 10


def test_artist_detail_sections_sorting_and_upcoming(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    ids = _seed_artists(app)
    today = utcnow().astimezone(UTC).date()
    with app.state.session_factory() as db:
        db.add_all(
            [
                Album(
                    artist_id=ids["alpha"],
                    title="Alpha Queued",
                    release_date=date(2026, 3, 1),
                    kind="album",
                    status="queued",
                    cover=None,
                    extra={},
                ),
                Album(
                    artist_id=ids["alpha"],
                    title="Alpha Failed",
                    release_date=date(2025, 6, 1),
                    kind="single",
                    status="failed",
                    cover=None,
                    extra={},
                ),
                Album(
                    artist_id=ids["alpha"],
                    title="Alpha Downloading",
                    release_date=None,
                    kind="album",
                    status="downloading",
                    cover=None,
                    extra={},
                ),
                Release(
                    artist_id=ids["alpha"],
                    title="Future Release",
                    kind="album",
                    release_date=today + timedelta(days=10),
                    source="tidal",
                    status="announced",
                    tidal_id="rel-future",
                    extra={"cover": "https://covers.example/future.jpg"},
                ),
                Release(
                    artist_id=ids["alpha"],
                    title="Today Release",
                    kind="single",
                    release_date=today,
                    source="tidal",
                    status="available",
                    tidal_id="rel-today",
                    extra={},
                ),
                Release(
                    artist_id=ids["alpha"],
                    title="Past Release",
                    kind="album",
                    release_date=today - timedelta(days=1),
                    source="tidal",
                    status="available",
                    tidal_id="rel-past",
                    extra={},
                ),
                Release(
                    artist_id=ids["alpha"],
                    title="Announced Undated",
                    kind="album",
                    release_date=None,
                    source="tidal",
                    status="announced",
                    tidal_id="rel-undated",
                    extra={"cover": "https://covers.example/undated.jpg"},
                ),
                Release(
                    artist_id=ids["alpha"],
                    title="Cancelled Undated",
                    kind="album",
                    release_date=None,
                    source="tidal",
                    status="skipped",
                    tidal_id="rel-cancelled",
                    extra={},
                ),
            ]
        )
        db.commit()

    response = client.get(f"/api/artists/{ids['alpha']}")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["artist"]["id"] == ids["alpha"]
    assert payload["artist"]["albums"] == 5
    assert payload["artist"]["cover"] == (
        f"/api/library/albums/{ids['alpha_local']}/cover"
        f"?v={ids['local_art_hash']}"
    )

    assert [item["title"] for item in payload["owned"]] == [
        "Alpha Newest Owned",
        "Alpha Local Art",
        "Alpha No Art",
        "Alpha Old",
        "Alpha Undated",
    ]
    assert [item["title"] for item in payload["missing"]] == [
        "Alpha Wanted",
        "Alpha Queued",
        "Alpha Failed",
        "Alpha Downloading",
    ]
    local_album = next(
        item for item in payload["owned"] if item["title"] == "Alpha Local Art"
    )
    assert local_album == {
        "id": ids["alpha_local"],
        "title": "Alpha Local Art",
        "artist": "alpha",
        "artist_id": ids["alpha"],
        "tidal_id": None,
        "cover": (
            f"/api/library/albums/{ids['alpha_local']}/cover"
            f"?v={ids['local_art_hash']}"
        ),
        "date": "2025-01-01",
        "kind": "album",
        "status": "owned",
        "tracks": 1,
        "quality": "unknown",
    }

    assert [
        (item["title"], item["release_date"], item["status"]) for item in payload["upcoming"]
    ] == [
        ("Today Release", today.isoformat(), "available"),
        (
            "Future Release",
            (today + timedelta(days=10)).isoformat(),
            "announced",
        ),
        ("Announced Undated", None, "announced"),
    ]
    future = payload["upcoming"][1]
    assert future == {
        "id": future["id"],
        "title": "Future Release",
        "kind": "album",
        "release_date": (today + timedelta(days=10)).isoformat(),
        "status": "announced",
        "tidal_id": "rel-future",
        "cover": "https://covers.example/future.jpg",
    }
    assert payload["upcoming"][2]["cover"] == "https://covers.example/undated.jpg"


def test_artist_upcoming_uses_configured_timezone_boundary(
    client: TestClient, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _admin_login(client)
    with app.state.session_factory() as db:
        artist = Artist(name="TZ Artist", extra={})
        db.add(artist)
        db.flush()
        db.add(
            Release(
                artist_id=artist.id,
                title="Boundary Release",
                kind="album",
                release_date=date(2026, 12, 20),
                source="tidal",
                status="announced",
                extra={},
            )
        )
        db.commit()
        artist_id = artist.id

    monkeypatch.setattr(
        artists_api, "utcnow", lambda: datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    )

    with app.state.session_factory() as db:
        settings_store.update(db, {"timezone": "America/New_York"})
    ny = client.get(f"/api/artists/{artist_id}")
    assert ny.status_code == 200, ny.text
    assert [item["title"] for item in ny.json()["upcoming"]] == [
        "Boundary Release"
    ]

    with app.state.session_factory() as db:
        settings_store.update(db, {"timezone": "UTC"})
    utc = client.get(f"/api/artists/{artist_id}")
    assert utc.status_code == 200, utc.text
    assert utc.json()["upcoming"] == []


def test_artist_detail_and_tidal_404(client: TestClient, app: Any) -> None:
    _admin_login(client)
    assert client.get("/api/artists/999999").status_code == 404
    assert client.get("/api/artists/999999/tidal").status_code == 404


def test_artist_tidal_unlinked_makes_no_provider_call(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    provider = FakeSourceProvider()
    app.state.tidal_source_provider = provider
    with app.state.session_factory() as db:
        artist = Artist(name="Unlinked Artist", tidal_id=None, extra={})
        db.add(artist)
        db.commit()
        artist_id = artist.id

    response = client.get(f"/api/artists/{artist_id}/tidal")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "linked": False,
        "image": None,
        "bio": None,
        "top_tracks": [],
        "tidal_url": None,
    }
    assert response.headers["cache-control"] == "private, max-age=300"


def test_artist_tidal_caches_details_and_passes_limit(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)

    class CountingProvider(FakeSourceProvider):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.calls: list[str] = []
            self.limits: list[int] = []
            self.bios: list[bool] = []

        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            self.calls.append(artist_tidal_id)
            self.limits.append(top_tracks_limit)
            self.bios.append(include_bio)
            return super().artist_details(
                artist_tidal_id,
                top_tracks_limit=top_tracks_limit,
                include_bio=include_bio,
            )

    tracks = [
        {
            "id": f"t{index}",
            "title": f"Track {index}",
            "name": f"Track {index}",
            "url": f"https://tidal.com/browse/track/t{index}",
            "album": "Album Zero" if index == 0 else None,
            "duration": 200 + index if index == 0 else None,
        }
        for index in range(12)
    ]
    provider = CountingProvider(
        artist_details={
            "555": {
                "name": "Tidal Artist",
                "tidal_id": "555",
                "image": "https://resources.tidal.com/images/artist.jpg",
                "bio": "Artist biography",
                "tidal_url": "https://tidal.com/browse/artist/555",
                "top_tracks": tracks,
            }
        }
    )
    app.state.tidal_source_provider = provider
    with app.state.session_factory() as db:
        artist = Artist(name="Tidal Artist", tidal_id="555", extra={})
        db.add(artist)
        db.commit()
        artist_id = artist.id
    _link_download(app)

    first = client.get(f"/api/artists/{artist_id}/tidal")
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "private, max-age=300"
    payload = first.json()
    assert payload["linked"] is True
    assert payload["image"] == "https://resources.tidal.com/images/artist.jpg"
    assert payload["bio"] == "Artist biography"
    assert payload["tidal_url"] == "https://tidal.com/browse/artist/555"
    assert len(payload["top_tracks"]) == 10
    assert payload["top_tracks"][0] == {
        "id": "t0",
        "title": "Track 0",
        "url": "https://tidal.com/browse/track/t0",
        "album": "Album Zero",
        "duration": 200,
    }
    assert payload["top_tracks"][1] == {
        "id": "t1",
        "title": "Track 1",
        "url": "https://tidal.com/browse/track/t1",
        "album": None,
        "duration": None,
    }
    assert provider.calls == ["555"]
    assert provider.limits == [10]
    assert provider.bios == [True]

    second = client.get(f"/api/artists/{artist_id}/tidal")
    assert second.status_code == 200, second.text
    assert second.json() == payload
    assert second.headers["cache-control"] == "private, max-age=300"
    assert provider.calls == ["555"]
    assert provider.limits == [10]
    assert provider.bios == [True]


def test_artist_tidal_error_mapping_and_errors_not_cached(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    with app.state.session_factory() as db:
        artist = Artist(name="Error Artist", tidal_id="777", extra={})
        db.add(artist)
        db.commit()
        artist_id = artist.id

    unlinked = client.get(f"/api/artists/{artist_id}/tidal")
    assert unlinked.status_code == 400, unlinked.text
    assert unlinked.json() == {"detail": "TIDAL download account is not linked"}

    class BlockedProvider(FakeSourceProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            self.calls += 1
            raise ProviderBlocked("tidal", utcnow() + timedelta(minutes=5))

    blocked_provider = BlockedProvider()
    app.state.tidal_source_provider = blocked_provider
    _link_download(app)
    blocked = client.get(f"/api/artists/{artist_id}/tidal")
    assert blocked.status_code == 503, blocked.text
    assert "paused until" in blocked.json()["detail"]
    assert int(blocked.headers["Retry-After"]) >= 0
    blocked_again = client.get(f"/api/artists/{artist_id}/tidal")
    assert blocked_again.status_code == 503
    assert blocked_provider.calls == 2

    class BrokenProvider(FakeSourceProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            self.calls += 1
            raise TidalProviderError("boom")

    broken_provider = BrokenProvider()
    app.state.tidal_source_provider = broken_provider
    failed = client.get(f"/api/artists/{artist_id}/tidal")
    assert failed.status_code == 502, failed.text
    assert failed.json() == {"detail": "TIDAL is unavailable"}
    assert broken_provider.calls == 1


def test_tidal_provider_artist_details_bio_album_duration_and_default_limit() -> None:
    class ProviderArtist:
        def __init__(
            self, *, bio_error: bool = False, bio_blocked: bool = False
        ) -> None:
            self.id = "artist-1"
            self.name = "Provider Artist"
            self.mbid = "mbid-1"
            self.limits: list[int | None] = []
            self.bio_calls = 0
            self._bio_error = bio_error
            self._bio_blocked = bio_blocked
            self._tracks = [
                SimpleNamespace(
                    id=f"t{index}",
                    name=f"Track {index}",
                    album=SimpleNamespace(name=f"Album {index}"),
                    duration=100 + index,
                )
                for index in range(10)
            ]

        def image(self, dimensions: int) -> str:
            assert dimensions == 480
            return "https://resources.tidal.com/images/image.jpg"

        def get_bio(self) -> str:
            self.bio_calls += 1
            if self._bio_blocked:
                raise ProviderBlocked("tidal", utcnow() + timedelta(minutes=5))
            if self._bio_error:
                raise RuntimeError("bio unavailable")
            return 'Intro [wimpLink artistId="1"]linked artist[/wimpLink] outro'

        def get_top_tracks(self, limit: int | None = None) -> list[Any]:
            self.limits.append(limit)
            return list(self._tracks)

    class Session:
        def __init__(self, artist: ProviderArtist) -> None:
            self._artist = artist

        def artist(self, artist_id: str) -> ProviderArtist:
            assert artist_id == "artist-1"
            return self._artist

    artist = ProviderArtist()
    provider = TidalSourceProvider(Session(artist))

    no_bio = provider.artist_details("artist-1")
    assert no_bio is not None
    assert artist.bio_calls == 0
    assert no_bio["bio"] is None
    assert artist.limits == [5]
    assert len(no_bio["top_tracks"]) == 5
    assert no_bio["top_tracks"][0] == {
        "id": "t0",
        "name": "Track 0",
        "title": "Track 0",
        "url": "https://tidal.com/browse/track/t0",
        "album": "Album 0",
        "duration": 100,
    }

    details = provider.artist_details(
        "artist-1", top_tracks_limit=10, include_bio=True
    )
    assert details is not None
    assert artist.bio_calls == 1
    assert details["bio"] == "Intro linked artist outro"
    assert artist.limits == [5, 10]
    assert len(details["top_tracks"]) == 10

    failing_artist = ProviderArtist(bio_error=True)
    failing_provider = TidalSourceProvider(Session(failing_artist))
    failing = failing_provider.artist_details("artist-1", include_bio=True)
    assert failing is not None
    assert failing["bio"] is None

    blocked_artist = ProviderArtist(bio_blocked=True)
    blocked_provider = TidalSourceProvider(Session(blocked_artist))
    with pytest.raises(ProviderBlocked):
        blocked_provider.artist_details("artist-1", include_bio=True)


def test_fake_source_provider_artist_details_respects_track_limit_and_bio() -> None:
    provider = FakeSourceProvider(
        artist_details={
            "x": {
                "name": "Fake Artist",
                "bio": "Fake bio",
                "top_tracks": [
                    {"id": str(index), "title": f"Track {index}", "url": "u"}
                    for index in range(8)
                ],
            }
        }
    )
    default = provider.artist_details("x")
    assert default is not None
    assert len(default["top_tracks"]) == 5
    assert default["bio"] is None
    ten = provider.artist_details("x", top_tracks_limit=10, include_bio=True)
    assert ten is not None
    assert len(ten["top_tracks"]) == 8
    assert ten["bio"] == "Fake bio"

    configured = provider.artist_details("x", include_bio=True)
    assert configured is not None
    assert configured["bio"] == "Fake bio"


def test_artist_tidal_cache_cleared_on_link_unlink_and_relink(
    client: TestClient, app: Any
) -> None:
    csrf = _admin_login(client)

    class CountingProvider(FakeSourceProvider):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.calls: list[str] = []

        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            self.calls.append(artist_tidal_id)
            return super().artist_details(
                artist_tidal_id,
                top_tracks_limit=top_tracks_limit,
                include_bio=include_bio,
            )

    provider = CountingProvider(
        artist_details={
            "555": {
                "name": "Tidal Artist",
                "tidal_id": "555",
                "bio": "Biography",
                "top_tracks": [],
            }
        }
    )
    app.state.tidal_source_provider = provider
    app.state.tidal_session_factory = _FakeDownloadAuthSession
    with app.state.session_factory() as db:
        artist = Artist(name="Tidal Artist", tidal_id="555", extra={})
        db.add(artist)
        db.commit()
        artist_id = artist.id

    def complete_download_link() -> None:
        connect = client.post(
            "/api/tidal/connect",
            json={"kind": "download"},
            headers=mutation_headers(csrf),
        )
        assert connect.status_code == 200, connect.text
        complete = client.post(
            "/api/tidal/complete",
            json={"redirect": "https://tidal.com/android/login/auth?code=code"},
            headers=mutation_headers(csrf),
        )
        assert complete.status_code == 200, complete.text

    complete_download_link()
    first = client.get(f"/api/artists/{artist_id}/tidal")
    assert first.status_code == 200, first.text
    assert provider.calls == ["555"]
    cached = client.get(f"/api/artists/{artist_id}/tidal")
    assert cached.status_code == 200
    assert provider.calls == ["555"]

    # Relinking while the cache is warm clears the extras cache.
    complete_download_link()
    relinked = client.get(f"/api/artists/{artist_id}/tidal")
    assert relinked.status_code == 200, relinked.text
    assert provider.calls == ["555", "555"]

    # Unlinking makes a warm cache return the same 400 as an unlinked account.
    unlinked = client.delete(
        "/api/tidal/download", headers=mutation_headers(csrf)
    )
    assert unlinked.status_code == 200
    missing = client.get(f"/api/artists/{artist_id}/tidal")
    assert missing.status_code == 400, missing.text
    assert missing.json() == {
        "detail": "TIDAL download account is not linked"
    }
    assert provider.calls == ["555", "555"]

    complete_download_link()
    linked_again = client.get(f"/api/artists/{artist_id}/tidal")
    assert linked_again.status_code == 200, linked_again.text
    assert provider.calls == ["555", "555", "555"]


def test_artist_tidal_coalesces_concurrent_cache_misses(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    _link_download(app)

    class SlowProvider(FakeSourceProvider):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.calls = 0
            self._lock = threading.Lock()

        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            with self._lock:
                self.calls += 1
            time.sleep(0.3)
            return super().artist_details(
                artist_tidal_id,
                top_tracks_limit=top_tracks_limit,
                include_bio=include_bio,
            )

    provider = SlowProvider(
        artist_details={
            "555": {
                "name": "Tidal Artist",
                "tidal_id": "555",
                "top_tracks": [],
            }
        }
    )
    app.state.tidal_source_provider = provider
    with app.state.session_factory() as db:
        artist = Artist(name="Tidal Artist", tidal_id="555", extra={})
        db.add(artist)
        db.commit()
        artist_id = artist.id

    workers = 4
    barrier = threading.Barrier(workers)
    statuses: list[int] = []
    errors: list[BaseException] = []

    def fetch() -> None:
        try:
            barrier.wait()
            response = client.get(f"/api/artists/{artist_id}/tidal")
            statuses.append(response.status_code)
        except BaseException as exc:  # pragma: no cover - test diagnostics
            errors.append(exc)

    threads = [threading.Thread(target=fetch) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert statuses == [200] * workers
    assert provider.calls == 1


def test_artist_tidal_key_lock_timeout_returns_503_and_prunes_locks(
    client: TestClient, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _admin_login(client)
    provider = FakeSourceProvider(
        artists=[{"id": "555", "name": "Tidal Artist"}],
        albums=[],
    )
    app.state.tidal_source_provider = provider
    with app.state.session_factory() as db:
        artist = Artist(name="Tidal Artist", tidal_id="555", extra={})
        db.add(artist)
        db.commit()
        artist_id = artist.id
    _link_download(app)

    cache = artists_api._TidalArtistCache()
    app.state.artist_tidal_cache = cache
    monkeypatch.setattr(artists_api, "TIDAL_KEY_LOCK_TIMEOUT_SECONDS", 0.05)
    entered = threading.Event()
    release = threading.Event()

    def hold_key_lock() -> None:
        with cache.key_lock("555"):
            entered.set()
            release.wait(5.0)

    holder = threading.Thread(target=hold_key_lock, daemon=True)
    holder.start()
    response: Any = None
    started = time.monotonic()
    try:
        assert entered.wait(2.0)
        response = client.get(f"/api/artists/{artist_id}/tidal")
    finally:
        release.set()
        holder.join(timeout=5.0)
    elapsed = time.monotonic() - started

    assert response is not None
    assert response.status_code == 503, response.text
    assert response.json() == {"detail": "TIDAL is busy, try again shortly"}
    assert response.headers["Retry-After"] == "5"
    assert elapsed < 2.0
    assert cache._key_locks == {}

    ok = client.get(f"/api/artists/{artist_id}/tidal")
    assert ok.status_code == 200, ok.text
    assert cache._key_locks == {}
