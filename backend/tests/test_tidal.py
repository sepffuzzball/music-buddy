from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest
import requests
from conftest import bootstrap_login, get_csrf, mutation_headers
from fastapi.testclient import TestClient
from requests.adapters import BaseAdapter
from sqlalchemy.orm import Session
from tidalapi.album import Album as TidalAlbum
from tidalapi.artist import Artist as TidalArtist

from musicbuddy.core import fetch as core_fetch
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import encrypt_secret
from musicbuddy.db.music import Link, ProviderState
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.main import create_app
from musicbuddy.providers import tidal as tidal_provider
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    FakeSourceProvider,
    TidalNotLinkedError,
    TidalProviderError,
    TidalSourceProvider,
    TidalStreamError,
    album_detail,
    album_summary,
    begin_download_pkce,
    build_personal_auth_url,
    complete_download_pkce,
    decode_tokens,
    encode_tokens,
    exchange_personal_code,
    oauth_pkce_pair,
    personal_link_key,
    refresh_personal_tokens,
    source_for,
    tokens_from_tidal_session,
    validate_tidal_redirect,
)


class FakeAuthSession:
    """Fake tidalapi Session for the admin download PKCE flow."""

    created: list[FakeAuthSession] = []

    def __init__(self) -> None:
        self.config = SimpleNamespace(
            code_verifier=f"verifier-{len(FakeAuthSession.created)}",
            client_unique_key="unique-client-key",
            pkce_uri_redirect="https://tidal.com/android/login/auth",
        )
        self.token_type: str | None = None
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.expiry_time: datetime | None = None
        self.session_id: str | None = None
        self.country_code: str | None = None
        self.is_pkce = False
        self.last_redirect: str | None = None
        FakeAuthSession.created.append(self)

    def pkce_login_url(self) -> str:
        return (
            "https://login.tidal.com/authorize?client_id=test"
            f"&code_challenge={self.config.code_verifier}"
            "&code_challenge_method=S256"
        )

    def pkce_get_auth_token(self, redirect: str) -> dict[str, Any]:
        self.last_redirect = redirect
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
        self.expiry_time = datetime.now(UTC) + timedelta(seconds=int(payload["expires_in"]))
        self.token_type = str(payload["token_type"])
        self.session_id = "download-session-id"
        self.country_code = "US"
        self.is_pkce = is_pkce_token
        return True


class FakeAlbum:
    def __init__(
        self,
        album_id: str,
        title: str,
        *,
        artist: Any | None = None,
        artists: list[Any] | None = None,
        cover: str | None = "11111111-1111-1111-1111-111111111111",
        release_date: datetime | str | None = datetime(2024, 3, 15, tzinfo=UTC),
        kind: str = "ALBUM",
        explicit: bool = True,
        quality: str = "HI_RES_LOSSLESS",
        audio_modes: list[str] | None = None,
        tags: list[str] | None = None,
        version: str | None = None,
        upc: str | None = "0123456789012",
        num_tracks: int | None = 2,
        num_volumes: int | None = 1,
        tracks: list[Any] | None = None,
    ) -> None:
        self.id = album_id
        self.name = title
        self.artist = artist
        self.artists = artists or []
        self.cover = cover
        self.release_date = release_date
        self.tidal_release_date = None
        self.type = kind
        self.explicit = explicit
        self.audio_quality = quality
        self.audio_modes = audio_modes or ["STEREO"]
        self.media_metadata_tags = tags or []
        self.version = version
        self.upc = upc
        self.num_tracks = num_tracks
        self.num_volumes = num_volumes
        self._tracks = tracks or []

    def image(self, dimensions: int = 320) -> str:
        return (
            "https://resources.tidal.com/images/"
            f"{str(self.cover).replace('-', '/')}/{dimensions}x{dimensions}.jpg"
        )

    def tracks(self, limit: int | None = None, offset: int = 0) -> list[Any]:
        rows = list(self._tracks)
        if limit is None:
            return rows[offset:]
        return rows[offset : offset + limit]


class FakeTrackObj:
    def __init__(
        self,
        track_id: str,
        title: str,
        *,
        artist: Any | None = None,
        artists: list[Any] | None = None,
        volume_num: int = 1,
        track_num: int = 1,
        isrc: str | None = "USABC1234567",
    ) -> None:
        self.id = track_id
        self.title = title
        self.artist = artist
        self.artists = artists or []
        self.volume_num = volume_num
        self.track_num = track_num
        self.isrc = isrc


class FakeArtist:
    def __init__(self, artist_id: str, name: str, albums: list[Any] | None = None) -> None:
        self.id = artist_id
        self.name = name
        self._albums = albums or []

    def get_albums(self) -> list[Any]:
        return list(self._albums)


class FakeCatalogSession:
    """Fake tidalapi Session for provider catalog tests."""

    def __init__(self, *, mutate_on_search: bool = False) -> None:
        self.token_type = "Bearer"
        self.access_token = "old-access"
        self.refresh_token = "old-refresh"
        self.expiry_time = datetime(2030, 1, 1, tzinfo=UTC)
        self.is_pkce = True
        self.session_id = "session"
        self.country_code = "US"
        self.mutate_on_search = mutate_on_search
        self.search_calls: list[tuple[str, Any]] = []
        self.artist_id = FakeArtist(
            "1001",
            "Artist One",
            [
                FakeAlbum(
                    "2001",
                    "Deluxe Album",
                    audio_modes=["DOLBY_ATMOS", "STEREO"],
                    version="Deluxe Edition",
                ),
                FakeAlbum(
                    "2001",
                    "Deluxe Album",
                    audio_modes=["DOLBY_ATMOS", "STEREO"],
                    version="Deluxe Edition",
                ),
                FakeAlbum("2002", "Second Album", kind="EP"),
            ],
        )
        self.album_id = self.artist_id._albums[0]
        artist_obj = SimpleNamespace(id="1001", name="Artist One")
        track_one = FakeTrackObj(
            "3001",
            "Track One",
            artist=artist_obj,
            artists=[artist_obj],
            volume_num=1,
            track_num=1,
            isrc="USABC1234567",
        )
        track_two = FakeTrackObj(
            "3002",
            "Track Two",
            artist=artist_obj,
            artists=[artist_obj, SimpleNamespace(id="9001", name="Guest")],
            volume_num=2,
            track_num=2,
            isrc=None,
        )
        self.album_id = FakeAlbum(
            "2001",
            "Deluxe Album",
            artist=artist_obj,
            artists=[artist_obj],
            audio_modes=["DOLBY_ATMOS", "STEREO"],
            version="Deluxe Edition",
            num_tracks=2,
            num_volumes=2,
            tracks=[track_one, track_two],
        )

    def search(self, query: str, models: Any = None, limit: int = 50, offset: int = 0) -> Any:
        self.search_calls.append((query, models))
        artist_obj = SimpleNamespace(id="1001", name="Artist One")
        if self.mutate_on_search:
            self.access_token = "new-access"
            self.refresh_token = "rotated-refresh"
            self.expiry_time = datetime(2031, 1, 1, tzinfo=UTC)
        return {
            "artists": [artist_obj],
            "albums": [self.album_id],
            "tracks": [],
            "videos": [],
            "playlists": [],
            "top_hit": None,
        }

    def artist(self, artist_id: str) -> FakeArtist:
        return self.artist_id

    def album(self, album_id: str) -> FakeAlbum:
        return self.album_id


class FakeManifest:
    def __init__(
        self,
        *,
        is_mpd: bool = False,
        is_bts: bool = True,
        urls: list[str] | None = None,
        codec: str = "FLAC",
        encrypted: bool = False,
        encryption_type: str | None = "NONE",
        encryption_key: str | None = None,
        representation_id: str = "rep-1",
        bandwidth: int = 1411200,
    ) -> None:
        self.is_mpd = is_mpd
        self.is_bts = is_bts
        self.urls = (
            urls
            if urls is not None
            else ["https://sp-pr-fa.audio.tidal.com/track.flac"]
        )
        self.codec = codec
        self.is_encrypted = encrypted
        self.encryption_type = encryption_type
        self.encryption_key = encryption_key
        self.representation_id = representation_id
        self.bandwidth = bandwidth

    def get_codecs(self) -> str:
        return self.codec


class FakeStream:
    def __init__(self, manifest: FakeManifest, *, quality: str = "HI_RES_LOSSLESS") -> None:
        self.manifest = manifest
        self.audio_quality = quality

    def get_stream_manifest(self) -> FakeManifest:
        return self.manifest


class FakeDownloadTrack:
    def __init__(self, stream: FakeStream) -> None:
        self.stream = stream

    def get_stream(self) -> FakeStream:
        return self.stream


class FakeDownloadSession:
    def __init__(self, stream: FakeStream) -> None:
        self.token_type = "Bearer"
        self.access_token = "download-access"
        self.refresh_token = "download-refresh"
        self.expiry_time = datetime(2030, 1, 1, tzinfo=UTC)
        self.is_pkce = True
        self.session_id = "session"
        self.country_code = "US"
        self.stream = stream

    def track(self, track_id: str) -> FakeDownloadTrack:
        return FakeDownloadTrack(self.stream)


def _admin_login(client: TestClient) -> tuple[Any, str]:
    login = bootstrap_login(client)
    assert login.status_code == 200, login.text
    return login, str(login.json()["csrf"])


@pytest.fixture
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_fetch, "resolve_host", lambda host, port: ("93.184.216.34",))


def _auth_settings(settings_factory: Any) -> Any:
    return settings_factory(
        tidal_client_id="test-client-id",
        tidal_client_secret="test-client-secret",
    )


