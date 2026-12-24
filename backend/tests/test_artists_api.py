from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import (
    bootstrap_login,
    complete_plex_callback,
    get_csrf,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from musicbuddy.api import artists as artists_api
from musicbuddy.core import settings_store
from musicbuddy.core.artwork import local_art_hash
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Album, Artist, Job, Link, Release, Track
from musicbuddy.jobs import monitor
from musicbuddy.providers.plex import PlexAccount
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


def _admin_headers(
    client: TestClient, app: Any, *, link_download: bool = True
) -> dict[str, str]:
    csrf = _admin_login(client)
    if link_download:
        _link_download(app)
    return mutation_headers(csrf)


def _create_artist(app: Any, **overrides: Any) -> int:
    values: dict[str, Any] = {
        "name": "Target",
        "tidal_id": None,
        "extra": {},
    }
    values.update(overrides)
    with app.state.session_factory() as db:
        artist = Artist(**values)
        db.add(artist)
        db.commit()
        return int(artist.id)


def _post_artist_tidal(
    client: TestClient,
    artist_id: int,
    tidal_id: str,
    headers: dict[str, str],
) -> Any:
    return client.post(
        f"/api/artists/{artist_id}/tidal",
        json={"tidal_id": tidal_id},
        headers=headers,
    )


class _TrackingSourceProvider(FakeSourceProvider):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.calls: list[tuple[str, int, bool]] = []
        self.close_calls = 0

    def artist_details(
        self,
        artist_tidal_id: str,
        *,
        top_tracks_limit: int = 5,
        include_bio: bool = False,
    ) -> dict[str, Any] | None:
        self.calls.append((artist_tidal_id, top_tracks_limit, include_bio))
        return super().artist_details(
            artist_tidal_id,
            top_tracks_limit=top_tracks_limit,
            include_bio=include_bio,
        )

    def close(self) -> None:
        self.close_calls += 1


class _FixedDetailsProvider(_TrackingSourceProvider):
    def __init__(self, details: Any) -> None:
        super().__init__(artists=[], artist_details={})
        self.details = details

    def artist_details(
        self,
        artist_tidal_id: str,
        *,
        top_tracks_limit: int = 5,
        include_bio: bool = False,
    ) -> Any:
        self.calls.append((artist_tidal_id, top_tracks_limit, include_bio))
        return self.details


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
    assert response.headers["cache-control"] == "no-store"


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


@pytest.mark.parametrize("monitored", [False, True])
def test_post_artist_tidal_links_exact_target_and_preserves_fields(
    client: TestClient, app: Any, monitored: bool
) -> None:
    headers = _admin_headers(client, app)
    with app.state.session_factory() as db:
        target = Artist(
            name="Twin Name",
            tidal_id=None,
            mbid="mbid-target",
            monitored=monitored,
            policy="future",
            release_types=["single"],
            owner_id=77,
            extra={
                "note": "keep",
                "monitored_at": "2026-01-02T03:04:05+00:00",
            },
        )
        duplicate = Artist(
            name="Twin Name",
            tidal_id=None,
            mbid="mbid-duplicate",
            extra={},
        )
        existing_job = Job(kind="existing", status="done", payload={}, extra={})
        db.add_all([target, duplicate, existing_job])
        db.flush()
        album = Album(
            artist_id=target.id,
            title="Target Album",
            kind="album",
            status="owned",
            extra={"quality": "lossless"},
        )
        db.add(album)
        db.flush()
        db.add(
            Track(
                album_id=album.id,
                title="Target Track",
                path="/library/target/01.flac",
                confidence=1.0,
                extra={},
            )
        )
        db.commit()
        target_id = int(target.id)
        duplicate_id = int(duplicate.id)
        album_id = int(album.id)
        existing_job_id = int(existing_job.id)

    provider = _TrackingSourceProvider(
        artist_details={
            "9001": {"name": "Canonical TIDAL Name", "tidal_id": "9001"}
        }
    )
    app.state.tidal_source_provider = provider

    response = _post_artist_tidal(client, target_id, "9001", headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"id": target_id, "tidal_id": "9001"}
    assert provider.calls == [("9001", 0, False)]
    assert provider.close_calls == 1

    with app.state.session_factory() as db:
        linked = db.get(Artist, target_id)
        assert linked is not None
        assert linked.tidal_id == "9001"
        assert linked.name == "Twin Name"
        assert linked.mbid == "mbid-target"
        assert bool(linked.monitored) is monitored
        assert linked.policy == "future"
        assert linked.release_types == ["single"]
        assert linked.owner_id == 77
        assert linked.extra == {
            "note": "keep",
            "monitored_at": "2026-01-02T03:04:05+00:00",
        }
        duplicate_row = db.get(Artist, duplicate_id)
        assert duplicate_row is not None
        assert duplicate_row.tidal_id is None
        assert duplicate_row.name == "Twin Name"
        album_row = db.get(Album, album_id)
        assert album_row is not None
        assert album_row.artist_id == target_id
        assert album_row.status == "owned"
        assert album_row.extra == {"quality": "lossless"}
        tracks = db.scalars(select(Track)).all()
        assert len(tracks) == 1
        jobs = db.scalars(select(Job)).all()
        assert [(int(job.id), job.kind, job.status) for job in jobs] == [
            (existing_job_id, "existing", "done")
        ]

    before_calls = list(provider.calls)
    again = _post_artist_tidal(client, target_id, "9001", headers)
    assert again.status_code == 200, again.text
    assert again.json() == {"id": target_id, "tidal_id": "9001"}
    assert provider.calls == before_calls
    assert provider.close_calls == 1

    details = client.get(f"/api/artists/{target_id}/tidal")
    assert details.status_code == 200, details.text
    assert details.headers["cache-control"] == "private, max-age=300"
    assert details.json()["linked"] is True
    assert provider.calls[-1] == ("9001", 10, True)


def test_post_artist_tidal_idempotent_and_conflicts_before_network(
    client: TestClient, app: Any
) -> None:
    headers = _admin_headers(client, app, link_download=False)
    provider = _TrackingSourceProvider(
        artist_details={"777": {"name": "Never Used", "tidal_id": "777"}}
    )
    app.state.tidal_source_provider = provider
    same_id = _create_artist(
        app,
        name="Same",
        tidal_id="444",
        mbid="mbid-same",
        monitored=True,
        policy="albums",
        release_types=["album"],
        extra={"keep": True},
    )
    different_id = _create_artist(app, name="Different", tidal_id="555")
    unlinked_id = _create_artist(app, name="Unlinked")
    holder_id = _create_artist(app, name="Holder", tidal_id="666")

    same_response = _post_artist_tidal(client, same_id, "444", headers)
    assert same_response.status_code == 200, same_response.text
    assert same_response.json() == {"id": same_id, "tidal_id": "444"}

    different_response = _post_artist_tidal(
        client, different_id, "777", headers
    )
    assert different_response.status_code == 409
    assert different_response.json() == {
        "detail": "This library artist is already linked to a different TIDAL artist."
    }

    holder_response = _post_artist_tidal(client, unlinked_id, "666", headers)
    assert holder_response.status_code == 409
    assert holder_response.json() == {
        "detail": "This TIDAL artist is already linked to another library artist."
    }
    assert provider.calls == []
    assert provider.close_calls == 0
    with app.state.session_factory() as db:
        same_row = db.get(Artist, same_id)
        assert same_row is not None
        assert same_row.tidal_id == "444"
        assert same_row.name == "Same"
        assert same_row.mbid == "mbid-same"
        assert same_row.monitored is True
        assert same_row.policy == "albums"
        assert same_row.release_types == ["album"]
        assert same_row.extra == {"keep": True}
        different_row = db.get(Artist, different_id)
        assert different_row is not None
        assert different_row.tidal_id == "555"
        unlinked_row = db.get(Artist, unlinked_id)
        assert unlinked_row is not None
        assert unlinked_row.tidal_id is None
        holder_row = db.get(Artist, holder_id)
        assert holder_row is not None
        assert holder_row.tidal_id == "666"
        assert db.scalars(select(Job)).all() == []


def test_post_artist_tidal_validation_auth_and_errors(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    unauth = TestClient(app)
    unauth_csrf = get_csrf(unauth)
    artist_id = _create_artist(app, name="Validate")

    unauth_response = _post_artist_tidal(
        unauth, artist_id, "123", mutation_headers(unauth_csrf)
    )
    assert unauth_response.status_code == 401

    headers = _admin_headers(client, app, link_download=False)
    csrf = headers["X-CSRF-Token"]
    no_csrf = client.post(
        f"/api/artists/{artist_id}/tidal",
        json={"tidal_id": "123"},
    )
    assert no_csrf.status_code == 403
    assert no_csrf.json() == {"detail": "Invalid CSRF token"}
    bad_origin = client.post(
        f"/api/artists/{artist_id}/tidal",
        json={"tidal_id": "123"},
        headers={"X-CSRF-Token": csrf, "Origin": "http://evil.example"},
    )
    assert bad_origin.status_code == 403
    assert bad_origin.json() == {"detail": "Origin mismatch"}

    provider = _TrackingSourceProvider(artists=[], artist_details={})
    app.state.tidal_source_provider = provider
    invalid_bodies: list[dict[str, Any]] = [
        {},
        {"tidal_id": ""},
        {"tidal_id": "0"},
        {"tidal_id": "007"},
        {"tidal_id": "-1"},
        {"tidal_id": "12a"},
        {"tidal_id": " 123 "},
        {"tidal_id": "123", "extra": True},
        {"tidal_id": "1" * 33},
    ]
    for body in invalid_bodies:
        invalid = client.post(
            f"/api/artists/{artist_id}/tidal", json=body, headers=headers
        )
        assert invalid.status_code == 422, (body, invalid.text)
    missing_link = _post_artist_tidal(client, artist_id, "123", headers)
    assert missing_link.status_code == 400, missing_link.text
    assert provider.calls == []

    missing_local = _post_artist_tidal(client, 999999, "123", headers)
    assert missing_local.status_code == 404
    assert missing_local.json() == {"detail": "Artist not found"}

    member_client, member_csrf, _member_id = _member_login(app, fake_provider)
    member = _post_artist_tidal(
        member_client, artist_id, "123", mutation_headers(member_csrf)
    )
    assert member.status_code == 403
    assert member.json() == {"detail": "Admin required"}
    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        assert row.tidal_id is None


def test_post_artist_tidal_requires_shared_download_account(
    client: TestClient, app: Any
) -> None:
    headers = _admin_headers(client, app, link_download=False)
    provider = _TrackingSourceProvider(
        artist_details={"123": {"name": "Linked", "tidal_id": "123"}}
    )
    app.state.tidal_source_provider = provider
    artist_id = _create_artist(app, name="No Link")

    response = _post_artist_tidal(client, artist_id, "123", headers)
    assert response.status_code == 400, response.text
    assert response.json() == {
        "detail": "TIDAL download account is not linked"
    }
    assert provider.calls == []
    assert provider.close_calls == 0
    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        assert row.tidal_id is None


def test_post_artist_tidal_unknown_tidal_artist_is_404(
    client: TestClient, app: Any
) -> None:
    headers = _admin_headers(client, app)
    provider = _TrackingSourceProvider(artists=[], artist_details={})
    app.state.tidal_source_provider = provider
    artist_id = _create_artist(app, name="Missing TIDAL")

    response = _post_artist_tidal(client, artist_id, "12345", headers)
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "TIDAL artist not found"}
    assert provider.calls == [("12345", 0, False)]
    assert provider.close_calls == 1
    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        assert row.tidal_id is None


@pytest.mark.parametrize(
    "details",
    [
        "not-a-mapping",
        {},
        {"name": None},
        {"name": ""},
        {"name": "   "},
        {"name": 123},
        {"name": "Name", "tidal_id": None},
        {"name": "Name", "tidal_id": "999"},
        {"name": "Name", "tidal_id": 123},
    ],
)
def test_post_artist_tidal_malformed_details_return_502(
    client: TestClient, app: Any, details: Any
) -> None:
    headers = _admin_headers(client, app)
    provider = _FixedDetailsProvider(details)
    app.state.tidal_source_provider = provider
    artist_id = _create_artist(app, name="Malformed")

    response = _post_artist_tidal(client, artist_id, "123", headers)
    assert response.status_code == 502, response.text
    assert response.json() == {"detail": "TIDAL is unavailable"}
    assert provider.calls == [("123", 0, False)]
    assert provider.close_calls == 1
    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        assert row.tidal_id is None


def test_post_artist_tidal_provider_busy_and_error_mapping(
    client: TestClient, app: Any
) -> None:
    headers = _admin_headers(client, app)
    artist_id = _create_artist(app, name="Busy")

    class BlockedProvider(_TrackingSourceProvider):
        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            self.calls.append((artist_tidal_id, top_tracks_limit, include_bio))
            raise ProviderBlocked("tidal", utcnow() + timedelta(minutes=5))

    blocked_provider = BlockedProvider(artists=[], artist_details={})
    app.state.tidal_source_provider = blocked_provider
    blocked = _post_artist_tidal(client, artist_id, "123", headers)
    assert blocked.status_code == 503, blocked.text
    assert "paused until" in blocked.json()["detail"]
    assert int(blocked.headers["Retry-After"]) >= 0
    assert blocked_provider.calls == [("123", 0, False)]
    assert blocked_provider.close_calls == 1

    class BrokenProvider(_TrackingSourceProvider):
        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            self.calls.append((artist_tidal_id, top_tracks_limit, include_bio))
            raise TidalProviderError("boom")

    broken_provider = BrokenProvider(artists=[], artist_details={})
    app.state.tidal_source_provider = broken_provider
    failed = _post_artist_tidal(client, artist_id, "123", headers)
    assert failed.status_code == 502, failed.text
    assert failed.json() == {"detail": "TIDAL is unavailable"}
    assert broken_provider.calls == [("123", 0, False)]
    assert broken_provider.close_calls == 1
    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        assert row.tidal_id is None


@pytest.mark.parametrize("race", ["target_changed", "other_linked", "target_deleted"])
def test_post_artist_tidal_rechecks_after_provider_call(
    client: TestClient, app: Any, race: str
) -> None:
    headers = _admin_headers(client, app)
    target_id = _create_artist(app, name="Racy Target")
    other_id = _create_artist(app, name="Racy Other")

    class RaceProvider(_TrackingSourceProvider):
        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            self.calls.append((artist_tidal_id, top_tracks_limit, include_bio))
            with app.state.session_factory() as race_db:
                if race == "target_changed":
                    row = race_db.get(Artist, target_id)
                    assert row is not None
                    row.tidal_id = "777"
                elif race == "other_linked":
                    row = race_db.get(Artist, other_id)
                    assert row is not None
                    row.tidal_id = artist_tidal_id
                else:
                    row = race_db.get(Artist, target_id)
                    assert row is not None
                    race_db.delete(row)
                race_db.commit()
            return {"name": "Racy TIDAL Name", "tidal_id": artist_tidal_id}

    provider = RaceProvider(artists=[], artist_details={})
    app.state.tidal_source_provider = provider
    response = _post_artist_tidal(client, target_id, "888", headers)
    assert provider.calls == [("888", 0, False)]
    assert provider.close_calls == 1
    if race == "target_changed":
        assert response.status_code == 409, response.text
        assert response.json() == {
            "detail": "This library artist is already linked to a different TIDAL artist."
        }
    elif race == "other_linked":
        assert response.status_code == 409, response.text
        assert response.json() == {
            "detail": "This TIDAL artist is already linked to another library artist."
        }
    else:
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "Artist not found"}

    with app.state.session_factory() as db:
        target_row = db.get(Artist, target_id)
        other_row = db.get(Artist, other_id)
        assert other_row is not None
        if race == "target_changed":
            assert target_row is not None
            assert target_row.tidal_id == "777"
            assert other_row.tidal_id is None
        elif race == "other_linked":
            assert target_row is not None
            assert target_row.tidal_id is None
            assert other_row.tidal_id == "888"
        else:
            assert target_row is None
            assert other_row.tidal_id is None


