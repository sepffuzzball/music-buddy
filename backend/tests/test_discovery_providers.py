"""Offline tests for discovery provider adapters and provider factory."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from tidalapi.exceptions import ObjectNotFound, TooManyRequests

from musicbuddy.cli import SecretRedactingFilter
from musicbuddy.core import settings_store
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import DiscoverySettings
from musicbuddy.db.discovery import SimilarCache
from musicbuddy.db.music import Link
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.discovery import providers as discovery_providers
from musicbuddy.discovery.fake import (
    FakeCatalog,
    FakeEnricher,
    FakeFavorites,
    FakeSimilarSource,
)
from musicbuddy.discovery.providers import (
    CachedSimilarSource,
    CombinedArtistEnricher,
    similar_cache,
)
from musicbuddy.discovery.sources import SeedArtist, SimilarArtist
from musicbuddy.providers import tidal as tidal_provider_module
from musicbuddy.providers.lastfm import LastfmClient
from musicbuddy.providers.listenbrainz import (
    ListenBrainzProviderError,
    ListenBrainzSimilarClient,
)
from musicbuddy.providers.musicbrainz import MusicBrainzClient
from musicbuddy.providers.tidal import (
    FakeSourceProvider,
    TidalFavoritesSource,
    TidalSourceProvider,
    decode_tokens,
    encode_tokens,
    personal_link_key,
)
from musicbuddy.providers.tidal.matching import ArtistNameMatch

FIXTURES = Path(__file__).parent / "fixtures" / "discovery"


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _seed(
    *,
    name: str = "Seed Artist",
    mbid: str | None = "seed-mbid",
    tidal_id: str | None = None,
) -> SeedArtist:
    return SeedArtist(
        key=f"mbid:{mbid}" if mbid else f"name:{name.lower()}",
        name=name,
        mbid=mbid,
        tidal_id=tidal_id,
        weight=1.0,
        plays=10,
    )


def test_listenbrainz_similar_parses_normalizes_and_sends_token() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_fixture("listenbrainz_similar.json"))

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        source = ListenBrainzSimilarClient(
            base_url="https://labs.example.test",
            algorithm="algo-test",
            token="secret-token",
            client=http_client,
        )
        rows = source.similar(_seed(mbid="seed-mbid"))
        assert rows == [
            SimilarArtist(
                name="Similar One",
                mbid="11111111-1111-1111-1111-111111111111",
                tidal_id=None,
                similarity=1.0,
                source="listenbrainz",
            ),
            SimilarArtist(
                name="Similar Two",
                mbid="22222222-2222-2222-2222-222222222222",
                tidal_id=None,
                similarity=0.5,
                source="listenbrainz",
            ),
        ]
        assert len(requests) == 1
        request = requests[0]
        assert request.url.path == "/similar-artists/json"
        assert request.url.params["artist_mbids"] == "seed-mbid"
        assert request.url.params["algorithm"] == "algo-test"
        assert request.headers["Authorization"] == "Token secret-token"

        # Seeds without an MBID skip the request.
        assert source.similar(_seed(mbid=None, name="No MBID")) == []
        assert len(requests) == 1
    finally:
        http_client.close()


def test_listenbrainz_similar_parses_wrapped_and_handles_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["artist_mbids"] == "missing":
            return httpx.Response(404, json={})
        return httpx.Response(
            200, json=_fixture("listenbrainz_similar_wrapped.json")
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        source = ListenBrainzSimilarClient(client=http_client)
        rows = source.similar(_seed(mbid="wrapped"))
        assert [row.name for row in rows] == ["Wrapped Artist", "Wrapped Other"]
        assert [row.similarity for row in rows] == [1.0, 0.5]
        assert source.similar(_seed(mbid="missing")) == []
    finally:
        http_client.close()


def test_listenbrainz_similar_429_raises_provider_blocked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "30"}, json={})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        source = ListenBrainzSimilarClient(client=http_client)
        with pytest.raises(ProviderBlocked) as exc:
            source.similar(_seed(mbid="seed-mbid"))
        assert exc.value.provider == "listenbrainz"
        assert exc.value.until > utcnow()
    finally:
        http_client.close()


def test_lastfm_artist_methods_parse_fixtures_and_are_unsigned() -> None:
    requests: list[httpx.Request] = []
    payloads = {
        "artist.getSimilar": _fixture("lastfm_similar.json"),
        "artist.getTopTags": _fixture("lastfm_top_tags.json"),
        "artist.getInfo": _fixture("lastfm_info.json"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        method = request.url.params.get("method", "")
        return httpx.Response(200, json=payloads[method])

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        client = LastfmClient(
            api_key="api-key", api_secret="api-secret", client=http_client
        )
        similar = client.similar_artists(mbid="seed-mbid", limit=5)
        assert similar == [
            {
                "name": "Fake Similar One",
                "mbid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "match": 0.95,
            },
            {"name": "Fake Similar Two", "mbid": None, "match": 0.5},
        ]
        similar_by_name = client.similar_artists(name="Seed Artist", limit=5)
        assert len(similar_by_name) == 2

        tags = client.top_tags("Fake Similar One")
        assert tags == ["dream pop", "indie", "ambient"]
        listeners = client.artist_listeners(mbid="seed-mbid")
        assert listeners == 12345
        assert client.artist_listeners(name="Fake Similar One") == 12345

        assert len(requests) == 5
        for request in requests:
            assert request.url.path == "/2.0/"
            assert request.url.params["format"] == "json"
            assert request.url.params["api_key"] == "api-key"
            assert "api_sig" not in request.url.params
        by_mbid = requests[0]
        assert by_mbid.url.params["method"] == "artist.getSimilar"
        assert by_mbid.url.params["mbid"] == "seed-mbid"
        assert by_mbid.url.params["limit"] == "5"
        by_name = requests[1]
        assert by_name.url.params["artist"] == "Seed Artist"
        assert by_name.url.params["autocorrect"] == "1"
        assert requests[2].url.params["method"] == "artist.getTopTags"
        assert requests[3].url.params["method"] == "artist.getInfo"
        assert requests[3].url.params["mbid"] == "seed-mbid"
    finally:
        http_client.close()


def test_lastfm_error_6_is_no_result() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200, json={"error": 6, "message": "Invalid parameters"}
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        client = LastfmClient(
            api_key="api-key", api_secret="api-secret", client=http_client
        )
        assert client.similar_artists(name="Missing") == []
        assert client.top_tags("Missing") == []
        assert client.artist_listeners(name="Missing") is None
        assert calls == 3
    finally:
        http_client.close()


class _FakeTidalSimilarArtist:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def get_similar(self) -> list[Any]:
        return list(self._rows)


class _FakeTidalAlbum:
    def __init__(
        self,
        album_id: str,
        title: str,
        popularity: Any,
        release_date: Any = None,
        *,
        kind: str | None = None,
    ) -> None:
        self.id = album_id
        self.name = title
        self.popularity = popularity
        self.release_date = release_date
        self.type = kind


class _FakeTidalArtist:
    def __init__(
        self,
        artist_id: str,
        name: str,
        *,
        similar: list[Any] | None = None,
        albums: list[Any] | None = None,
        image: Any = "https://resources.tidal.com/images/fake/480x480.jpg",
        tracks: list[Any] | None = None,
        mbid: str | None = None,
    ) -> None:
        self.id = artist_id
        self.name = name
        self.mbid = mbid
        self._similar = similar or []
        self._albums = albums or []
        self._image = image
        self._tracks = tracks or []
        self.album_offsets: list[int] = []

    def get_similar(self) -> list[Any]:
        if isinstance(self._similar, Exception):
            raise self._similar
        return list(self._similar)

    def get_albums(self, limit: int | None = None, offset: int = 0) -> list[Any]:
        self.album_offsets.append(offset)
        if isinstance(self._albums, Exception):
            raise self._albums
        if limit is None:
            return list(self._albums)
        return list(self._albums[offset : offset + limit])

    def get_top_tracks(self, limit: int | None = None) -> list[Any]:
        del limit
        if isinstance(self._tracks, Exception):
            raise self._tracks
        return list(self._tracks)

    def image(self, dimensions: int) -> Any:
        if isinstance(self._image, Exception):
            raise self._image
        return self._image if dimensions == 480 else None


class _FakeTidalSession:
    def __init__(
        self,
        artist: Any = None,
        search_result: Any = None,
        *,
        artist_error: Exception | None = None,
        search_error: Exception | None = None,
    ) -> None:
        self._artist = artist
        self._search_result = search_result
        self._artist_error = artist_error
        self._search_error = search_error
        self.search_calls: list[str] = []

    def artist(self, artist_id: str) -> Any:
        if self._artist_error is not None:
            raise self._artist_error
        assert artist_id == self._artist.id
        return self._artist

    def search(
        self, query: str, models: Any = None, limit: int = 50, offset: int = 0
    ) -> Any:
        del models, limit, offset
        self.search_calls.append(query)
        if self._search_error is not None:
            raise self._search_error
        return self._search_result


def test_tidal_similar_rank_similarity_and_limit() -> None:
    rows = [
        SimpleNamespace(id="s1", name="Similar One", mbid=None),
        SimpleNamespace(id="s2", name="Similar Two", mbid=None),
        SimpleNamespace(id="s3", name="Similar Three", mbid=None),
        SimpleNamespace(id="s4", name="Similar Four", mbid=None),
    ]
    artist = _FakeTidalArtist("seed-id", "Seed", similar=rows)
    provider = TidalSourceProvider(_FakeTidalSession(artist=artist))
    result = provider.similar_artists("seed-id", limit=10)
    assert [row["similarity"] for row in result] == pytest.approx(
        [1.0, 1.0 - 0.8 / 3, 1.0 - 1.6 / 3, 0.2]
    )
    assert [row["tidal_id"] for row in result] == ["s1", "s2", "s3", "s4"]
    assert result[0]["name"] == "Similar One"

    limited = provider.similar_artists("seed-id", limit=2)
    assert [row["tidal_id"] for row in limited] == ["s1", "s2"]
    assert [row["similarity"] for row in limited] == pytest.approx(
        [1.0, 1.0 - 0.8 / 3]
    )


def test_tidal_object_not_found_returns_empty_or_none() -> None:
    provider = TidalSourceProvider(
        _FakeTidalSession(artist_error=ObjectNotFound("missing"))
    )
    assert provider.similar_artists("missing") == []
    assert provider.artist_details("missing") is None
    assert provider.top_album("missing") is None
    assert provider.resolve_artist("Missing", None) is None


def test_tidal_too_many_requests_raises_provider_blocked() -> None:
    artist = _FakeTidalArtist(
        "seed-id",
        "Seed",
        similar=TooManyRequests("limited", retry_after=30),
    )
    provider = TidalSourceProvider(_FakeTidalSession(artist=artist))
    with pytest.raises(ProviderBlocked) as exc:
        provider.similar_artists("seed-id")
    assert exc.value.provider == "tidal"
    assert exc.value.until > utcnow()


def test_tidal_artist_details_handles_missing_image_and_tracks() -> None:
    tracks = [
        SimpleNamespace(id="t1", name="Track One"),
        SimpleNamespace(id="t2", name="Track Two"),
    ]
    artist = _FakeTidalArtist(
        "artist-1",
        "Artist One",
        image=ValueError("No image available"),
        tracks=tracks,
    )
    provider = TidalSourceProvider(_FakeTidalSession(artist=artist))
    details = provider.artist_details("artist-1")
    assert details is not None
    assert details["name"] == "Artist One"
    assert details["tidal_id"] == "artist-1"
    assert details["image"] is None
    assert details["tidal_url"] == "https://tidal.com/browse/artist/artist-1"
    assert details["top_tracks"] == [
        {
            "id": "t1",
            "name": "Track One",
            "title": "Track One",
            "url": "https://tidal.com/browse/track/t1",
        },
        {
            "id": "t2",
            "name": "Track Two",
            "title": "Track Two",
            "url": "https://tidal.com/browse/track/t2",
        },
    ]
    assert len(details["top_tracks"]) <= 5


def test_tidal_top_album_picks_popular_and_tie_breaks_by_newest() -> None:
    albums = [
        _FakeTidalAlbum("a1", "Old Popular", 90, "2020-01-01"),
        _FakeTidalAlbum("a2", "New Popular", 90, "2023-05-01"),
        _FakeTidalAlbum("a3", "No Popularity", None, "2025-01-01"),
        _FakeTidalAlbum("a4", "Unknown Popularity", -1, "2025-01-01"),
        _FakeTidalAlbum("a5", "Lower", 50, "2025-01-01"),
    ]
    artist = _FakeTidalArtist("artist-1", "Artist One", albums=albums)
    provider = TidalSourceProvider(_FakeTidalSession(artist=artist))
    assert provider.top_album("artist-1") == {
        "tidal_id": "a2",
        "title": "New Popular",
        "popularity": 90,
    }

    no_valid = _FakeTidalArtist(
        "artist-2",
        "Artist Two",
        albums=[_FakeTidalAlbum("a6", "None", None)],
    )
    provider = TidalSourceProvider(_FakeTidalSession(artist=no_valid))
    assert provider.top_album("artist-2") is None


def test_tidal_top_album_pages_all_albums_and_filters_non_albums() -> None:
    albums = [
        _FakeTidalAlbum(
            f"old-{index}", f"Old {index}", 10, "2020-01-01", kind="ALBUM"
        )
        for index in range(100)
    ]
    albums.extend(
        [
            _FakeTidalAlbum("loud-ep", "Loud EP", 100, "2025-01-01", kind="EP"),
            _FakeTidalAlbum(
                "loud-comp", "Loud Comp", 99, "2025-01-01", kind="COMPILATION"
            ),
            _FakeTidalAlbum(
                "page-two", "Page Two Winner", 95, "2024-06-01", kind="ALBUM"
            ),
        ]
    )
    artist = _FakeTidalArtist("artist-pages", "Artist Pages", albums=albums)
    provider = TidalSourceProvider(_FakeTidalSession(artist=artist))
    page_callbacks: list[int] = []
    assert provider.top_album(
        "artist-pages", on_page=lambda: page_callbacks.append(1)
    ) == {
        "tidal_id": "page-two",
        "title": "Page Two Winner",
        "popularity": 95,
    }
    assert 100 in artist.album_offsets
    assert len(page_callbacks) == len(artist.album_offsets)


def test_tidal_resolve_artist_prefers_mbid_and_requires_exact_name() -> None:
    exact = SimpleNamespace(id="2", name="Seed  Artist", mbid=None)
    verified = SimpleNamespace(id="3", name="Different Label", mbid="MB-1")
    session = _FakeTidalSession(
        search_result={"artists": [SimpleNamespace(id="1", name="Other"), verified, exact]}
    )
    provider = TidalSourceProvider(session)
    assert provider.resolve_artist("Seed Artist", "mb-1") == "3"
    assert provider.resolve_artist("Seed Artist", None) is None

    top_match_session = _FakeTidalSession(
        search_result={"artists": [SimpleNamespace(id="2", name="Seed  Artist")]}
    )
    assert (
        TidalSourceProvider(top_match_session).resolve_artist("Seed Artist", None)
        == "2"
    )


def test_tidal_resolve_artist_name_fallback_rejects_duplicate_and_truncated_names() -> None:
    duplicate_provider = TidalSourceProvider(
        _FakeTidalSession(
            search_result={
                "artists": [
                    SimpleNamespace(id="2", name="Seed Artist"),
                    SimpleNamespace(id="4", name="Seed  Artist"),
                ]
            }
        )
    )
    assert duplicate_provider.resolve_artist("Seed Artist", None) is None
    assert duplicate_provider.match_artist_name(
        "Seed Artist", None
    ) == ArtistNameMatch(None, "ambiguous")

    later_unique = TidalSourceProvider(
        _FakeTidalSession(
            search_result={
                "artists": [
                    SimpleNamespace(id="1", name="Other"),
                    SimpleNamespace(id="2", name="Seed Artist"),
                ]
            }
        )
    )
    assert later_unique.resolve_artist("Seed Artist", None) is None
    assert later_unique.match_artist_name("Seed Artist", None) == ArtistNameMatch(
        "2", "matched"
    )

    rows = [
        SimpleNamespace(id=str(index + 1), name=f"Other {index}")
        for index in range(299)
    ]
    rows.append(SimpleNamespace(id="900", name="Seed Artist"))
    truncated_provider = TidalSourceProvider(
        _FakeTidalSession(search_result={"artists": rows})
    )
    assert truncated_provider.resolve_artist("Seed Artist", None) is None
    assert truncated_provider.match_artist_name(
        "Seed Artist", None
    ) == ArtistNameMatch(None, "incomplete")


class _FakeFavoritesApi:
    def __init__(self, pages: dict[int, list[Any]]) -> None:
        self._pages = pages
        self.calls: list[tuple[int, int]] = []

    def artists(self, limit: int = 50, offset: int = 0) -> list[Any]:
        self.calls.append((limit, offset))
        return list(self._pages.get(offset, []))


class _FakePersonalSession:
    def __init__(
        self, pages: dict[int, list[Any]], *, refresh_during_load: bool = False
    ) -> None:
        self.favorites_api = _FakeFavoritesApi(pages)
        self.user = SimpleNamespace(favorites=self.favorites_api)
        self.loaded: dict[str, Any] | None = None
        self.refresh_during_load = refresh_during_load
        self.token_type = "Bearer"
        self.access_token = ""
        self.refresh_token: str | None = None
        self.expiry_time: Any = None
        self.is_pkce = True
        self.session_id: str | None = None
        self.country_code: str | None = None
        self.token_refresh_calls = 0

    def load_oauth_session(
        self,
        token_type: str,
        access_token: str,
        refresh_token: str | None = None,
        expiry_time: Any = None,
        is_pkce: bool | None = False,
    ) -> bool:
        self.loaded = {
            "token_type": token_type,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expiry_time": expiry_time,
            "is_pkce": is_pkce,
        }
        self.token_type = token_type
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expiry_time = expiry_time
        self.is_pkce = bool(is_pkce)
        if self.refresh_during_load:
            assert self.refresh_token is not None
            self.token_refresh(self.refresh_token)
        return True

    def token_refresh(self, refresh_token: str) -> bool:
        self.token_refresh_calls += 1
        assert refresh_token == self.refresh_token
        self.access_token = "sdk-access"
        self.refresh_token = "sdk-refresh"
        self.expiry_time = (utcnow() + timedelta(hours=3)).isoformat()
        self.is_pkce = True
        return True


def test_tidal_favorites_pages_and_refreshes_expired_token(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory(
        tidal_client_id="client-id", tidal_client_secret="client-secret"
    )
    expired = {
        "token_type": "Bearer",
        "access_token": "old-access",
        "refresh_token": "old-refresh",
        "expiry_time": (utcnow() - timedelta(hours=1)).isoformat(),
        "is_pkce": True,
    }
    db.add(
        Link(
            key=personal_link_key(7),
            user_id=7,
            secret=encode_tokens(expired, settings),
            extra={"kind": "personal"},
        )
    )
    db.commit()

    refresh_calls: list[dict[str, Any]] = []

    def fake_refresh(
        _settings: Any, tokens: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        del kwargs
        refresh_calls.append(dict(tokens))
        return {
            "token_type": "Bearer",
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expiry_time": (utcnow() + timedelta(hours=2)).isoformat(),
            "is_pkce": True,
        }

    monkeypatch.setattr(
        tidal_provider_module, "refresh_personal_tokens", fake_refresh
    )
    acquired_hosts: list[str] = []

    def fake_acquire(_engine: Any, host: str, **kwargs: Any) -> None:
        del kwargs
        acquired_hosts.append(host)

    monkeypatch.setattr(tidal_provider_module.limiter, "acquire", fake_acquire)
    pages = {
        0: [
            SimpleNamespace(id="a1", name="First Favorite", mbid="fav-1"),
            SimpleNamespace(id="a2", name="Second Favorite", mbid=None),
        ],
        2: [SimpleNamespace(id="a3", name="Third Favorite", mbid=None)],
    }
    sessions: list[_FakePersonalSession] = []

    def factory() -> _FakePersonalSession:
        session = _FakePersonalSession(pages)
        sessions.append(session)
        return session

    source = TidalFavoritesSource(
        db, settings, session_factory=factory, page_size=2
    )
    page_callbacks: list[int] = []
    rows = source.favorites(7, on_page=lambda: page_callbacks.append(1))
    assert rows == [
        ("First Favorite", "fav-1", "a1"),
        ("Second Favorite", None, "a2"),
        ("Third Favorite", None, "a3"),
    ]
    assert len(refresh_calls) == 1
    assert sessions[0].loaded is not None
    assert sessions[0].loaded["access_token"] == "new-access"
    assert sessions[0].loaded["refresh_token"] == "new-refresh"
    assert sessions[0].loaded["is_pkce"] is True
    assert sessions[0].favorites_api.calls == [(2, 0), (2, 2)]
    assert page_callbacks == [1, 1]

    link = db.scalar(select(Link).where(Link.key == personal_link_key(7)))
    assert link is not None
    assert decode_tokens(link.secret, settings)["access_token"] == "new-access"
    assert acquired_hosts == [tidal_provider_module.limiter.TIDAL_API_HOST]
    assert source.favorites(99) == []


def test_tidal_personal_refresh_serializes_across_sessions(
    database_url: str,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(
        tidal_client_id="client-id", tidal_client_secret="client-secret"
    )
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    expired = {
        "token_type": "Bearer",
        "access_token": "old-access",
        "refresh_token": "old-refresh",
        "expiry_time": (utcnow() - timedelta(hours=1)).isoformat(),
        "is_pkce": True,
    }
    with factory() as setup:
        setup.add(
            Link(
                key=personal_link_key(8),
                user_id=8,
                secret=encode_tokens(expired, settings),
                extra={"kind": "personal"},
            )
        )
        setup.commit()

    refresh_calls: list[str] = []
    refresh_started = threading.Event()
    release_refresh = threading.Event()

    def fake_refresh(
        _settings: Any, tokens: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        del kwargs
        refresh_calls.append(str(tokens.get("refresh_token")))
        refresh_started.set()
        assert release_refresh.wait(timeout=5)
        return {
            "token_type": "Bearer",
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
            "expiry_time": (utcnow() + timedelta(hours=2)).isoformat(),
            "is_pkce": True,
        }

    monkeypatch.setattr(
        tidal_provider_module, "refresh_personal_tokens", fake_refresh
    )
    acquired_hosts: list[str] = []

    def fake_acquire(_engine: Any, host: str, **kwargs: Any) -> None:
        del kwargs
        acquired_hosts.append(host)

    monkeypatch.setattr(tidal_provider_module.limiter, "acquire", fake_acquire)

    original_lock = tidal_provider_module._personal_link_lock
    lock_guard = threading.Lock()
    lock_attempts = 0
    second_attempted = threading.Event()

    @contextlib.contextmanager
    def observed_lock(engine_arg: Any, link_key: str) -> Iterator[Any]:
        nonlocal lock_attempts
        with lock_guard:
            lock_attempts += 1
            attempt = lock_attempts
        if attempt == 2:
            second_attempted.set()
        with original_lock(engine_arg, link_key) as conn:
            yield conn

    monkeypatch.setattr(
        tidal_provider_module, "_personal_link_lock", observed_lock
    )

    pages = {0: [SimpleNamespace(id="a1", name="Favorite", mbid=None)]}
    results: dict[int, list[Any]] = {}
    errors: list[BaseException] = []

    def run_favorites(label: int) -> None:
        try:
            with factory() as db:
                source = TidalFavoritesSource(
                    db,
                    settings,
                    session_factory=lambda: _FakePersonalSession(pages),
                    page_size=50,
                )
                results[label] = source.favorites(8)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    first = threading.Thread(target=run_favorites, args=(1,))
    second = threading.Thread(target=run_favorites, args=(2,))
    second_started = False
    try:
        first.start()
        assert refresh_started.wait(timeout=5)
        second.start()
        second_started = True
        assert second_attempted.wait(timeout=5)
        release_refresh.set()
        first.join(timeout=10)
        second.join(timeout=10)
    finally:
        release_refresh.set()
        if first.is_alive() or first.ident is not None:
            first.join(timeout=10)
        if second_started:
            second.join(timeout=10)
        engine.dispose()

    assert errors == []
    assert refresh_calls == ["old-refresh"]
    assert results[1] == [("Favorite", None, "a1")]
    assert results[2] == [("Favorite", None, "a1")]
    assert acquired_hosts == [tidal_provider_module.limiter.TIDAL_API_HOST]

    with factory() as verify:
        link = verify.scalar(
            select(Link).where(Link.key == personal_link_key(8))
        )
        assert link is not None
        stored = decode_tokens(link.secret, settings)
        assert stored["access_token"] == "rotated-access"
        assert stored["refresh_token"] == "rotated-refresh"
        assert link.extra.get("expires_at") == stored["expiry_time"]


def test_tidal_personal_sdk_refresh_is_persisted(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(
        tidal_client_id="client-id", tidal_client_secret="client-secret"
    )
    tokens = {
        "token_type": "Bearer",
        "access_token": "initial-access",
        "refresh_token": "initial-refresh",
        "expiry_time": (utcnow() + timedelta(hours=2)).isoformat(),
        "is_pkce": True,
    }
    db.add(
        Link(
            key=personal_link_key(12),
            user_id=12,
            secret=encode_tokens(tokens, settings),
            extra={"kind": "personal"},
        )
    )
    db.commit()
    upstream_calls: list[dict[str, Any]] = []

    def fake_refresh(
        _settings: Any, tokens_arg: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        del kwargs
        upstream_calls.append(dict(tokens_arg))
        return {
            "token_type": "Bearer",
            "access_token": "app-access",
            "refresh_token": "app-refresh",
            "expiry_time": (utcnow() + timedelta(hours=3)).isoformat(),
            "is_pkce": True,
        }

    monkeypatch.setattr(
        tidal_provider_module, "refresh_personal_tokens", fake_refresh
    )
    acquired_hosts: list[str] = []

    def fake_acquire(_engine: Any, host: str, **kwargs: Any) -> None:
        del kwargs
        acquired_hosts.append(host)

    monkeypatch.setattr(tidal_provider_module.limiter, "acquire", fake_acquire)
    pages = {0: [SimpleNamespace(id="a1", name="Favorite", mbid=None)]}
    sessions: list[_FakePersonalSession] = []

    def factory() -> _FakePersonalSession:
        session = _FakePersonalSession(pages, refresh_during_load=True)
        sessions.append(session)
        return session

    source = TidalFavoritesSource(db, settings, session_factory=factory)
    assert source.favorites(12) == [("Favorite", None, "a1")]
    assert len(upstream_calls) == 1
    assert upstream_calls[0]["refresh_token"] == "initial-refresh"
    assert len(sessions) == 1
    # The SDK's bundled PKCE token_refresh must not be used.
    assert sessions[0].token_refresh_calls == 0
    assert sessions[0].access_token == "app-access"
    assert sessions[0].refresh_token == "app-refresh"
    assert acquired_hosts == [tidal_provider_module.limiter.TIDAL_API_HOST]

    db.expire_all()
    link = db.scalar(select(Link).where(Link.key == personal_link_key(12)))
    assert link is not None
    stored = decode_tokens(link.secret, settings)
    assert stored["access_token"] == "app-access"
    assert stored["refresh_token"] == "app-refresh"
    assert link.extra.get("expires_at") == stored["expiry_time"]


def test_tidal_personal_refresh_does_not_recreate_deleted_link(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(
        tidal_client_id="client-id", tidal_client_secret="client-secret"
    )
    expired = {
        "token_type": "Bearer",
        "access_token": "old-access",
        "refresh_token": "old-refresh",
        "expiry_time": (utcnow() - timedelta(hours=1)).isoformat(),
        "is_pkce": True,
    }
    db.add(
        Link(
            key=personal_link_key(11),
            user_id=11,
            secret=encode_tokens(expired, settings),
            extra={"kind": "personal"},
        )
    )
    db.commit()
    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)

    def fake_refresh(
        _settings: Any, tokens: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        del tokens, kwargs
        with Session(engine) as other:
            other.execute(
                delete(Link).where(Link.key == personal_link_key(11))
            )
            other.commit()
        return {
            "token_type": "Bearer",
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
            "expiry_time": (utcnow() + timedelta(hours=2)).isoformat(),
            "is_pkce": True,
        }

    monkeypatch.setattr(
        tidal_provider_module, "refresh_personal_tokens", fake_refresh
    )
    sessions: list[_FakePersonalSession] = []

    def factory() -> _FakePersonalSession:
        session = _FakePersonalSession({})
        sessions.append(session)
        return session

    source = TidalFavoritesSource(db, settings, session_factory=factory)
    assert source.favorites(11) == []
    assert sessions == []
    assert (
        db.scalar(select(Link).where(Link.key == personal_link_key(11)))
        is None
    )


class _CountingSimilarSource:
    def __init__(self) -> None:
        self.name = "lastfm"
        self.calls = 0
        self.rows = [
            SimilarArtist(
                name="Cached Artist",
                mbid="cached-mbid",
                tidal_id=None,
                similarity=0.7,
                source="lastfm",
            )
        ]

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        del seed
        self.calls += 1
        return list(self.rows[:limit])


def test_similar_cache_hit_avoids_calls_and_expiry_refetches(db: Session) -> None:
    settings_store.update(db, {"discovery": DiscoverySettings(cache_days=7).model_dump()})
    source = _CountingSimilarSource()
    cached = similar_cache(db, source)
    assert isinstance(cached, CachedSimilarSource)
    seed = _seed(mbid="cache-seed")

    first = cached.similar(seed)
    second = cached.similar(seed)
    assert first == second
    assert source.calls == 1
    row = db.scalar(
        select(SimilarCache).where(
            SimilarCache.source == "lastfm",
            SimilarCache.seed_key == "mbid:cache-seed",
        )
    )
    assert row is not None

    row.fetched_at = utcnow() - timedelta(days=8)
    db.add(row)
    db.flush()
    third = cached.similar(seed)
    assert third == first
    assert source.calls == 2


def test_similar_cache_concurrent_cold_miss_upserts_without_poisoning(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as setup:
            settings_store.update(
                setup, {"discovery": DiscoverySettings(cache_days=7).model_dump()}
            )

        class RacingSource:
            name = "lastfm"

            def __init__(self) -> None:
                self.calls = 0

            def similar(
                self, seed: SeedArtist, limit: int = 50
            ) -> list[SimilarArtist]:
                del seed, limit
                self.calls += 1
                with factory() as other:
                    other.add(
                        SimilarCache(
                            source="lastfm",
                            seed_key="mbid:race-seed",
                            payload={
                                "items": [
                                    {
                                        "name": "Other Process",
                                        "mbid": None,
                                        "tidal_id": None,
                                        "similarity": 0.1,
                                        "source": "lastfm",
                                    }
                                ]
                            },
                            fetched_at=utcnow(),
                        )
                    )
                    other.commit()
                return [
                    SimilarArtist(
                        name="Fresh Winner",
                        mbid=None,
                        tidal_id=None,
                        similarity=0.9,
                        source="lastfm",
                    )
                ]

        source = RacingSource()
        with factory() as first:
            cached = similar_cache(first, source)
            rows = cached.similar(_seed(mbid="race-seed"))
            assert [row.name for row in rows] == ["Fresh Winner"]
            assert source.calls == 1
            first.commit()
            stored = first.scalar(
                select(SimilarCache).where(
                    SimilarCache.source == "lastfm",
                    SimilarCache.seed_key == "mbid:race-seed",
                )
            )
            assert stored is not None
            assert stored.payload["items"][0]["name"] == "Fresh Winner"

        with factory() as verify:
            all_rows = list(
                verify.scalars(
                    select(SimilarCache).where(
                        SimilarCache.source == "lastfm",
                        SimilarCache.seed_key == "mbid:race-seed",
                    )
                )
            )
            assert len(all_rows) == 1
            assert all_rows[0].payload["items"][0]["name"] == "Fresh Winner"
    finally:
        engine.dispose()


class _FakeTidalEnrichmentProvider:
    def __init__(self) -> None:
        self.resolve_calls: list[tuple[str, str | None]] = []
        self.include_bio_args: list[bool] = []

    def resolve_artist(self, name: str, mbid: str | None) -> str | None:
        self.resolve_calls.append((name, mbid))
        return "tidal-1"

    def artist_details(
        self, artist_tidal_id: str, *, include_bio: bool = False
    ) -> dict[str, Any]:
        assert artist_tidal_id == "tidal-1"
        self.include_bio_args.append(include_bio)
        return {
            "name": "Enriched Artist",
            "mbid": "mbid-enriched",
            "tidal_id": "tidal-1",
            "image": "https://resources.tidal.com/images/x/480x480.jpg",
            "top_tracks": [
                {"title": "Top Track", "url": "https://tidal.com/browse/track/1"}
            ],
            "tidal_url": "https://tidal.com/browse/artist/tidal-1",
        }


class _FakeLastfmEnrichment:
    def __init__(self, tags: list[str], listeners: int | None) -> None:
        self._tags = tags
        self._listeners = listeners
        self.info_calls: list[tuple[str, str | None]] = []

    def top_tags(self, name: str, *, limit: int = 5, min_count: int = 10) -> list[str]:
        del name, limit, min_count
        return list(self._tags)

    def artist_listeners(self, name: str = "", *, mbid: str | None = None) -> int | None:
        self.info_calls.append((name, mbid))
        return self._listeners


class _FakeMusicBrainzGenres:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def artist_genres(self, artist_mbid: str) -> list[str]:
        self.calls.append(artist_mbid)
        return ["post-rock", "shoegaze"]


def test_enricher_combines_tidal_lastfm_and_musicbrainz_fallback() -> None:
    tidal = _FakeTidalEnrichmentProvider()
    lastfm = _FakeLastfmEnrichment(["Dream Pop", "Indie"], 4321)
    musicbrainz = _FakeMusicBrainzGenres()
    enricher = CombinedArtistEnricher(
        tidal=tidal,  # type: ignore[arg-type]
        lastfm=lastfm,
        musicbrainz=musicbrainz,
    )
    info = enricher.enrich("Seed Artist", "mbid-seed", None)
    assert info is not None
    assert tidal.resolve_calls == [("Seed Artist", "mbid-seed")]
    assert tidal.include_bio_args == [False]
    assert info.name == "Enriched Artist"
    assert info.mbid == "mbid-enriched"
    assert info.tidal_id == "tidal-1"
    assert info.image == "https://resources.tidal.com/images/x/480x480.jpg"
    assert info.top_tracks == [
        {"title": "Top Track", "url": "https://tidal.com/browse/track/1"}
    ]
    assert info.tidal_url == "https://tidal.com/browse/artist/tidal-1"
    assert info.genres == ["dream pop", "indie"]
    assert info.listeners == 4321
    assert musicbrainz.calls == []

    musicbrainz_fallback = _FakeMusicBrainzGenres()
    fallback_enricher = CombinedArtistEnricher(
        tidal=None,
        lastfm=_FakeLastfmEnrichment([], None),
        musicbrainz=musicbrainz_fallback,
    )
    fallback = fallback_enricher.enrich("Fallback", "mbid-fallback", None)
    assert fallback is not None
    assert fallback.genres == ["post-rock", "shoegaze"]
    assert fallback.listeners is None
    assert musicbrainz_fallback.calls == ["mbid-fallback"]


def test_musicbrainz_artist_genres_uses_genres_then_tags(
    db: Session, settings_factory: Any
) -> None:
    requests: list[httpx.Request] = []
    genres_payload = _fixture("musicbrainz_artist_genres.json")
    tags_payload = _fixture("musicbrainz_artist_tags.json")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "55555555-5555-5555-5555-555555555555" in request.url.path:
            return httpx.Response(200, json=genres_payload)
        return httpx.Response(200, json=tags_payload)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = settings_factory()
    client = MusicBrainzClient(
        db,
        settings,
        client=http_client,
        sleep=lambda _seconds: None,
    )
    try:
        genres = client.artist_genres("55555555-5555-5555-5555-555555555555")
        assert genres == ["Post-Rock", "Shoegaze"]
        tags = client.artist_genres("66666666-6666-6666-6666-666666666666")
        assert tags == ["shoegaze", "dream pop"]
        assert len(requests) == 2
        for request in requests:
            assert request.url.params["inc"] == "genres+tags"
            assert request.url.params["fmt"] == "json"
        assert requests[0].url.path == (
            "/ws/2/artist/55555555-5555-5555-5555-555555555555"
        )
    finally:
        http_client.close()


def test_providers_for_omits_unconfigured_sources(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory()
    providers = discovery_providers.providers_for(db, settings)
    assert [source.name for source in providers.similar] == ["listenbrainz"]
    assert [source.requires_mbid for source in providers.similar] == [True]
    assert providers.enricher is not None
    assert providers.favorites is None
    assert providers.catalog is None

    lastfm_settings = settings_factory(lastfm_api_key="lastfm-key")
    with_lastfm = discovery_providers.providers_for(db, lastfm_settings)
    assert [source.name for source in with_lastfm.similar] == [
        "listenbrainz",
        "lastfm",
    ]
    assert [source.requires_mbid for source in with_lastfm.similar] == [
        True,
        False,
    ]
    assert with_lastfm.favorites is None
    assert with_lastfm.catalog is None


def test_providers_for_demo_mode_uses_fakes(
    db: Session, settings_factory: Any
) -> None:
    providers = discovery_providers.providers_for(
        db, settings_factory(demo_mode=True)
    )
    assert len(providers.similar) == 3
    assert all(isinstance(source, FakeSimilarSource) for source in providers.similar)
    assert {source.name for source in providers.similar} == {
        "listenbrainz",
        "lastfm",
        "tidal",
    }
    requires_mbid = {
        source.name: getattr(source, "requires_mbid", None)
        for source in providers.similar
    }
    assert requires_mbid == {
        "listenbrainz": True,
        "lastfm": False,
        "tidal": False,
    }
    assert isinstance(providers.enricher, FakeEnricher)
    assert isinstance(providers.favorites, FakeFavorites)
    assert isinstance(providers.catalog, FakeCatalog)


def test_providers_for_tidal_configured_and_unlinked(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_provider = FakeSourceProvider()
    monkeypatch.setattr(
        discovery_providers, "source_for", lambda _db, _settings: fake_provider
    )
    settings = settings_factory(
        tidal_client_id="client-id", tidal_client_secret="client-secret"
    )
    providers = discovery_providers.providers_for(db, settings)
    assert [source.name for source in providers.similar] == [
        "listenbrainz",
        "tidal",
    ]
    assert [source.requires_mbid for source in providers.similar] == [True, False]
    assert providers.catalog is fake_provider
    assert isinstance(providers.favorites, TidalFavoritesSource)

    def unlinked(_db: Any, _settings: Any) -> Any:
        from musicbuddy.providers.tidal import TidalNotLinkedError

        raise TidalNotLinkedError("not linked")

    monkeypatch.setattr(discovery_providers, "source_for", unlinked)
    unlinked_providers = discovery_providers.providers_for(db, settings)
    assert unlinked_providers.catalog is None
    assert [source.name for source in unlinked_providers.similar] == [
        "listenbrainz"
    ]
    assert isinstance(unlinked_providers.favorites, TidalFavoritesSource)


def test_providers_for_keeps_tidal_sources_when_construction_is_blocked(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory(
        tidal_client_id="client-id", tidal_client_secret="client-secret"
    )
    fake_provider = FakeSourceProvider()
    calls = 0
    blocked = True

    def blocked_then_ready(_db: Any, _settings: Any) -> Any:
        nonlocal calls
        calls += 1
        if blocked:
            raise ProviderBlocked("tidal", utcnow() + timedelta(minutes=5))
        return fake_provider

    monkeypatch.setattr(discovery_providers, "source_for", blocked_then_ready)
    providers = discovery_providers.providers_for(db, settings)
    assert [source.name for source in providers.similar] == [
        "listenbrainz",
        "tidal",
    ]
    assert providers.catalog is not None
    with pytest.raises(ProviderBlocked) as raised:
        providers.catalog.resolve_artist("The Echoes", None)
    assert raised.value.provider == "tidal"
    assert calls == 2
    blocked = False
    assert providers.catalog.resolve_artist("The Echoes", None) == "1001"
    assert providers.catalog.resolve_artist("The Echoes", None) == "1001"
    assert calls == 3
    top_pages: list[int] = []
    assert providers.catalog.top_album(
        "1001", on_page=lambda: top_pages.append(1)
    ) is not None
    assert top_pages == [1]


def test_providers_for_logs_sanitized_construction_failure(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class LeakyConstructionError(RuntimeError):
        status_code = 502

        def __init__(self) -> None:
            super().__init__("upstream leaked secret-token")

    settings = settings_factory(
        tidal_client_id="client-id", tidal_client_secret="client-secret"
    )

    def fail(_db: Any, _settings: Any) -> Any:
        raise LeakyConstructionError()

    monkeypatch.setattr(discovery_providers, "source_for", fail)
    with caplog.at_level(logging.WARNING):
        providers = discovery_providers.providers_for(db, settings)
    assert providers.catalog is None
    assert "secret-token" not in caplog.text
    assert "LeakyConstructionError status=502" in caplog.text


def test_discovery_logs_do_not_leak_lastfm_key_or_listenbrainz_token(
    db: Session,
    settings_factory: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    del db, settings_factory
    caplog.handler.addFilter(SecretRedactingFilter())
    caplog.set_level(logging.DEBUG)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"similarartists": {"artist": []}})

    lastfm_http = httpx.Client(transport=httpx.MockTransport(ok_handler))
    try:
        lastfm = LastfmClient(
            api_key="lastfm-secret-key",
            api_secret="lastfm-secret",
            client=lastfm_http,
        )
        assert lastfm.similar_artists(name="Seed", limit=2) == []
    finally:
        lastfm_http.close()
    assert "lastfm-secret-key" not in caplog.text
    assert "api_key=[redacted]" in caplog.text

    caplog.clear()

    def fail_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(503, json={})

    lb_http = httpx.Client(transport=httpx.MockTransport(fail_handler))
    try:
        listenbrainz = ListenBrainzSimilarClient(
            base_url="https://labs.example.test",
            algorithm="algo-test",
            token="lb-secret-token",
            client=lb_http,
        )
        with pytest.raises(ListenBrainzProviderError):
            listenbrainz.similar(_seed(mbid="seed-mbid"))
    finally:
        lb_http.close()
    assert "lb-secret-token" not in caplog.text


def test_listenbrainz_sources_require_mbid() -> None:
    from musicbuddy.providers.listenbrainz.fake import (
        FakeListenBrainzSimilarSource,
    )

    assert ListenBrainzSimilarClient.requires_mbid is True
    assert FakeListenBrainzSimilarSource.requires_mbid is True