def test_admin_download_pkce_connect_complete_validation_and_one_time(
    settings_factory: Any, database_url: str
) -> None:
    FakeAuthSession.created.clear()
    settings = _auth_settings(settings_factory)
    app = create_app(settings)
    app.state.tidal_session_factory = FakeAuthSession

    with TestClient(app) as client:
        _, csrf = _admin_login(client)
        status = client.get("/api/tidal")
        assert status.status_code == 200
        assert status.json() == {"personal": False, "download": False, "configured": True}

        connect = client.post(
            "/api/tidal/connect",
            json={"kind": "download"},
            headers=mutation_headers(csrf),
        )
        assert connect.status_code == 200, connect.text
        url = connect.json()["url"]
        assert url.startswith("https://login.tidal.com/authorize?")
        assert FakeAuthSession.created[0].config.code_verifier in url

        with psycopg.connect(database_url) as conn:
            pending = conn.execute(
                "SELECT key, user_id, secret, extra FROM links "
                "WHERE key LIKE 'tidal:pending:download:%'"
            ).fetchone()
        assert pending is not None
        pending_key, pending_user_id, pending_secret, pending_extra = pending
        assert pending_user_id == 1
        assert "verifier-0" not in pending_secret
        pending_payload = decode_tokens(pending_secret, settings)
        assert pending_payload["code_verifier"] == "verifier-0"
        assert pending_payload["client_unique_key"] == "unique-client-key"
        assert pending_extra["kind"] == "download"
        assert pending_extra["expires_at"]

        # Wrong origin is rejected before consuming the pending login.
        bad_origin = client.post(
            "/api/tidal/complete",
            json={"redirect": "https://evil.example/android/login/auth?code=abc"},
            headers=mutation_headers(csrf),
        )
        assert bad_origin.status_code == 400
        with psycopg.connect(database_url) as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM links WHERE key = %s", (pending_key,)
                ).fetchone()[0]
                == 1
            )

        missing_code = client.post(
            "/api/tidal/complete",
            json={"redirect": "https://tidal.com/android/login/auth"},
            headers=mutation_headers(csrf),
        )
        assert missing_code.status_code == 400

        complete = client.post(
            "/api/tidal/complete",
            json={"redirect": "https://tidal.com/android/login/auth?code=one-time-code"},
            headers=mutation_headers(csrf),
        )
        assert complete.status_code == 200, complete.text
        assert complete.json() == {"ok": True}
        assert "download-access-secret" not in complete.text
        assert "download-refresh-secret" not in complete.text

        assert len(FakeAuthSession.created) == 2
        assert FakeAuthSession.created[-1].config.code_verifier == "verifier-0"
        assert FakeAuthSession.created[-1].config.client_unique_key == "unique-client-key"
        assert (
            FakeAuthSession.created[-1].last_redirect
            == "https://tidal.com/android/login/auth?code=one-time-code"
        )

        with psycopg.connect(database_url) as conn:
            row = conn.execute(
                "SELECT key, user_id, secret, extra FROM links WHERE key = %s",
                (DOWNLOAD_LINK_KEY,),
            ).fetchone()
            pending_left = conn.execute(
                "SELECT count(*) FROM links WHERE key = %s", (pending_key,)
            ).fetchone()[0]
        assert row is not None
        assert row[0] == "tidal:download"
        assert row[1] == 1
        assert row[2] != "download-access-secret"
        tokens = decode_tokens(row[2], settings)
        assert tokens["access_token"] == "download-access-secret"
        assert tokens["refresh_token"] == "download-refresh-secret"
        assert tokens["is_pkce"] is True
        assert row[3]["kind"] == "download"
        assert pending_left == 0

        # Replaying the pasted redirect is rejected because pending state is one-time.
        replay = client.post(
            "/api/tidal/complete",
            json={"redirect": "https://tidal.com/android/login/auth?code=one-time-code"},
            headers=mutation_headers(csrf),
        )
        assert replay.status_code == 400

        assert client.get("/api/tidal").json()["download"] is True


def test_admin_download_pkce_pending_expiry_and_admin_requirement(
    settings_factory: Any, database_url: str
) -> None:
    FakeAuthSession.created.clear()
    settings = _auth_settings(settings_factory)
    app = create_app(settings)
    app.state.tidal_session_factory = FakeAuthSession

    with TestClient(app) as client:
        _, csrf = _admin_login(client)
        connect = client.post(
            "/api/tidal/connect",
            json={"kind": "download"},
            headers=mutation_headers(csrf),
        )
        assert connect.status_code == 200
        with psycopg.connect(database_url) as conn:
            conn.execute(
                "UPDATE links SET extra = jsonb_set(extra, '{expires_at}', "
                "to_jsonb((now() - interval '1 minute')::text)) "
                "WHERE key LIKE 'tidal:pending:download:%'"
            )
            conn.commit()
        expired = client.post(
            "/api/tidal/complete",
            json={"redirect": "https://tidal.com/android/login/auth?code=expired"},
            headers=mutation_headers(csrf),
        )
        assert expired.status_code == 400
        with psycopg.connect(database_url) as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM links WHERE key LIKE 'tidal:pending:download:%'"
                ).fetchone()[0]
                == 0
            )

    # A member may connect personal TIDAL but cannot connect/complete download.
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "INSERT INTO users (name, role, theme, auth_source, username, password_hash) "
            "VALUES ('Member', 'member', 'system', 'bootstrap', 'member', "
            "(SELECT password_hash FROM users WHERE username = 'boss'))"
        )
        conn.commit()
    with TestClient(app) as member_client:
        csrf = get_csrf(member_client)
        # Login member using the same password hash as the bootstrap admin.
        login = member_client.post(
            "/api/auth/bootstrap",
            json={"username": "member", "password": "secret-pass"},
            headers=mutation_headers(csrf),
        )
        # Bootstrap login only allows the bootstrap user, so create a Plex member via DB
        # session instead when bootstrap login rejects a second username.
        if login.status_code != 200:
            member_client.cookies.clear()
            from musicbuddy.core.security import generate_token, hash_token

            token = generate_token(32)
            with psycopg.connect(database_url) as conn:
                member_id = conn.execute(
                    "SELECT id FROM users WHERE username = 'member'"
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO sessions (user_id, token_hash, expires_at) "
                    "VALUES (%s, %s, now() + interval '1 day')",
                    (member_id, hash_token(token)),
                )
                conn.commit()
            csrf = get_csrf(member_client)
            member_client.cookies.set("mb_session", token)
        else:
            csrf = str(login.json()["csrf"])
        # Need a valid session cookie before mutation CSRF check; get_csrf sets mb_csrf.
        csrf = member_client.get("/api/session").json()["csrf"]
        assert member_client.get("/api/session").json()["user"]["role"] == "member"
        download_connect = member_client.post(
            "/api/tidal/connect",
            json={"kind": "download"},
            headers=mutation_headers(csrf),
        )
        assert download_connect.status_code == 403
        personal_connect = member_client.post(
            "/api/tidal/connect",
            json={"kind": "personal"},
            headers=mutation_headers(csrf),
        )
        assert personal_connect.status_code == 200
        assert personal_connect.json()["url"].startswith("https://login.tidal.com/authorize?")
        assert member_client.post(
            "/api/tidal/complete",
            json={"redirect": "https://tidal.com/android/login/auth?code=x"},
            headers=mutation_headers(csrf),
        ).status_code == 403
        assert member_client.delete(
            "/api/tidal/download", headers=mutation_headers(csrf)
        ).status_code == 403