def test_post_artist_tidal_unique_race_maps_to_409(
    client: TestClient, app: Any
) -> None:
    headers = _admin_headers(client, app)
    artist_id = _create_artist(
        app,
        name="Race Target",
        mbid="mbid-race",
        monitored=True,
        policy="albums",
        release_types=["album"],
        extra={"keep": True},
    )
    provider = _TrackingSourceProvider(
        artist_details={"888": {"name": "Race TIDAL", "tidal_id": "888"}}
    )
    app.state.tidal_source_provider = provider
    fired = False

    def inject_holder(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        nonlocal fired
        if fired:
            return
        if "UPDATE artists" in statement and "tidal_id" in statement:
            fired = True
            with app.state.session_factory() as other_db:
                other_db.add(
                    Artist(name="Race Holder", tidal_id="888", extra={})
                )
                other_db.commit()

    event.listen(app.state.engine, "before_cursor_execute", inject_holder)
    try:
        response = _post_artist_tidal(client, artist_id, "888", headers)
    finally:
        event.remove(app.state.engine, "before_cursor_execute", inject_holder)

    assert fired is True
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "This TIDAL artist is already linked to another library artist."
    }
    with app.state.session_factory() as db:
        target = db.get(Artist, artist_id)
        assert target is not None
        assert target.tidal_id is None
        assert target.name == "Race Target"
        assert target.mbid == "mbid-race"
        assert target.monitored is True
        assert target.policy == "albums"
        assert target.release_types == ["album"]
        assert target.extra == {"keep": True}
        holder = db.scalar(select(Artist).where(Artist.tidal_id == "888"))
        assert holder is not None
        assert holder.name == "Race Holder"
        assert len(db.scalars(select(Artist)).all()) == 2
        assert db.scalars(select(Job)).all() == []