def test_personal_oauth_pkce_connect_callback_encrypt_refresh_and_delete(
    settings_factory: Any, database_url: str
) -> None:
    settings = _auth_settings(settings_factory)
    app = create_app(settings)
    token_requests: list[dict[str, str]] = []
    refresh_requests: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://auth.tidal.com/v1/oauth2/token"
        form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
        if form.get("grant_type") == "authorization_code":
            token_requests.append(form)
            return httpx.Response(
                200,
                json={
                    "access_token": "personal-access-secret",
                    "refresh_token": "personal-refresh-secret",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": "user.read collection.read",
                },
            )
        refresh_requests.append(form)
        return httpx.Response(
            200,
            json={
                "access_token": "refreshed-access-secret",
                "refresh_token": "rotated-refresh-secret",
                "expires_in": 7200,
                "token_type": "Bearer",
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    app.state.tidal_http_client = http

    try:
        with TestClient(app) as client:
            _, csrf = _admin_login(client)
            connect = client.post(
                "/api/tidal/connect",
                json={"kind": "personal"},
                headers=mutation_headers(csrf),
            )
            assert connect.status_code == 200, connect.text
            url = connect.json()["url"]
            parts = urlsplit(url)
            assert parts.scheme == "https"
            assert parts.netloc == "login.tidal.com"
            assert parts.path == "/authorize"
            query = {key: value[0] for key, value in parse_qs(parts.query).items()}
            assert query["response_type"] == "code"
            assert query["client_id"] == "test-client-id"
            assert query["redirect_uri"] == "http://127.0.0.1/auth/tidal/callback"
            assert "user.read" in query["scope"] and "collection.read" in query["scope"]
            assert query["code_challenge_method"] == "S256"
            state = query["state"]
            with psycopg.connect(database_url) as conn:
                pending_secret = conn.execute(
                    "SELECT secret FROM links WHERE key LIKE 'tidal:pending:personal:%'"
                ).fetchone()[0]
            verifier = decode_tokens(pending_secret, settings)["code_verifier"]
            expected_challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            assert query["code_challenge"] == expected_challenge

            wrong_state = client.get(
                "/auth/tidal/callback?code=auth-code&state=wrong",
                follow_redirects=False,
            )
            assert wrong_state.status_code == 400
            # Wrong state does not consume pending state.
            callback = client.get(
                f"/auth/tidal/callback?code=auth-code&state={state}",
                follow_redirects=False,
            )
            assert callback.status_code == 302
            assert callback.headers["location"] == "/settings"
            assert "personal-access-secret" not in callback.text
            assert "personal-access-secret" not in str(callback.headers)

            assert len(token_requests) == 1
            assert token_requests[0]["grant_type"] == "authorization_code"
            assert token_requests[0]["code"] == "auth-code"
            assert token_requests[0]["code_verifier"] == verifier
            assert token_requests[0]["client_id"] == "test-client-id"
            assert token_requests[0]["client_secret"] == "test-client-secret"
            assert (
                token_requests[0]["redirect_uri"] == "http://127.0.0.1/auth/tidal/callback"
            )

            with psycopg.connect(database_url) as conn:
                row = conn.execute(
                    "SELECT user_id, secret, extra FROM links WHERE key = %s",
                    (personal_link_key(1),),
                ).fetchone()
                pending_count = conn.execute(
                    "SELECT count(*) FROM links WHERE key LIKE 'tidal:pending:personal:%'"
                ).fetchone()[0]
            assert row is not None and row[0] == 1
            assert row[1] != "personal-access-secret"
            tokens = decode_tokens(row[1], settings)
            assert tokens["access_token"] == "personal-access-secret"
            assert tokens["refresh_token"] == "personal-refresh-secret"
            assert tokens["is_pkce"] is True
            assert row[2]["kind"] == "personal"
            assert pending_count == 0

            replay = client.get(
                f"/auth/tidal/callback?code=auth-code&state={state}",
                follow_redirects=False,
            )
            assert replay.status_code == 400

            status = client.get("/api/tidal")
            assert status.json()["personal"] is True
            assert "personal-access-secret" not in status.text

            # Expired personal tokens are refreshed and persisted on status check.
            expired_tokens = dict(tokens)
            expired_tokens["expiry_time"] = (
                datetime.now(UTC) - timedelta(hours=1)
            ).isoformat()
            expired_secret = encrypt_secret(json.dumps(expired_tokens), settings.app_key)
            with psycopg.connect(database_url) as conn:
                conn.execute(
                    "UPDATE links SET secret = %s WHERE key = %s",
                    (expired_secret, personal_link_key(1)),
                )
                conn.commit()
            refreshed = client.get("/api/tidal")
            assert refreshed.status_code == 200
            assert refreshed.json()["personal"] is True
            assert "refreshed-access-secret" not in refreshed.text
            assert len(refresh_requests) == 1
            assert refresh_requests[0]["grant_type"] == "refresh_token"
            assert refresh_requests[0]["refresh_token"] == "personal-refresh-secret"
            with psycopg.connect(database_url) as conn:
                stored_secret = conn.execute(
                    "SELECT secret FROM links WHERE key = %s",
                    (personal_link_key(1),),
                ).fetchone()[0]
            stored = decode_tokens(stored_secret, settings)
            assert stored["access_token"] == "refreshed-access-secret"
            assert stored["refresh_token"] == "rotated-refresh-secret"
            assert stored["is_pkce"] is True

            no_csrf = client.delete(
                "/api/tidal/personal", headers={"Origin": "http://127.0.0.1"}
            )
            assert no_csrf.status_code == 403
            deleted = client.delete(
                "/api/tidal/personal", headers=mutation_headers(csrf)
            )
            assert deleted.status_code == 200
            assert deleted.json() == {"ok": True}
            assert client.get("/api/tidal").json()["personal"] is False
    finally:
        http.close()


def test_personal_callback_requires_session_and_configured_settings(
    settings_factory: Any, database_url: str
) -> None:
    settings = settings_factory()  # no tidal client credentials
    app = create_app(settings)
    app.state.tidal_http_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"access_token": "should-not-call"})
        )
    )
    with TestClient(app) as client:
        _, csrf = _admin_login(client)
        status = client.get("/api/tidal").json()
        assert status["configured"] is False
        connect = client.post(
            "/api/tidal/connect",
            json={"kind": "personal"},
            headers=mutation_headers(csrf),
        )
        assert connect.status_code == 400

    # No session cookie on callback is rejected by the user dependency.
    with TestClient(app) as anonymous:
        response = anonymous.get(
            "/auth/tidal/callback?code=abc&state=state", follow_redirects=False
        )
        assert response.status_code == 401


def test_catalog_endpoints_use_source_provider_and_are_authenticated(
    app: Any, client: TestClient, database_url: str
) -> None:
    fake = FakeSourceProvider()
    app.state.tidal_source_factory = lambda db, settings: fake
    assert client.get("/api/catalog?q=echo").status_code == 401

    _, csrf = _admin_login(client)
    empty = client.get("/api/catalog?q=")
    assert empty.status_code == 200
    assert empty.json() == {"artists": [], "albums": []}

    response = client.get("/api/catalog?q=echo")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["artists"] == [{"id": "1001", "name": "The Echoes"}]
    assert len(payload["albums"]) == 1
    album = payload["albums"][0]
    assert set(album) == {"id", "title", "artist", "artist_id", "cover", "date", "kind"}
    assert album["id"] == "2001"
    assert album["title"] == "Northern Lights"
    assert album["artist"] == "The Echoes"
    assert album["artist_id"] == "1001"
    assert album["cover"].startswith("https://resources.tidal.com/images/")
    assert album["date"] == "2024-03-15"
    assert album["kind"] == "album"

    albums = client.get("/api/catalog/artists/1001/albums")
    assert albums.status_code == 200
    assert albums.json() == payload["albums"]
    assert client.get("/api/catalog/artists/9999/albums").json() == []

    # Deleting a link requires CSRF even when no link exists.
    no_csrf = client.delete("/api/tidal/download", headers={"Origin": "http://127.0.0.1"})
    assert no_csrf.status_code == 403
    assert client.delete("/api/tidal/download", headers=mutation_headers(csrf)).status_code == 200

    # Without an override, a missing download account maps to a clear 400.
    del app.state.tidal_source_factory
    not_linked = client.get("/api/catalog?q=echo")
    assert not_linked.status_code == 400
    assert "not linked" in not_linked.json()["detail"]


def test_source_for_uses_download_link_only_and_persists_refresh(
    settings_factory: Any, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            with pytest.raises(TidalNotLinkedError):
                source_for(db, settings)
            db.add(
                Link(
                    key=personal_link_key(1),
                    user_id=1,
                    secret=encode_tokens(
                        {"access_token": "personal-only", "token_type": "Bearer"}, settings
                    ),
                    extra={},
                )
            )
            db.commit()
            with pytest.raises(TidalNotLinkedError):
                source_for(db, settings)
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "old-access",
                            "refresh_token": "old-refresh",
                            "expiry_time": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            fake_session = FakeCatalogSession(mutate_on_search=True)
            monkeypatch.setattr(
                tidal_provider, "create_tidal_session", lambda tokens, **kwargs: fake_session
            )
            provider = source_for(db, settings)
            assert provider.search("echo")["artists"] == [{"id": "1001", "name": "Artist One"}]
            db.expire_all()
            link = db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).one()
            tokens = decode_tokens(link.secret, settings)
            assert tokens["access_token"] == "new-access"
            assert tokens["refresh_token"] == "rotated-refresh"
    finally:
        engine.dispose()


def test_source_for_persists_rotation_during_load(
    settings_factory: Any, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "stored-access",
                            "refresh_token": "stored-refresh",
                            "expiry_time": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            rotated = FakeCatalogSession()
            rotated.access_token = "rotated-on-load"
            rotated.refresh_token = "rotated-load-refresh"
            rotated.expiry_time = datetime(2031, 1, 1, tzinfo=UTC)
            monkeypatch.setattr(
                tidal_provider, "create_tidal_session", lambda tokens, **kwargs: rotated
            )
            source_for(db, settings)
            db.expire_all()
            link = db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).one()
            tokens = decode_tokens(link.secret, settings)
            assert tokens["access_token"] == "rotated-on-load"
            assert tokens["refresh_token"] == "rotated-load-refresh"
    finally:
        engine.dispose()


def test_source_for_persist_raises_and_does_not_recreate_deleted_link(
    settings_factory: Any,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "old-access",
                            "refresh_token": "old-refresh",
                            "expiry_time": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            fake_session = FakeCatalogSession(mutate_on_search=True)
            monkeypatch.setattr(
                tidal_provider,
                "create_tidal_session",
                lambda tokens, **kwargs: fake_session,
            )
            provider = source_for(db, settings)
            link = db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).one()
            db.delete(link)
            db.commit()
            with pytest.raises(TidalProviderError, match="TIDAL link was removed"):
                provider.search("echo")
            db.expire_all()
            assert (
                db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).count() == 0
            )
    finally:
        engine.dispose()


def test_source_for_persist_does_not_overwrite_concurrent_rotation_and_reloads(
    settings_factory: Any,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "old-access",
                            "refresh_token": "old-refresh",
                            "expiry_time": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            fake_session = FakeCatalogSession(mutate_on_search=True)
            monkeypatch.setattr(
                tidal_provider,
                "create_tidal_session",
                lambda tokens, **kwargs: fake_session,
            )
            provider = source_for(db, settings)
            link = db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).one()
            concurrent_secret = encode_tokens(
                {
                    "token_type": "Bearer",
                    "access_token": "other-access",
                    "refresh_token": "other-refresh",
                    "expiry_time": datetime(2032, 1, 1, tzinfo=UTC).isoformat(),
                    "is_pkce": True,
                },
                settings,
            )
            link.secret = concurrent_secret
            db.commit()
            provider.search("echo")
            db.expire_all()
            stored = db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).one()
            assert stored.secret == concurrent_secret
            tokens = decode_tokens(stored.secret, settings)
            assert tokens["access_token"] == "other-access"
            assert tokens["refresh_token"] == "other-refresh"
            assert fake_session.access_token == "other-access"
            assert fake_session.refresh_token == "other-refresh"
    finally:
        engine.dispose()


def test_source_for_serializes_refresh_across_two_sessions(
    settings_factory: Any, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    endpoint_calls: list[str] = []

    class ExpiringSession(FakeCatalogSession):
        def __init__(self, tokens: dict[str, Any]) -> None:
            super().__init__()
            self.token_type = str(tokens.get("token_type") or "Bearer")
            self.access_token = str(tokens.get("access_token") or "")
            self.refresh_token = tokens.get("refresh_token")
            expiry = tokens.get("expiry_time")
            self.expiry_time = (
                datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                if isinstance(expiry, str) and expiry
                else None
            )
            self.is_pkce = bool(tokens.get("is_pkce", True))

        def token_refresh(self, refresh_token: str) -> bool:
            endpoint_calls.append(refresh_token)
            assert refresh_token == "old-refresh"
            self.access_token = "new-access"
            self.refresh_token = "new-refresh"
            self.token_type = "Bearer"
            self.expiry_time = datetime(2031, 1, 1, tzinfo=UTC)
            return True

        def search(
            self,
            query: str,
            models: Any = None,
            limit: int = 50,
            offset: int = 0,
        ) -> Any:
            if self.expiry_time is not None and self.expiry_time <= datetime.now(UTC):
                self.token_refresh(str(self.refresh_token))
            return super().search(query, models=models, limit=limit, offset=offset)

    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "old-access",
                            "refresh_token": "old-refresh",
                            "expiry_time": datetime(2020, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            sessions: list[ExpiringSession] = []

            def create_session(tokens: dict[str, Any], **kwargs: Any) -> ExpiringSession:
                del kwargs
                session = ExpiringSession(tokens)
                sessions.append(session)
                return session

            monkeypatch.setattr(tidal_provider, "create_tidal_session", create_session)
            first = source_for(db, settings)
            second = source_for(db, settings)
            assert len(sessions) == 2
            first.search("echo")
            second.search("echo")
            assert endpoint_calls == ["old-refresh"]
            for session in sessions:
                assert session.access_token == "new-access"
                assert session.refresh_token == "new-refresh"
            db.expire_all()
            link = db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).one()
            tokens = decode_tokens(link.secret, settings)
            assert tokens["access_token"] == "new-access"
            assert tokens["refresh_token"] == "new-refresh"
    finally:
        engine.dispose()


def test_source_for_refresh_raises_when_link_removed_during_refresh(
    settings_factory: Any, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    endpoint_calls: list[str] = []

    def remove_link() -> None:
        with psycopg.connect(database_url) as conn:
            conn.execute(
                "DELETE FROM links WHERE key = %s", (DOWNLOAD_LINK_KEY,)
            )
            conn.commit()

    class RemovingRefreshSession(FakeCatalogSession):
        def __init__(self, tokens: dict[str, Any]) -> None:
            super().__init__()
            self.token_type = str(tokens.get("token_type") or "Bearer")
            self.access_token = str(tokens.get("access_token") or "")
            self.refresh_token = tokens.get("refresh_token")
            self.expiry_time = datetime(2020, 1, 1, tzinfo=UTC)

        def token_refresh(self, refresh_token: str) -> bool:
            endpoint_calls.append(refresh_token)
            remove_link()
            self.access_token = "new-access"
            self.refresh_token = "new-refresh"
            self.expiry_time = datetime(2031, 1, 1, tzinfo=UTC)
            return True

        def search(
            self,
            query: str,
            models: Any = None,
            limit: int = 50,
            offset: int = 0,
        ) -> Any:
            self.token_refresh(str(self.refresh_token))
            return super().search(query, models=models, limit=limit, offset=offset)

    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "old-access",
                            "refresh_token": "old-refresh",
                            "expiry_time": datetime(2020, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            monkeypatch.setattr(
                tidal_provider,
                "create_tidal_session",
                lambda tokens, **kwargs: RemovingRefreshSession(tokens),
            )
            provider = source_for(db, settings)
            with pytest.raises(TidalProviderError, match="TIDAL link was removed"):
                provider.search("echo")
            assert endpoint_calls == ["old-refresh"]
            db.expire_all()
            assert db.query(Link).filter(Link.key == DOWNLOAD_LINK_KEY).count() == 0
    finally:
        engine.dispose()


def test_adapterless_fallback_raises_provider_blocked_on_429(
    database_url: str,
) -> None:
    from musicbuddy.core.settings_store import AppSettings

    engine = create_engine_from_url(database_url)

    class FakeResponseError(Exception):
        def __init__(self) -> None:
            super().__init__("429")
            self.response = SimpleNamespace(
                status_code=429, headers={"Retry-After": "120"}
            )

    class RateLimitedSession(FakeCatalogSession):
        def search(self, *args: Any, **kwargs: Any) -> Any:
            raise FakeResponseError()

    try:
        provider = TidalSourceProvider(
            RateLimitedSession(), engine=engine, app_settings=AppSettings()
        )
        with pytest.raises(ProviderBlocked) as excinfo:
            provider.search("echo")
        assert excinfo.value.provider == "tidal"
        assert excinfo.value.until > datetime.now(UTC)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.last_error == "HTTP 429"
            assert state.backoff_until is not None
            delay = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 110 <= delay <= 125
    finally:
        engine.dispose()


def test_provider_download_direct_resume_identity_mismatch_restarts(
    tmp_path: Path, public_dns: None
) -> None:
    url = "https://sp-pr-fa.audio.tidal.com/resume.flac"
    target = tmp_path / "resume.flac"

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            yield b"PART"
            raise httpx.ReadError("interrupted")

        def close(self) -> None:
            return None

    def broken_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"ETag": '"v1"'},
            stream=BrokenStream(),
        )

    manifest = FakeManifest(urls=[url])
    session = FakeDownloadSession(FakeStream(manifest))
    client1 = httpx.Client(transport=httpx.MockTransport(broken_handler))
    try:
        with pytest.raises(TidalStreamError):
            TidalSourceProvider(session, http_client=client1).download("3001", target)
    finally:
        client1.close()

    part = target.with_name(f".{target.name}.part")
    sidecar = target.with_name(f".{target.name}.part.json")
    assert part.read_bytes() == b"PART"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "url_identity": '"v1"',
        "bytes": 4,
    }

    seen: list[tuple[str, str | None]] = []

    def resume_handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("range")))
        if request.headers.get("range") == "bytes=4-":
            return httpx.Response(
                206,
                headers={"ETag": '"v2"', "Content-Range": "bytes 4-8/9"},
                content=b"OTHER",
            )
        return httpx.Response(200, headers={"ETag": '"v2"'}, content=b"COMPLETE")

    client2 = httpx.Client(transport=httpx.MockTransport(resume_handler))
    try:
        TidalSourceProvider(session, http_client=client2).download("3001", target)
        assert seen == [(url, "bytes=4-"), (url, None)]
        assert target.read_bytes() == b"COMPLETE"
        assert not part.exists()
        assert not sidecar.exists()
    finally:
        client2.close()


def test_provider_download_direct_resume_appends_with_matching_identity(
    tmp_path: Path, public_dns: None
) -> None:
    url = "https://sp-pr-fa.audio.tidal.com/resume-ok.flac"
    target = tmp_path / "resume-ok.flac"
    target.write_bytes(b"PART")
    sidecar = target.with_name(f".{target.name}.part.json")
    sidecar.write_text(
        json.dumps({"url_identity": '"v1"', "bytes": 4}), encoding="utf-8"
    )
    part = target.with_name(f".{target.name}.part")
    part.write_bytes(b"PART")
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("range"))
        return httpx.Response(
            206,
            headers={"ETag": '"v1"', "Content-Range": "bytes 4-8/9"},
            content=b"OTHER",
        )

    manifest = FakeManifest(urls=[url])
    session = FakeDownloadSession(FakeStream(manifest))
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        TidalSourceProvider(session, http_client=client).download("3001", target)
        assert seen == ["bytes=4-"]
        assert target.read_bytes() == b"PARTOTHER"
        assert not part.exists()
        assert not sidecar.exists()
    finally:
        client.close()


def test_provider_download_dash_checkpoint_key_change_discards_checkpoint(
    tmp_path: Path, public_dns: None
) -> None:
    base_urls = [
        "https://sp-pr-fa.audio.tidal.com/init.mp4",
        "https://sp-pr-fa.audio.tidal.com/seg-1.m4s",
        "https://sp-pr-fa.audio.tidal.com/seg-2.m4s",
    ]
    target = tmp_path / "dash-key.m4a"
    manifest = FakeManifest(
        is_mpd=True, is_bts=False, urls=base_urls, codec="flac", representation_id="rep-1"
    )
    session = FakeDownloadSession(FakeStream(manifest))

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("seg-2.m4s"):
            return httpx.Response(503)
        return httpx.Response(200, content=b"SEG")

    client1 = httpx.Client(transport=httpx.MockTransport(failing_handler))
    try:
        with pytest.raises(TidalStreamError):
            TidalSourceProvider(session, http_client=client1).download("3001", target)
    finally:
        client1.close()
    work = target.with_name(f".{target.name}.dash")
    assert (work / "000000.part").exists()
    assert (work / "000001.part").exists()

    # Same representation, codec, bandwidth and URL templates: query changes do
    # not invalidate the checkpoint.
    token_urls = [f"{url}?token=new" for url in base_urls]
    same_key_manifest = FakeManifest(
        is_mpd=True, is_bts=False, urls=token_urls, codec="flac", representation_id="rep-1"
    )
    seen_same: list[str] = []

    def same_key_handler(request: httpx.Request) -> httpx.Response:
        seen_same.append(str(request.url))
        return httpx.Response(200, content=b"SEG2")

    client2 = httpx.Client(transport=httpx.MockTransport(same_key_handler))
    try:
        provider = TidalSourceProvider(
            FakeDownloadSession(FakeStream(same_key_manifest)), http_client=client2
        )
        provider.download("3001", target)
        assert seen_same == [token_urls[2]]
        assert target.read_bytes() == b"SEGSEGSEG2"
    finally:
        client2.close()

    # A different representation id changes the checkpoint key and discards
    # the old segments.
    target2 = tmp_path / "dash-key-changed.m4a"
    client3 = httpx.Client(transport=httpx.MockTransport(failing_handler))
    try:
        with pytest.raises(TidalStreamError):
            TidalSourceProvider(session, http_client=client3).download("3001", target2)
    finally:
        client3.close()
    changed_urls = [
        "https://sp-pr-fa.audio.tidal.com/changed/init.mp4",
        "https://sp-pr-fa.audio.tidal.com/changed/seg-1.m4s",
        "https://sp-pr-fa.audio.tidal.com/changed/seg-2.m4s",
    ]
    changed_manifest = FakeManifest(
        is_mpd=True,
        is_bts=False,
        urls=changed_urls,
        codec="flac",
        representation_id="rep-2",
    )
    seen_changed: list[str] = []

    def changed_handler(request: httpx.Request) -> httpx.Response:
        seen_changed.append(str(request.url))
        return httpx.Response(200, content=b"NEW")

    client4 = httpx.Client(transport=httpx.MockTransport(changed_handler))
    try:
        TidalSourceProvider(
            FakeDownloadSession(FakeStream(changed_manifest)), http_client=client4
        ).download("3001", target2)
        assert seen_changed == changed_urls
        assert target2.read_bytes() == b"NEWNEWNEW"
    finally:
        client4.close()