def test_post_artist_tidal_unique_violation_detection_requires_expected_constraint(
) -> None:
    def error(sqlstate: str, constraint_name: str | None) -> IntegrityError:
        return IntegrityError(
            "statement",
            {},
            SimpleNamespace(
                sqlstate=sqlstate,
                diag=SimpleNamespace(constraint_name=constraint_name),
            ),
        )

    assert artists_api._is_artist_tidal_unique_violation(
        error("23505", "uq_artists_tidal_id")
    )
    assert not artists_api._is_artist_tidal_unique_violation(
        error("23505", "uq_other")
    )
    assert not artists_api._is_artist_tidal_unique_violation(
        error("23514", "uq_artists_tidal_id")
    )


def test_post_artist_tidal_unrelated_integrity_error_is_not_masked(
    app: Any,
) -> None:
    error_client = TestClient(app, raise_server_exceptions=False)
    headers = _admin_headers(error_client, app)
    artist_id = _create_artist(
        app,
        name="Check Target",
        mbid="mbid-check",
        policy="albums",
        release_types=["album"],
        extra={"keep": True},
    )
    provider = _TrackingSourceProvider(
        artist_details={"999": {"name": "Check TIDAL", "tidal_id": "999"}}
    )
    app.state.tidal_source_provider = provider

    def corrupt_policy(session: Any, _flush_context: Any, _instances: Any) -> None:
        for obj in session.dirty:
            if isinstance(obj, Artist) and obj.tidal_id == "999":
                obj.policy = "invalid"

    event.listen(Session, "before_flush", corrupt_policy)
    try:
        response = _post_artist_tidal(error_client, artist_id, "999", headers)
    finally:
        event.remove(Session, "before_flush", corrupt_policy)

    assert response.status_code == 500
    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        assert row.tidal_id is None
        assert row.name == "Check Target"
        assert row.mbid == "mbid-check"
        assert row.policy == "albums"
        assert row.release_types == ["album"]
        assert row.extra == {"keep": True}
        assert db.scalars(select(Job)).all() == []


def test_post_artist_tidal_lock_timeout_returns_503(
    client: TestClient, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = _admin_headers(client, app)
    artist_id = _create_artist(app, name="Locked")
    provider = _TrackingSourceProvider(
        artist_details={"4321": {"name": "Locked", "tidal_id": "4321"}}
    )
    app.state.tidal_source_provider = provider
    monkeypatch.setattr(artists_api, "TIDAL_LINK_LOCK_TIMEOUT_SECONDS", 0.1)
    key = monitor.artist_lock_key(artist_id)
    with app.state.engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
        try:
            started = time.monotonic()
            response = _post_artist_tidal(client, artist_id, "4321", headers)
            elapsed = time.monotonic() - started
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            holder.commit()

    assert response.status_code == 503, response.text
    assert response.json() == {"detail": "TIDAL is busy, try again shortly"}
    assert response.headers["Retry-After"] == "5"
    assert elapsed < 2.0
    assert provider.calls == [("4321", 0, False)]
    assert provider.close_calls == 1
    with app.state.session_factory() as db:
        row = db.get(Artist, artist_id)
        assert row is not None
        assert row.tidal_id is None