def test_provider_album_tracks_paging_sets_complete_flag() -> None:
    class PagedAlbum(FakeAlbum):
        def __init__(self, advertised: int, rows: list[FakeTrackObj], page_size: int) -> None:
            super().__init__(
                "4001",
                "Paged Album",
                num_tracks=None,
                tracks=rows,
            )
            self.number_of_tracks = advertised
            self.page_size = page_size
            self.calls: list[tuple[int | None, int]] = []

        def tracks(self, limit: int | None = None, offset: int = 0) -> list[Any]:
            self.calls.append((limit, offset))
            size = self.page_size if limit is None else min(limit, self.page_size)
            return list(self._tracks[offset : offset + size])

    class SingleAlbumSession(FakeCatalogSession):
        def __init__(self, album_obj: FakeAlbum) -> None:
            super().__init__()
            self._album_obj = album_obj

        def album(self, album_id: str) -> FakeAlbum:
            return self._album_obj

    rows = [
        FakeTrackObj("5001", "One", volume_num=1, track_num=1),
        FakeTrackObj("5002", "Two", volume_num=1, track_num=2),
        FakeTrackObj("5003", "Three", volume_num=1, track_num=3),
    ]
    complete_album = PagedAlbum(3, rows, page_size=2)
    complete_detail = TidalSourceProvider(SingleAlbumSession(complete_album)).album("4001")
    assert complete_detail["complete"] is True
    assert complete_detail["track_count"] == 3
    assert [track["id"] for track in complete_detail["tracks"]] == [
        "5001",
        "5002",
        "5003",
    ]
    assert [offset for _, offset in complete_album.calls] == [0, 2]

    incomplete_album = PagedAlbum(5, rows[:2], page_size=2)
    incomplete_detail = TidalSourceProvider(SingleAlbumSession(incomplete_album)).album("4001")
    assert incomplete_detail["complete"] is False
    assert incomplete_detail["track_count"] == 5
    assert len(incomplete_detail["tracks"]) == 2
    assert [offset for _, offset in incomplete_album.calls] == [0, 2]


def test_provider_catalog_shapes_and_errors() -> None:
    session = FakeCatalogSession()
    provider = TidalSourceProvider(session)
    result = provider.search("  album  ")
    assert result["artists"] == [{"id": "1001", "name": "Artist One"}]
    assert result["albums"] == [
        {
            "id": "2001",
            "title": "Deluxe Album",
            "artist": "Artist One",
            "artist_id": "1001",
            "cover": (
                "https://resources.tidal.com/images/"
                "11111111/1111/1111/1111/111111111111/640x640.jpg"
            ),
            "date": "2024-03-15",
            "kind": "album",
        }
    ]
    assert session.search_calls[0][1] == [TidalArtist, TidalAlbum]
    assert provider.search("   ") == {"artists": [], "albums": []}

    discography = provider.discography("1001")
    assert [row["id"] for row in discography] == ["2001", "2002"]
    assert discography[1]["kind"] == "ep"
    assert discography[0]["explicit"] is True
    assert discography[0]["quality"] == "HI_RES_LOSSLESS"
    assert discography[0]["immersive"] is True
    assert discography[0]["deluxe"] is True
    assert discography[0]["track_count"] == 2
    assert discography[0]["date"] == "2024-03-15"

    detail = provider.album("2001")
    assert detail["year"] == 2024
    assert detail["barcode"] == "0123456789012"
    assert detail["explicit"] is True
    assert detail["quality"] == "HI_RES_LOSSLESS"
    assert detail["immersive"] is True
    assert detail["deluxe"] is True
    assert detail["track_count"] == 2
    assert detail["complete"] is True
    assert detail["tracks"] == [
        {
            "id": "3001",
            "title": "Track One",
            "artist": "Artist One",
            "artists": ["Artist One"],
            "disc": 1,
            "discs": 2,
            "track": 1,
            "isrc": "USABC1234567",
        },
        {
            "id": "3002",
            "title": "Track Two",
            "artist": "Artist One",
            "artists": ["Artist One", "Guest"],
            "disc": 2,
            "discs": 2,
            "track": 2,
            "isrc": None,
        },
    ]

    # Summary/detail helpers tolerate missing optional fields.
    minimal = SimpleNamespace(id=9, name="Plain", cover=None, release_date=None, type=None)
    assert album_summary(minimal) == {
        "id": "9",
        "title": "Plain",
        "artist": "",
        "artist_id": "",
        "cover": None,
        "date": None,
        "kind": "album",
    }
    assert album_detail(minimal)["tracks"] == []

    class BrokenSession(FakeCatalogSession):
        def search(self, query: str, models: Any = None, limit: int = 50, offset: int = 0) -> Any:
            raise RuntimeError("upstream down")

    with pytest.raises(TidalProviderError):
        TidalSourceProvider(BrokenSession()).search("x")


def test_provider_download_direct_and_refuses_lossy_encrypted_or_insecure(
    tmp_path: Path, public_dns: None
) -> None:
    target = tmp_path / "tidal-direct-test.flac"
    direct_url = "https://sp-pr-fa.audio.tidal.com/track.flac"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"FLAC-DIRECT-DATA", headers={"ETag": '"v1"'})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    manifest = FakeManifest(urls=[direct_url])
    session = FakeDownloadSession(FakeStream(manifest))
    provider = TidalSourceProvider(session, http_client=client)
    try:
        provider.download("3001", target)
        assert target.read_bytes() == b"FLAC-DIRECT-DATA"
        assert seen == [direct_url]
        assert not target.with_name(f".{target.name}.part").exists()
        assert not target.with_name(f".{target.name}.part.json").exists()
        assert not target.with_name(f".{target.name}.dash").exists()

        # Refuse lossy quality.
        lossy_provider = TidalSourceProvider(
            FakeDownloadSession(FakeStream(manifest, quality="HIGH")),
            http_client=client,
        )
        with pytest.raises(TidalStreamError):
            lossy_provider.download("3001", target)

        # Refuse lossy codec even if quality claims lossless.
        lossy_codec = FakeManifest(codec="MP4A")
        with pytest.raises(TidalStreamError):
            TidalSourceProvider(
                FakeDownloadSession(FakeStream(lossy_codec)), http_client=client
            ).download("3001", target)

        # Refuse encrypted/DRM streams.
        for kwargs in (
            {"encrypted": True},
            {"encryption_type": "CENC"},
            {"encryption_key": "key-id"},
        ):
            encrypted = FakeManifest(**kwargs)
            with pytest.raises(TidalStreamError):
                TidalSourceProvider(
                    FakeDownloadSession(FakeStream(encrypted)), http_client=client
                ).download("3001", target)

        # Refuse non-HTTPS manifest URLs.
        insecure = FakeManifest(urls=["http://sp-pr-fa.audio.tidal.com/track.flac"])
        with pytest.raises(TidalStreamError):
            TidalSourceProvider(
                FakeDownloadSession(FakeStream(insecure)), http_client=client
            ).download("3001", target)
        assert seen == [direct_url]
    finally:
        client.close()
        target.unlink(missing_ok=True)


def test_provider_download_dash_segments_and_resume(
    tmp_path: Path, public_dns: None
) -> None:
    urls = [
        "https://sp-pr-fa.audio.tidal.com/init.mp4",
        "https://sp-pr-fa.audio.tidal.com/seg-1.m4s",
        "https://sp-pr-fa.audio.tidal.com/seg-2.m4s",
    ]
    first_requests: list[str] = []

    def first_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        first_requests.append(url)
        if url == urls[0]:
            return httpx.Response(200, content=b"INIT")
        if url == urls[1]:
            return httpx.Response(200, content=b"SEG1")
        return httpx.Response(503)

    manifest = FakeManifest(is_mpd=True, is_bts=False, urls=urls, codec="flac")
    session = FakeDownloadSession(FakeStream(manifest))
    target = tmp_path / "track.m4a"
    client = httpx.Client(transport=httpx.MockTransport(first_handler))
    try:
        provider = TidalSourceProvider(session, http_client=client)
        with pytest.raises(TidalStreamError):
            provider.download("3001", target)
        assert first_requests == urls
        assert not target.exists()
        work = target.with_name(f".{target.name}.dash")
        assert (work / "000000.part").read_bytes() == b"INIT"
        assert (work / "000001.part").read_bytes() == b"SEG1"
        assert not (work / "000002.part").exists()

        second_requests: list[str] = []

        def second_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            second_requests.append(url)
            return httpx.Response(200, content=b"SEG2")

        client2 = httpx.Client(transport=httpx.MockTransport(second_handler))
        try:
            provider2 = TidalSourceProvider(session, http_client=client2)
            provider2.download("3001", target)
            assert second_requests == [urls[2]]
            assert target.read_bytes() == b"INITSEG1SEG2"
            assert not work.exists()
            assert not target.with_name(f".{target.name}.assembling").exists()
        finally:
            client2.close()
    finally:
        client.close()


def test_provider_download_empty_response_and_missing_manifest(
    public_dns: None,
) -> None:
    target = Path("/tmp/tidal-empty-test.flac")
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b""))
    )
    try:
        with pytest.raises(TidalStreamError):
            TidalSourceProvider(
                FakeDownloadSession(FakeStream(FakeManifest())), http_client=client
            ).download("3001", target)
        assert not target.exists()
        with pytest.raises(TidalStreamError):
            TidalSourceProvider(
                FakeDownloadSession(FakeStream(FakeManifest(urls=[]))), http_client=client
            ).download("3001", target)
    finally:
        client.close()
        target.unlink(missing_ok=True)
        target.with_name(f".{target.name}.part").unlink(missing_ok=True)
        target.with_name(f".{target.name}.part.json").unlink(missing_ok=True)


def test_download_pkce_helpers_validate_origin_and_use_tidalapi_session() -> None:
    assert validate_tidal_redirect(
        "https://tidal.com/android/login/auth?code=abc"
    ) == "https://tidal.com/android/login/auth?code=abc"
    for bad in (
        "http://tidal.com/android/login/auth?code=abc",
        "https://tidal.com.evil.example/android/login/auth?code=abc",
        "https://evil.example/android/login/auth?code=abc",
        "https://tidal.com/android/login/auth",
    ):
        with pytest.raises(TidalProviderError):
            validate_tidal_redirect(bad)

    FakeAuthSession.created.clear()
    login = begin_download_pkce(FakeAuthSession)
    assert login["url"].startswith("https://login.tidal.com/authorize?")
    assert login["code_verifier"] == "verifier-0"
    tokens = complete_download_pkce(
        code_verifier=login["code_verifier"],
        client_unique_key=login["client_unique_key"],
        redirect_uri=login["redirect_uri"],
        redirect="https://tidal.com/android/login/auth?code=abc",
        session_factory=FakeAuthSession,
    )
    assert tokens["access_token"] == "download-access-secret"
    assert tokens["refresh_token"] == "download-refresh-secret"
    assert tokens["is_pkce"] is True
    assert FakeAuthSession.created[-1].config.code_verifier == login["code_verifier"]

    verifier, challenge = oauth_pkce_pair()
    assert len(verifier) >= 43
    assert (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
        == challenge
    )


def test_new_tidal_session_applies_default_request_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []

    def fake_send(
        self: Any,
        request: Any,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> requests.Response:
        del self, request, stream, verify, cert, proxies
        seen.append(timeout)
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        response.headers["Content-Type"] = "application/json"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    session = tidal_provider._new_tidal_session()
    try:
        session.request_session.get("https://api.tidal.com/v1/artists/1001")
        session.request_session.get(
            "https://api.tidal.com/v1/artists/1001", timeout=5
        )
    finally:
        session.request_session.close()
    assert seen == [(10.0, 30.0), 5]


def test_fake_source_provider_is_deterministic_and_downloads(tmp_path: Path) -> None:
    fake = FakeSourceProvider()
    assert fake.search("") == {"artists": [], "albums": []}
    assert fake.search("echo")["artists"] == [{"id": "1001", "name": "The Echoes"}]
    assert fake.discography("1001")[0]["id"] == "2001"
    detail = fake.album("2001")
    assert detail["track_count"] == 2
    assert len(detail["tracks"]) == 2
    target = tmp_path / "fake.flac"
    fake.download("3001", target)
    assert target.read_bytes().startswith(b"fLaC")
    assert fake.downloads == [("3001", target)]
    with pytest.raises(TidalProviderError):
        fake.album("missing")


def test_personal_token_helpers_without_network_errors_do_not_leak(
    settings_factory: Any,
) -> None:
    settings = _auth_settings(settings_factory)
    url = build_personal_auth_url(settings, state="st", code_challenge="ch")
    assert "redirect_uri=http%3A%2F%2F127.0.0.1%2Fauth%2Ftidal%2Fcallback" in url
    tokens = tokens_from_tidal_session(FakeAuthSession())
    encoded = encode_tokens(tokens, settings)
    assert encoded != json.dumps(tokens)
    assert decode_tokens(encoded, settings)["token_type"] == "Bearer"

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_grant"})

    client = httpx.Client(transport=httpx.MockTransport(failing))
    try:
        with pytest.raises(TidalProviderError) as excinfo:
            exchange_personal_code(
                settings, code="bad", code_verifier="verifier", client=client
            )
        assert "401" in str(excinfo.value)
        with pytest.raises(TidalProviderError):
            refresh_personal_tokens(settings, {"refresh_token": "r"}, client=client)
    finally:
        client.close()


def test_source_for_applies_shared_limiter_and_records_responses(
    settings_factory: Any,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    responses: list[tuple[str, int, float | None]] = []

    def fake_acquire(engine_arg: Any, host: str, **kwargs: Any) -> None:
        calls.append((host, (engine_arg,), kwargs))

    def fake_record(
        engine_arg: Any,
        provider: str,
        status: int,
        retry_after: Any = None,
        request_started_at: Any = None,
    ) -> None:
        del request_started_at
        assert engine_arg is not None
        responses.append((provider, status, retry_after))

    monkeypatch.setattr(tidal_provider.limiter, "acquire", fake_acquire)
    monkeypatch.setattr(tidal_provider.limiter, "record_response", fake_record)
    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "expiry_time": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            monkeypatch.setattr(
                tidal_provider,
                "create_tidal_session",
                lambda tokens, **kwargs: FakeCatalogSession(),
            )
            provider = source_for(db, settings)
            assert provider.search("echo")["artists"] == [
                {"id": "1001", "name": "Artist One"}
            ]
        assert len(calls) == 1
        host, args, kwargs = calls[0]
        assert host == "api.tidal.com"
        assert args[0].engine is engine or args[0] is engine
        assert kwargs == {"rate": 2.0, "burst": 5}
        assert responses == [("tidal", 200, None)]

        class FakeResponseError(Exception):
            def __init__(self) -> None:
                super().__init__("429")
                self.response = SimpleNamespace(
                    status_code=429, headers={"Retry-After": "120"}
                )

        class RateLimitedSession(FakeCatalogSession):
            def search(self, *args: Any, **kwargs: Any) -> Any:
                raise FakeResponseError()

        responses.clear()
        calls.clear()
        from musicbuddy.core.settings_store import AppSettings

        provider = TidalSourceProvider(
            RateLimitedSession(), engine=engine, app_settings=AppSettings()
        )
        with pytest.raises(TidalProviderError):
            provider.search("echo")
        assert len(calls) == 1
        assert responses == [("tidal", 429, 120.0)]
    finally:
        engine.dispose()


def test_provider_download_passes_bandwidth_throttle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "throttled.flac"
    seen_throttles: list[Any] = []

    def fake_stream_to_file(url: str, destination: Path, **kwargs: Any) -> str:
        seen_throttles.append(kwargs.get("throttle"))
        Path(destination).write_bytes(b"FLAC-DATA")
        return '"etag"'

    monkeypatch.setattr(tidal_provider, "stream_to_file", fake_stream_to_file)
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    )
    from musicbuddy.core.limiter import Throttle
    from musicbuddy.core.settings_store import AppSettings

    manifest = FakeManifest(urls=["https://sp-pr-fa.audio.tidal.com/track.flac"])
    session = FakeDownloadSession(FakeStream(manifest))
    provider = TidalSourceProvider(
        session,
        http_client=client,
        app_settings=AppSettings(bandwidth_mb_s=2.5),
    )
    try:
        provider.download("3001", target)
    finally:
        client.close()
    assert target.read_bytes() == b"FLAC-DATA"
    assert len(seen_throttles) == 1
    throttle = seen_throttles[0]
    assert isinstance(throttle, Throttle)
    assert throttle._bytes_per_s == 2_500_000.0


class FakeRequestsAdapter(BaseAdapter):
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.requests: list[Any] = []

    def send(self, request: Any, **kwargs: Any) -> requests.Response:
        self.requests.append(request)
        status, headers, content = self.handler(request)
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = content.encode("utf-8")
        response.encoding = "utf-8"
        response.url = str(request.url)
        response.request = request
        return response

    def close(self) -> None:
        return None


class HttpArtist:
    def __init__(self, session: Any) -> None:
        self.session = session

    def get_albums(self, limit: int | None = None, offset: int = 0) -> list[FakeAlbum]:
        response = self.session.request_session.get(
            "https://api.tidal.com/v1/artists/1001/albums",
            params={"limit": limit, "offset": offset},
        )
        payload = response.json()
        return [
            FakeAlbum(str(item["id"]), item["title"], kind=item.get("type", "ALBUM"))
            for item in payload["items"]
        ]


class HttpCatalogSession(FakeCatalogSession):
    def __init__(self, adapter: BaseAdapter) -> None:
        super().__init__()
        self.request_session = requests.Session()
        self.request_session.mount("https://api.tidal.com/", adapter)
        self._http_artist = HttpArtist(self)

    def artist(self, artist_id: str) -> Any:
        return self._http_artist


def test_metadata_pagination_uses_limiter_and_pause_raises_blocked(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from musicbuddy.core.settings_store import AppSettings

    engine = create_engine_from_url(database_url)
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    responses: list[tuple[str, int, float | None]] = []

    def fake_acquire(engine_arg: Any, host: str, **kwargs: Any) -> None:
        calls.append((host, (engine_arg,), kwargs))

    def fake_record(
        engine_arg: Any,
        provider: str,
        status: int,
        retry_after: float | None = None,
        request_started_at: Any = None,
    ) -> None:
        del request_started_at
        responses.append((provider, status, retry_after))

    monkeypatch.setattr(tidal_provider.limiter, "acquire", fake_acquire)
    monkeypatch.setattr(tidal_provider.limiter, "record_response", fake_record)

    def handler(request: Any) -> tuple[int, dict[str, str], str]:
        query = parse_qs(urlsplit(str(request.url)).query)
        offset = int(query.get("offset", ["0"])[0])
        items = [
            {"id": 2001, "title": "First Album", "type": "ALBUM"},
            {"id": 2002, "title": "Second Album", "type": "ALBUM"},
        ]
        if offset >= len(items):
            return 200, {"Content-Type": "application/json"}, json.dumps({"items": []})
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"items": [items[offset]]}),
        )

    adapter = FakeRequestsAdapter(handler)
    session = HttpCatalogSession(adapter)
    try:
        provider = TidalSourceProvider(
            session, engine=engine, app_settings=AppSettings()
        )
        rows = provider.discography("1001")
        assert [row["id"] for row in rows] == ["2001", "2002"]
        assert len(adapter.requests) == 3
        assert len(calls) == 3
        assert all(host == "api.tidal.com" for host, _, _ in calls)
        assert responses == [("tidal", 200, None)] * 3

        with Session(engine) as db:
            db.add(
                ProviderState(
                    provider="tidal",
                    paused_until=datetime.now(UTC) + timedelta(hours=1),
                )
            )
            db.commit()
        with pytest.raises(ProviderBlocked) as excinfo:
            provider.discography("1001")
        assert excinfo.value.provider == "tidal"
        assert excinfo.value.until > datetime.now(UTC)
        assert len(calls) == 3
        assert len(adapter.requests) == 3
        # The wrapped requests session checks the block at the HTTP boundary too.
        with pytest.raises(ProviderBlocked):
            session.request_session.get("https://api.tidal.com/v1/artists/1001")
        assert len(calls) == 3
        assert len(adapter.requests) == 3
    finally:
        session.request_session.close()
        engine.dispose()


def test_discography_pages_all_categories_and_dedupes() -> None:
    class PagedArtist:
        def __init__(self) -> None:
            self.calls: dict[str, list[int]] = {}

        def _page(
            self, name: str, items: list[FakeAlbum], limit: int | None, offset: int
        ) -> list[FakeAlbum]:
            self.calls.setdefault(name, []).append(offset)
            del limit
            # Return one item per page so later albums/singles only appear on page 2.
            return items[offset : offset + 1]

        def get_albums(self, limit: int | None = None, offset: int = 0) -> list[FakeAlbum]:
            items = [
                FakeAlbum("2001", "First Album"),
                FakeAlbum(
                    "2002",
                    "Deluxe Album",
                    audio_modes=["DOLBY_ATMOS"],
                    version="Deluxe Edition",
                    explicit=True,
                ),
            ]
            return self._page("get_albums", items, limit, offset)

        def get_ep_singles(
            self, limit: int | None = None, offset: int = 0
        ) -> list[FakeAlbum]:
            items = [
                FakeAlbum("2003", "Single One", kind="SINGLE"),
                FakeAlbum("2004", "Single Two", kind="EP"),
            ]
            return self._page("get_ep_singles", items, limit, offset)

        def get_other(self, limit: int | None = None, offset: int = 0) -> list[FakeAlbum]:
            items = [FakeAlbum("2005", "Appears On", kind="ALBUM")]
            return self._page("get_other", items, limit, offset)

    class PagedSession(FakeCatalogSession):
        def __init__(self, artist: PagedArtist) -> None:
            super().__init__()
            self._paged_artist = artist

        def artist(self, artist_id: str) -> Any:
            return self._paged_artist

    artist = PagedArtist()
    provider = TidalSourceProvider(PagedSession(artist))
    rows = provider.discography("1001")
    assert [row["id"] for row in rows] == ["2001", "2002", "2003", "2004", "2005"]
    assert artist.calls["get_albums"] == [0, 1, 2]
    assert artist.calls["get_ep_singles"] == [0, 1, 2]
    assert artist.calls["get_other"] == [0, 1]
    by_id = {row["id"]: row for row in rows}
    assert by_id["2005"]["kind"] == "compilation"
    assert by_id["2004"]["kind"] == "ep"
    assert by_id["2002"]["deluxe"] is True
    assert by_id["2002"]["immersive"] is True
    for row in rows:
        assert {"explicit", "quality", "immersive", "deluxe", "track_count", "date"} <= set(
            row
        )


def test_discography_calls_on_page_after_each_fetched_page() -> None:
    class PagedArtist:
        def __init__(self) -> None:
            self.calls: dict[str, list[int]] = {}

        def _page(
            self, name: str, items: list[FakeAlbum], limit: int | None, offset: int
        ) -> list[FakeAlbum]:
            self.calls.setdefault(name, []).append(offset)
            del limit
            return items[offset : offset + 1]

        def get_albums(self, limit: int | None = None, offset: int = 0) -> list[FakeAlbum]:
            return self._page(
                "get_albums",
                [FakeAlbum("2001", "First Album"), FakeAlbum("2002", "Second Album")],
                limit,
                offset,
            )

        def get_ep_singles(
            self, limit: int | None = None, offset: int = 0
        ) -> list[FakeAlbum]:
            return self._page(
                "get_ep_singles",
                [FakeAlbum("2003", "Single One", kind="SINGLE")],
                limit,
                offset,
            )

        def get_other(self, limit: int | None = None, offset: int = 0) -> list[FakeAlbum]:
            return self._page(
                "get_other", [FakeAlbum("2004", "Appears On")], limit, offset
            )

    class PagedSession(FakeCatalogSession):
        def __init__(self, artist: PagedArtist) -> None:
            super().__init__()
            self._paged_artist = artist

        def artist(self, artist_id: str) -> Any:
            return self._paged_artist

    artist = PagedArtist()
    provider = TidalSourceProvider(PagedSession(artist))
    pages: list[int] = []
    provider.discography("1001", on_page=lambda: pages.append(1))
    expected = sum(len(offsets) for offsets in artist.calls.values())
    assert expected == 3 + 2 + 2
    assert pages == [1] * expected

    fake_pages: list[int] = []
    fake = FakeSourceProvider()
    fake.discography("1001", on_page=lambda: fake_pages.append(1))
    assert fake_pages == [1]


def test_cdn_download_records_429_and_checks_pause(
    tmp_path: Path, public_dns: None, database_url: str
) -> None:
    from musicbuddy.core.settings_store import AppSettings

    engine = create_engine_from_url(database_url)
    target = tmp_path / "cdn-rate-limit.flac"
    part = target.with_name(f".{target.name}.part")
    sidecar = target.with_name(f".{target.name}.part.json")
    part.write_bytes(b"PART")
    sidecar.write_text(
        json.dumps({"url_identity": '"v1"', "bytes": 4}), encoding="utf-8"
    )
    url = "https://sp-pr-fa.audio.tidal.com/rate-limited.flac"
    manifest = FakeManifest(urls=[url])
    session = FakeDownloadSession(FakeStream(manifest))
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                429, headers={"Retry-After": "120"}, content=b"slow down"
            )
        )
    )
    try:
        provider = TidalSourceProvider(
            session,
            http_client=client,
            engine=engine,
            app_settings=AppSettings(),
        )
        assert provider._session is session
        with pytest.raises(ProviderBlocked) as excinfo:
            provider.download("3001", target)
        assert excinfo.value.provider == "tidal"
        assert excinfo.value.until > datetime.now(UTC)
        assert part.read_bytes() == b"PART"
        assert json.loads(sidecar.read_text(encoding="utf-8")) == {
            "url_identity": '"v1"',
            "bytes": 4,
        }
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.last_error == "HTTP 429"
            assert state.backoff_until is not None
            delay = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 110 <= delay <= 125
            state.paused_until = datetime.now(UTC) + timedelta(hours=6)
            db.commit()

        seen: list[str] = []

        def paused_handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, content=b"SHOULD-NOT-FETCH")

        client2 = httpx.Client(transport=httpx.MockTransport(paused_handler))
        try:
            provider2 = TidalSourceProvider(
                session,
                http_client=client2,
                engine=engine,
                app_settings=AppSettings(),
            )
            with pytest.raises(ProviderBlocked) as excinfo2:
                provider2.download("3001", target, on_bytes=lambda n: None)
            assert excinfo2.value.provider == "tidal"
            assert excinfo2.value.until > datetime.now(UTC)
            assert seen == []
            assert part.read_bytes() == b"PART"
            assert sidecar.exists()
        finally:
            client2.close()
    finally:
        client.close()
        engine.dispose()


class _HttpLoadSession:
    """Fake tidalapi Session whose load_oauth_session calls GET /sessions."""

    def __init__(self, adapter: BaseAdapter) -> None:
        self.token_type: str | None = None
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.expiry_time: datetime | None = None
        self.is_pkce = True
        self.session_id: str | None = None
        self.country_code: str | None = None
        self.request_session = requests.Session()
        self.request_session.mount("https://api.tidal.com/", adapter)

    def load_oauth_session(
        self,
        token_type: str,
        access_token: str,
        refresh_token: str | None = None,
        expiry_time: datetime | str | None = None,
        is_pkce: bool | None = True,
    ) -> bool:
        self.token_type = token_type
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expiry_time = expiry_time if isinstance(expiry_time, datetime) else None
        self.is_pkce = bool(is_pkce)
        response = self.request_session.get("https://api.tidal.com/v2/sessions")
        payload = response.json()
        self.session_id = str(payload["sessionId"])
        self.country_code = str(payload["countryCode"])
        return True


def test_source_for_adapter_active_during_session_load_records_429(
    settings_factory: Any,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    holder: dict[str, Any] = {}

    def handler(request: Any) -> tuple[int, dict[str, str], str]:
        holder["request_url"] = str(request.url)
        return 429, {"Content-Type": "application/json", "Retry-After": "120"}, "{}"

    adapter = FakeRequestsAdapter(handler)

    def new_session() -> _HttpLoadSession:
        session = _HttpLoadSession(adapter)
        holder["session"] = session
        return session

    monkeypatch.setattr(tidal_provider, "_new_tidal_session", new_session)
    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "load-access",
                            "refresh_token": "load-refresh",
                            "expiry_time": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            with pytest.raises(ProviderBlocked) as excinfo:
                source_for(db, settings)
            assert excinfo.value.provider == "tidal"
            assert excinfo.value.until > datetime.now(UTC)
        assert holder["request_url"] == "https://api.tidal.com/v2/sessions"
        assert len(adapter.requests) == 1
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.last_error == "HTTP 429"
            assert state.backoff_until is not None
            delay = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 110 <= delay <= 125
            from musicbuddy.db.music import RateBucket

            assert db.get(RateBucket, "api.tidal.com") is not None
    finally:
        session = holder.get("session")
        if session is not None:
            session.request_session.close()
        engine.dispose()


def test_metadata_adapter_429_raises_blocked_and_records(
    database_url: str,
) -> None:
    from musicbuddy.core.settings_store import AppSettings

    engine = create_engine_from_url(database_url)

    def handler(request: Any) -> tuple[int, dict[str, str], str]:
        return 429, {"Content-Type": "application/json", "Retry-After": "30"}, "{}"

    adapter = FakeRequestsAdapter(handler)
    session = HttpCatalogSession(adapter)
    try:
        provider = TidalSourceProvider(
            session, engine=engine, app_settings=AppSettings()
        )
        with pytest.raises(ProviderBlocked) as excinfo:
            provider.discography("1001")
        assert excinfo.value.provider == "tidal"
        assert excinfo.value.until > datetime.now(UTC)
        assert len(adapter.requests) == 1
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.last_error == "HTTP 429"
            assert state.backoff_until is not None
    finally:
        session.request_session.close()
        engine.dispose()


def test_admit_rechecks_block_after_waiting_for_bucket_token(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from musicbuddy.core.settings_store import AppSettings

    engine = create_engine_from_url(database_url)

    class NeverReachedSession(FakeCatalogSession):
        def __init__(self) -> None:
            super().__init__()
            self.artist_calls = 0

        def artist(self, artist_id: str) -> FakeArtist:
            self.artist_calls += 1
            return self.artist_id

    def fake_acquire(engine_arg: Any, host: str, **kwargs: Any) -> None:
        del engine_arg, host, kwargs
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            if state is None:
                state = ProviderState(provider="tidal")
                db.add(state)
            state.paused_until = datetime.now(UTC) + timedelta(hours=1)
            db.commit()

    monkeypatch.setattr(tidal_provider.limiter, "acquire", fake_acquire)
    session = NeverReachedSession()
    try:
        provider = TidalSourceProvider(
            session, engine=engine, app_settings=AppSettings()
        )
        with pytest.raises(ProviderBlocked) as excinfo:
            provider.discography("1001")
        assert excinfo.value.provider == "tidal"
        assert excinfo.value.until > datetime.now(UTC)
        assert session.artist_calls == 0
    finally:
        engine.dispose()


def test_provider_blocked_propagates_from_album_and_discography() -> None:
    until = datetime.now(UTC) + timedelta(hours=1)

    class BlockedTracksAlbum(FakeAlbum):
        def tracks(self, limit: int | None = None, offset: int = 0) -> list[Any]:
            raise ProviderBlocked("tidal", until)

    class BlockedAlbumSession(FakeCatalogSession):
        def album(self, album_id: str) -> FakeAlbum:
            return BlockedTracksAlbum(
                "2001", "Blocked Album", num_tracks=2, tracks=[]
            )

    with pytest.raises(ProviderBlocked) as album_exc:
        TidalSourceProvider(BlockedAlbumSession()).album("2001")
    assert album_exc.value.until == until

    class BlockedAlbumsArtist(FakeArtist):
        def get_albums(
            self, limit: int | None = None, offset: int = 0
        ) -> list[Any]:
            raise ProviderBlocked("tidal", until)

    class BlockedArtistSession(FakeCatalogSession):
        def artist(self, artist_id: str) -> Any:
            return BlockedAlbumsArtist("1001", "Artist One")

    with pytest.raises(ProviderBlocked) as discography_exc:
        TidalSourceProvider(BlockedArtistSession()).discography("1001")
    assert discography_exc.value.until == until


def test_token_rotation_commits_separately_from_caller_transaction(
    settings_factory: Any,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    marker_key = "tidal:uncommitted-marker"
    try:
        with factory() as db:
            db.add(
                Link(
                    key=DOWNLOAD_LINK_KEY,
                    user_id=1,
                    secret=encode_tokens(
                        {
                            "token_type": "Bearer",
                            "access_token": "old-access",
                            "refresh_token": "old-refresh",
                            "expiry_time": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            db.add(
                Link(
                    key=marker_key,
                    user_id=1,
                    secret="uncommitted-marker-secret",
                    extra={},
                )
            )
            db.flush()
            fake_session = FakeCatalogSession(mutate_on_search=True)
            monkeypatch.setattr(
                tidal_provider,
                "create_tidal_session",
                lambda tokens, **kwargs: fake_session,
            )
            provider = source_for(db, settings)
            assert provider.search("echo")["artists"] == [
                {"id": "1001", "name": "Artist One"}
            ]
            with psycopg.connect(database_url) as conn:
                secret = conn.execute(
                    "SELECT secret FROM links WHERE key = %s",
                    (DOWNLOAD_LINK_KEY,),
                ).fetchone()[0]
                marker_count = conn.execute(
                    "SELECT count(*) FROM links WHERE key = %s",
                    (marker_key,),
                ).fetchone()[0]
            tokens = decode_tokens(secret, settings)
            assert tokens["access_token"] == "new-access"
            assert tokens["refresh_token"] == "rotated-refresh"
            assert marker_count == 0
            assert db.query(Link).filter(Link.key == marker_key).one() is not None
    finally:
        engine.dispose()


def test_catalog_api_maps_provider_blocked_to_503_with_retry_after(
    app: Any, client: TestClient
) -> None:
    until = datetime.now(UTC) + timedelta(seconds=120)

    class BlockedProvider:
        def search(self, q: str) -> dict[str, Any]:
            raise ProviderBlocked("tidal", until)

        def discography(self, artist_id: str) -> list[dict[str, Any]]:
            raise ProviderBlocked("tidal", until)

    app.state.tidal_source_factory = lambda db, settings: BlockedProvider()
    _admin_login(client)
    response = client.get("/api/catalog?q=echo")
    assert response.status_code == 503
    assert response.json()["detail"] == f"TIDAL is paused until {until.isoformat()}"
    retry_after = int(response.headers["Retry-After"])
    assert 110 <= retry_after <= 120
    albums = client.get("/api/catalog/artists/1001/albums")
    assert albums.status_code == 503
    assert int(albums.headers["Retry-After"]) >= 1


def test_fetch_tidal_artwork_uses_limiter_boundary(
    settings_factory: Any,
    database_url: str,
    public_dns: None,
) -> None:
    import respx

    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    url = "https://resources.tidal.com/images/x/640.jpg"
    try:
        with factory() as db:
            db.add(
                ProviderState(
                    provider="tidal",
                    paused_until=datetime.now(UTC) + timedelta(hours=1),
                )
            )
            db.commit()
            with pytest.raises(ProviderBlocked):
                tidal_provider.fetch_tidal_artwork(db, settings, url, max_bytes=1024)
            state = db.get(ProviderState, "tidal")
            assert state is not None
            state.paused_until = None
            db.commit()
        with respx.mock(assert_all_called=False) as mock:
            mock.get(url).mock(return_value=httpx.Response(200, content=b"ART"))
            rate_limited_url = "https://resources.tidal.com/images/y/640.jpg"
            mock.get(rate_limited_url).mock(
                return_value=httpx.Response(429, headers={"Retry-After": "30"})
            )
            with factory() as db:
                body = tidal_provider.fetch_tidal_artwork(
                    db, settings, url, max_bytes=1024
                )
                assert body == b"ART"
                with pytest.raises(ProviderBlocked) as excinfo:
                    tidal_provider.fetch_tidal_artwork(
                        db, settings, rate_limited_url, max_bytes=1024
                    )
                assert excinfo.value.provider == "tidal"
                assert excinfo.value.until > datetime.now(UTC)
        with factory() as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.last_error == "HTTP 429"
            assert state.backoff_until is not None
    finally:
        engine.dispose()


def test_fetch_tidal_artwork_admits_every_redirect_hop(
    settings_factory: Any,
    database_url: str,
    public_dns: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import respx

    settings = _auth_settings(settings_factory)
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    calls: list[str] = []

    def fake_acquire(engine_arg: Any, host: str, **kwargs: Any) -> None:
        del engine_arg, kwargs
        calls.append(host)

    monkeypatch.setattr(tidal_provider.limiter, "acquire", fake_acquire)
    start = "https://resources.tidal.com/images/hop/start.jpg"
    middle = "https://resources.tidal.com/images/hop/middle.jpg"
    final = "https://resources.tidal.com/images/hop/final.jpg"
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get(start).mock(
                return_value=httpx.Response(302, headers={"Location": middle})
            )
            mock.get(middle).mock(
                return_value=httpx.Response(301, headers={"Location": final})
            )
            mock.get(final).mock(return_value=httpx.Response(200, content=b"ART"))
            with factory() as db:
                body = tidal_provider.fetch_tidal_artwork(
                    db, settings, start, max_bytes=1024
                )
                assert body == b"ART"
        assert calls == ["api.tidal.com", "api.tidal.com", "api.tidal.com"]
    finally:
        engine.dispose()


def test_provider_download_on_bytes_abort_keeps_partial_and_sidecar(
    tmp_path: Path, public_dns: None
) -> None:
    class AbortTransfer(Exception):
        pass

    class ChunkStream(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            yield b"ABC"
            yield b"DEF"
            yield b"GHI"

        def close(self) -> None:
            return None

    url = "https://sp-pr-fa.audio.tidal.com/on-bytes.flac"
    target = tmp_path / "on-bytes.flac"
    manifest = FakeManifest(urls=[url])
    session = FakeDownloadSession(FakeStream(manifest))
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"ETag": '"v1"'}, stream=ChunkStream()
            )
        )
    )
    counts: list[int] = []

    def abort_on_second(count: int) -> None:
        counts.append(count)
        if len(counts) == 2:
            raise AbortTransfer("stop provider download")

    try:
        provider = TidalSourceProvider(session, http_client=client)
        with pytest.raises(AbortTransfer, match="stop provider download"):
            provider.download("3001", target, on_bytes=abort_on_second)
    finally:
        client.close()
    part = target.with_name(f".{target.name}.part")
    sidecar = target.with_name(f".{target.name}.part.json")
    assert counts == [3, 3]
    assert part.read_bytes() == b"ABC"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "url_identity": '"v1"',
        "bytes": 3,
    }
    assert not target.exists()
