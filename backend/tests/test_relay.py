"""Tests for Last.fm/ListenBrainz relay providers, API links and relay jobs (INT-18)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from conftest import bootstrap_login, get_csrf, mutation_headers
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core import limiter
from musicbuddy.core.config import Settings
from musicbuddy.core.security import (
    decrypt_secret,
    encrypt_secret,
    generate_token,
    hash_token,
    utcnow,
)
from musicbuddy.db.listening import Listen, RelayOutbox
from musicbuddy.db.models import User, UserSession
from musicbuddy.db.music import Job, Link, Notification
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import relay as relay_jobs
from musicbuddy.main import create_app
from musicbuddy.providers.lastfm import (
    LastfmClient,
    LastfmError,
    LastfmInvalidSession,
    ScrobbleAck,
    ScrobbleResult,
    api_signature,
    build_auth_url,
)
from musicbuddy.providers.lastfm.fake import FakeLastfmProvider
from musicbuddy.providers.listenbrainz import (
    FakeListenBrainzProvider,
    ListenBrainzClient,
    ListenBrainzProviderError,
)
from musicbuddy.providers.listenbrainz import relay_provider_for as listenbrainz_relay_provider_for


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def add_user(db: Session, name: str = "Listener", role: str = "member") -> User:
    user = User(
        name=name,
        role=role,
        theme="system",
        auth_source="bootstrap",
        username=name.lower(),
    )
    db.add(user)
    db.flush()
    return user


def make_running_job(
    db: Session,
    *,
    kind: str = "relay_listens",
    payload: dict[str, Any] | None = None,
    claim_token: str = "claim-1",
) -> Job:
    job = Job(
        kind=kind,
        user_id=None,
        status="running",
        priority=0,
        payload=payload or {},
        extra={},
        progress=0,
        attempts=0,
        claim_token=claim_token,
        started_at=utcnow(),
        heartbeat_at=utcnow(),
        next_run=utcnow(),
    )
    db.add(job)
    db.commit()
    return job


def add_listens_with_outbox(
    db: Session,
    *,
    user_id: int,
    target: str,
    count: int,
    start: datetime | None = None,
) -> list[Listen]:
    base = start or datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    listens = [
        Listen(
            user_id=user_id,
            server_account_id=None,
            listened_at=base + timedelta(seconds=index),
            duration_ms=200_000,
            played_ms=None,
            source="plex_webhook",
            client="plexamp",
            artist_name="Artist",
            track_name=f"Track {index}",
            release_name="Album",
            artist_mbids=[],
            match_status="pending",
            sources=["plex_webhook"],
            extra={},
        )
        for index in range(count)
    ]
    db.add_all(listens)
    db.flush()
    db.add_all(
        [
            RelayOutbox(
                listen_id=int(listen.id),
                user_id=user_id,
                target=target,
                state="pending",
                attempts=0,
            )
            for listen in listens
        ]
    )
    db.commit()
    return listens


def add_relay_link(
    db: Session,
    settings: Settings,
    *,
    user_id: int,
    target: str,
    token: str,
    username: str = "linked-user",
) -> Link:
    row = Link(
        key=f"relay:{target}:{user_id}",
        user_id=user_id,
        secret=encrypt_secret(token, settings.app_key),
        extra={"username": username},
    )
    db.add(row)
    db.commit()
    return row


def test_lastfm_signature_known_vector_and_auth_url() -> None:
    assert (
        api_signature(
            {
                "api_key": "abc123",
                "method": "auth.getSession",
                "token": "tok-1",
                "format": "json",
                "api_sig": "ignored",
                "empty": None,
            },
            "s3cr3t",
        )
        == "d70caf80d9251cc711eaf5087907ea50"
    )

    url = build_auth_url("my-key", "http://127.0.0.1/auth/lastfm/callback")
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "www.last.fm"
    assert parts.path == "/api/auth/"
    query = parse_qs(parts.query)
    assert query == {
        "api_key": ["my-key"],
        "cb": ["http://127.0.0.1/auth/lastfm/callback"],
    }


def test_lastfm_client_session_scrobble_and_invalid_session() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            query = parse_qs(request.url.query.decode("utf-8"))
            assert request.url.path == "/2.0/"
            assert query["method"] == ["auth.getSession"]
            assert query["token"] == ["tok-1"]
            assert query["api_key"] == ["key"]
            assert query["format"] == ["json"]
            expected_params = {
                "api_key": "key",
                "method": "auth.getSession",
                "token": "tok-1",
            }
            payload = "".join(
                f"{name}{expected_params[name]}" for name in sorted(expected_params)
            )
            expected_sig = hashlib.md5(
                (payload + "secret").encode("utf-8")
            ).hexdigest()
            assert query["api_sig"] == [expected_sig]
            return httpx.Response(
                200, json={"session": {"key": "session-key", "name": "LastfmUser"}}
            )
        form = parse_qs(request.content.decode("utf-8"))
        assert request.headers["content-type"].startswith(
            "application/x-www-form-urlencoded"
        )
        assert form["method"] == ["track.scrobble"]
        assert form["sk"] == ["session-key"]
        assert form["format"] == ["json"]
        assert form["artist[0]"] == ["Artist One"]
        assert form["track[0]"] == ["Track One"]
        assert form["timestamp[0]"] == ["1700000000"]
        assert form["album[0]"] == ["Album One"]
        assert form["artist[1]"] == ["Artist Two"]
        assert form["timestamp[1]"] == ["1700000100"]
        unsigned = {
            key: values[0]
            for key, values in form.items()
            if key not in ("api_sig", "format")
        }
        payload = "".join(
            f"{name}{unsigned[name]}" for name in sorted(unsigned)
        )
        expected_sig = hashlib.md5((payload + "secret").encode("utf-8")).hexdigest()
        assert form["api_sig"] == [expected_sig]
        return httpx.Response(
            200,
            json={"scrobbles": {"@attr": {"accepted": 2, "ignored": 0}}},
        )

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = LastfmClient(
        api_key="key",
        api_secret="secret",
        client=transport_client,
    )
    try:
        assert client.get_session("tok-1") == ("session-key", "LastfmUser")
        client.scrobble(
            "session-key",
            [
                {
                    "artist": "Artist One",
                    "track": "Track One",
                    "album": "Album One",
                    "timestamp": 1_700_000_000,
                },
                {"artist": "Artist Two", "track": "Track Two", "timestamp": 1_700_000_100},
            ],
        )
    finally:
        transport_client.close()

    assert len(requests) == 2

    invalid_handler = httpx.MockTransport(
        lambda request: httpx.Response(
            200, json={"error": 9, "message": "Invalid session key"}
        )
    )
    invalid_client = LastfmClient(
        api_key="key",
        api_secret="secret",
        client=httpx.Client(transport=invalid_handler),
    )
    try:
        with pytest.raises(LastfmInvalidSession):
            invalid_client.scrobble(
                "bad-key",
                [{"artist": "A", "track": "T", "timestamp": 1}],
            )
        with pytest.raises(LastfmError):
            invalid_client.scrobble(
                "bad-key",
                [{"artist": "A", "track": "T", "timestamp": index} for index in range(51)],
            )
    finally:
        invalid_client._client.close()  # type: ignore[attr-defined]


def test_lastfm_client_429_blocks_before_next_request(db: Session) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, headers={"Retry-After": "60"}, json={})

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = LastfmClient(
        api_key="key",
        api_secret="secret",
        client=transport_client,
        db=db,
    )
    try:
        with pytest.raises(limiter.ProviderBlocked) as exc:
            client.get_session("tok")
        assert exc.value.provider == "lastfm"
        with pytest.raises(limiter.ProviderBlocked):
            client.get_session("tok-2")
        assert calls["count"] == 1
    finally:
        transport_client.close()


def test_listenbrainz_validate_and_submit_via_http() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("Authorization")
        if request.url.path == "/1/validate-token":
            assert request.method == "GET"
            if authorization == "Token good":
                return httpx.Response(200, json={"valid": True, "user_name": "alice"})
            if authorization == "Token false":
                return httpx.Response(200, json={"valid": False})
            return httpx.Response(401, json={"valid": False})
        assert request.url.path == "/1/submit-listens"
        assert request.method == "POST"
        assert authorization == "Token good"
        payload = json.loads(request.content)
        calls.append((str(payload["listen_type"]), payload))
        return httpx.Response(200, json={"status": "ok"})

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = ListenBrainzClient(client=transport_client, base_url="https://api.listenbrainz.org")
    listens = [
        {
            "listened_at": 1_700_000_000,
            "track_metadata": {"artist_name": "A", "track_name": "T1"},
        },
        {
            "listened_at": 1_700_000_100,
            "track_metadata": {"artist_name": "A", "track_name": "T2"},
        },
    ]
    try:
        assert client.validate_token("good") == "alice"
        assert client.validate_token("false") is None
        assert client.validate_token("bad") is None
        client.submit_listens("good", listens, listen_type="single")
        assert [kind for kind, _ in calls] == ["single", "single"]
        assert [len(payload["payload"]) for _, payload in calls] == [1, 1]
        calls.clear()
        client.submit_listens("good", listens, listen_type="import")
        assert [kind for kind, _ in calls] == ["import"]
        assert len(calls[0][1]["payload"]) == 2
        with pytest.raises(ListenBrainzProviderError):
            client.submit_listens("good", listens * 501, listen_type="import")
    finally:
        transport_client.close()


def test_listenbrainz_client_429_blocks_and_provider_factory(db: Session) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, json={})

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = ListenBrainzClient(client=transport_client, db=db)
    try:
        with pytest.raises(limiter.ProviderBlocked) as exc:
            client.validate_token("tok")
        assert exc.value.provider == "listenbrainz"
        with pytest.raises(limiter.ProviderBlocked):
            client.validate_token("tok")
        assert calls["count"] == 1
    finally:
        transport_client.close()

    demo_settings = Settings(demo_mode=True)
    assert isinstance(listenbrainz_relay_provider_for(demo_settings), FakeListenBrainzProvider)


def _make_app(settings_factory: Any, fake_provider: Any, **overrides: Any) -> Any:
    settings = settings_factory(**overrides)
    return create_app(settings, plex_provider=fake_provider)


def test_relay_api_lastfm_connect_callback_and_status(
    settings_factory: Any,
    fake_provider: Any,
) -> None:
    app = _make_app(
        settings_factory,
        fake_provider,
        lastfm_api_key="key",
        lastfm_api_secret="secret",
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/2.0/"
        return httpx.Response(
            200, json={"session": {"key": "session-key", "name": "LastfmUser"}}
        )

    lastfm_http = httpx.Client(transport=httpx.MockTransport(handler))
    app.state.lastfm_http_client = lastfm_http
    try:
        with TestClient(app) as client:
            login = bootstrap_login(client)
            assert login.status_code == 200, login.text
            csrf = get_csrf(client)
            user_id = int(client.get("/api/session").json()["user"]["id"])

            status = client.get("/api/relay")
            assert status.status_code == 200
            assert status.json() == {
                "lastfm": {
                    "configured": True,
                    "linked": False,
                    "username": None,
                },
                "listenbrainz": {"linked": False, "username": None},
            }

            no_csrf = client.post("/api/relay/lastfm/connect")
            assert no_csrf.status_code == 403

            connect = client.post(
                "/api/relay/lastfm/connect", headers=mutation_headers(csrf)
            )
            assert connect.status_code == 200, connect.text
            url = connect.json()["url"]
            parts = urlsplit(url)
            assert parts.scheme == "https"
            assert parts.netloc == "www.last.fm"
            query = parse_qs(parts.query)
            assert query["api_key"] == ["key"]
            callback_url = query["cb"][0]
            assert callback_url.startswith("http://127.0.0.1/auth/lastfm/callback?state=")
            state = parse_qs(urlsplit(callback_url).query)["state"][0]
            with app.state.session_factory() as db:
                state_row = db.scalar(
                    select(Link).where(
                        Link.key == f"lastfm_state:{hash_token(state)}"
                    )
                )
                assert state_row is not None
                assert state_row.user_id == user_id
                assert state_row.secret == hash_token(state)
                assert state_row.extra["session_id"]
                assert state_row.extra["expires_at"]

            callback = client.get(
                f"/auth/lastfm/callback?token=auth-token&state={state}",
                follow_redirects=False,
            )
            assert callback.status_code == 302
            assert callback.headers["location"] == "/settings"
            assert len(requests) == 1
            callback_query = parse_qs(requests[0].url.query.decode("utf-8"))
            assert callback_query["token"] == ["auth-token"]
            assert callback_query["method"] == ["auth.getSession"]

            with app.state.session_factory() as db:
                link = db.scalar(
                    select(Link).where(Link.key == f"relay:lastfm:{user_id}")
                )
                assert link is not None
                assert decrypt_secret(link.secret, app.state.settings.app_key) == (
                    "session-key"
                )
                assert link.extra == {"username": "LastfmUser"}
                assert (
                    db.scalar(
                        select(Link).where(
                            Link.key == f"lastfm_state:{hash_token(state)}"
                        )
                    )
                    is None
                )

            after = client.get("/api/relay")
            assert after.json()["lastfm"] == {
                "configured": True,
                "linked": True,
                "username": "LastfmUser",
            }

            unauthenticated = TestClient(app)
            no_session = unauthenticated.get(
                "/auth/lastfm/callback?token=auth-token",
                follow_redirects=False,
            )
            assert no_session.status_code == 401
    finally:
        lastfm_http.close()


def _lastfm_test_app(
    settings_factory: Any, fake_provider: Any
) -> tuple[Any, list[httpx.Request]]:
    app = _make_app(
        settings_factory,
        fake_provider,
        lastfm_api_key="key",
        lastfm_api_secret="secret",
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, json={"session": {"key": "session-key", "name": "LastfmUser"}}
        )

    app.state.lastfm_http_client = httpx.Client(transport=httpx.MockTransport(handler))
    return app, requests


def _connect_lastfm_state(client: TestClient, csrf: str) -> str:
    response = client.post(
        "/api/relay/lastfm/connect", headers=mutation_headers(csrf)
    )
    assert response.status_code == 200, response.text
    callback_url = parse_qs(urlsplit(response.json()["url"]).query)["cb"][0]
    return parse_qs(urlsplit(callback_url).query)["state"][0]


def _session_client(app: Any, user_id: int) -> TestClient:
    token = generate_token(32)
    now = utcnow()
    with app.state.session_factory() as db:
        db.add(
            UserSession(
                user_id=user_id,
                token_hash=hash_token(token),
                last_seen_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
        db.commit()
    session_client = TestClient(app)
    session_client.cookies.set("mb_session", token)
    return session_client


def test_relay_api_lastfm_callback_rejects_missing_expired_and_reused_state(
    settings_factory: Any,
    fake_provider: Any,
) -> None:
    app, requests = _lastfm_test_app(settings_factory, fake_provider)
    try:
        with TestClient(app) as client:
            assert bootstrap_login(client).status_code == 200
            csrf = get_csrf(client)
            user_id = int(client.get("/api/session").json()["user"]["id"])

            missing = client.get(
                "/auth/lastfm/callback?token=auth-token",
                follow_redirects=False,
            )
            assert missing.status_code == 302
            assert missing.headers["location"] == "/settings?relay_error=lastfm"
            assert requests == []

            expired_state = _connect_lastfm_state(client, csrf)
            with app.state.session_factory() as db:
                row = db.scalar(
                    select(Link).where(
                        Link.key == f"lastfm_state:{hash_token(expired_state)}"
                    )
                )
                assert row is not None
                row.extra = {
                    **row.extra,
                    "expires_at": (
                        utcnow() - timedelta(minutes=1)
                    ).isoformat(),
                }
                db.commit()
            expired = client.get(
                f"/auth/lastfm/callback?token=auth-token&state={expired_state}",
                follow_redirects=False,
            )
            assert expired.status_code == 302
            assert expired.headers["location"] == "/settings?relay_error=lastfm"
            assert requests == []
            with app.state.session_factory() as db:
                assert (
                    db.scalar(
                        select(Link).where(
                            Link.key == f"lastfm_state:{hash_token(expired_state)}"
                        )
                    )
                    is None
                )
                assert (
                    db.scalar(
                        select(Link).where(
                            Link.key == f"relay:lastfm:{user_id}"
                        )
                    )
                    is None
                )
                db.add(
                    Link(
                        key="lastfm_state:stale",
                        user_id=user_id,
                        secret="stale",
                        extra={
                            "session_id": 1,
                            "expires_at": (
                                utcnow() - timedelta(hours=1)
                            ).isoformat(),
                        },
                    )
                )
                db.commit()

            state = _connect_lastfm_state(client, csrf)
            with app.state.session_factory() as db:
                assert (
                    db.scalar(
                        select(Link).where(Link.key == "lastfm_state:stale")
                    )
                    is None
                )
            callback = client.get(
                f"/auth/lastfm/callback?token=auth-token&state={state}",
                follow_redirects=False,
            )
            assert callback.status_code == 302
            assert callback.headers["location"] == "/settings"
            assert len(requests) == 1

            reused = client.get(
                f"/auth/lastfm/callback?token=other-token&state={state}",
                follow_redirects=False,
            )
            assert reused.status_code == 302
            assert reused.headers["location"] == "/settings?relay_error=lastfm"
            assert len(requests) == 1
            with app.state.session_factory() as db:
                link = db.scalar(
                    select(Link).where(Link.key == f"relay:lastfm:{user_id}")
                )
                assert link is not None
                assert decrypt_secret(link.secret, app.state.settings.app_key) == (
                    "session-key"
                )
    finally:
        app.state.lastfm_http_client.close()


def test_relay_api_lastfm_callback_rejects_other_user_and_session_state(
    settings_factory: Any,
    fake_provider: Any,
) -> None:
    app, requests = _lastfm_test_app(settings_factory, fake_provider)
    try:
        with TestClient(app) as client:
            assert bootstrap_login(client).status_code == 200
            csrf = get_csrf(client)
            user_id = int(client.get("/api/session").json()["user"]["id"])

            with app.state.session_factory() as db:
                other = User(
                    name="Other",
                    role="member",
                    theme="system",
                    auth_source="bootstrap",
                    username="other",
                )
                db.add(other)
                db.commit()
                other_user_id = int(other.id)

            other_state = _connect_lastfm_state(client, csrf)
            other_client = _session_client(app, other_user_id)
            other_response = other_client.get(
                f"/auth/lastfm/callback?token=auth-token&state={other_state}",
                follow_redirects=False,
            )
            assert other_response.status_code == 302
            assert other_response.headers["location"] == "/settings?relay_error=lastfm"
            assert requests == []

            other_session_state = _connect_lastfm_state(client, csrf)
            other_session_client = _session_client(app, user_id)
            other_session_response = other_session_client.get(
                f"/auth/lastfm/callback?token=auth-token&state={other_session_state}",
                follow_redirects=False,
            )
            assert other_session_response.status_code == 302
            assert (
                other_session_response.headers["location"]
                == "/settings?relay_error=lastfm"
            )
            assert requests == []
            with app.state.session_factory() as db:
                assert (
                    db.scalar(
                        select(Link).where(Link.key == f"relay:lastfm:{user_id}")
                    )
                    is None
                )
                assert (
                    db.scalar(
                        select(Link).where(
                            Link.key
                            == f"lastfm_state:{hash_token(other_state)}"
                        )
                    )
                    is None
                )
                assert (
                    db.scalar(
                        select(Link).where(
                            Link.key
                            == f"lastfm_state:{hash_token(other_session_state)}"
                        )
                    )
                    is None
                )

            state = _connect_lastfm_state(client, csrf)
            callback = client.get(
                f"/auth/lastfm/callback?token=auth-token&state={state}",
                follow_redirects=False,
            )
            assert callback.status_code == 302
            assert callback.headers["location"] == "/settings"
            assert len(requests) == 1
            with app.state.session_factory() as db:
                assert (
                    db.scalar(
                        select(Link).where(Link.key == f"relay:lastfm:{user_id}")
                    )
                    is not None
                )
    finally:
        app.state.lastfm_http_client.close()


def test_relay_api_lastfm_callback_state_is_consumed_atomically(
    settings_factory: Any,
    fake_provider: Any,
) -> None:
    app = _make_app(
        settings_factory,
        fake_provider,
        lastfm_api_key="key",
        lastfm_api_secret="secret",
    )
    requests: list[httpx.Request] = []
    requests_lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        with requests_lock:
            requests.append(request)
        time.sleep(0.05)
        return httpx.Response(
            200, json={"session": {"key": "session-key", "name": "LastfmUser"}}
        )

    app.state.lastfm_http_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with TestClient(app) as client:
            assert bootstrap_login(client).status_code == 200
            csrf = get_csrf(client)
            user_id = int(client.get("/api/session").json()["user"]["id"])
            session_cookie = client.cookies.get("mb_session")
            assert session_cookie
            state = _connect_lastfm_state(client, csrf)
            barrier = threading.Barrier(2)
            results: list[tuple[int, str | None]] = []
            results_lock = threading.Lock()

            def callback() -> None:
                thread_client = TestClient(app)
                thread_client.cookies.set("mb_session", session_cookie)
                try:
                    barrier.wait(timeout=10)
                    response = thread_client.get(
                        f"/auth/lastfm/callback?token=auth-token&state={state}",
                        follow_redirects=False,
                    )
                finally:
                    thread_client.close()
                with results_lock:
                    results.append(
                        (response.status_code, response.headers.get("location"))
                    )

            threads = [threading.Thread(target=callback) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
            assert not any(thread.is_alive() for thread in threads)
            assert len(requests) == 1
            assert all(status == 302 for status, _ in results)
            assert sorted(location for _, location in results) == [
                "/settings",
                "/settings?relay_error=lastfm",
            ]
            with app.state.session_factory() as db:
                assert (
                    db.scalar(
                        select(Link).where(Link.key == f"relay:lastfm:{user_id}")
                    )
                    is not None
                )
                assert (
                    db.scalar(
                        select(Link).where(
                            Link.key == f"lastfm_state:{hash_token(state)}"
                        )
                    )
                    is None
                )
    finally:
        app.state.lastfm_http_client.close()


def test_relay_api_lastfm_unconfigured_and_listenbrainz_link_delete(
    settings_factory: Any,
    fake_provider: Any,
) -> None:
    unconfigured_app = _make_app(settings_factory, fake_provider)
    with TestClient(unconfigured_app) as client:
        login = bootstrap_login(client)
        assert login.status_code == 200
        csrf = get_csrf(client)
        response = client.post(
            "/api/relay/lastfm/connect", headers=mutation_headers(csrf)
        )
        assert response.status_code == 409
        assert response.json()["detail"] == "Last.fm isn't configured on this server"
        assert client.get("/api/relay").json()["lastfm"]["configured"] is False

    app = _make_app(settings_factory, fake_provider)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/1/validate-token"
        if request.headers.get("Authorization") == "Token lb-token-good":
            return httpx.Response(200, json={"valid": True, "user_name": "lbuser"})
        return httpx.Response(200, json={"valid": False})

    lb_http = httpx.Client(transport=httpx.MockTransport(handler))
    app.state.listenbrainz_http_client = lb_http
    try:
        with TestClient(app) as client:
            login = bootstrap_login(client)
            assert login.status_code == 200
            csrf = get_csrf(client)
            headers = mutation_headers(csrf)
            user_id = int(client.get("/api/session").json()["user"]["id"])

            invalid = client.post(
                "/api/relay/listenbrainz",
                json={"token": "lb-token-bad"},
                headers=headers,
            )
            assert invalid.status_code == 400
            assert invalid.json()["detail"] == "ListenBrainz didn't accept that token"

            linked = client.post(
                "/api/relay/listenbrainz",
                json={"token": "lb-token-good"},
                headers=headers,
            )
            assert linked.status_code == 200, linked.text
            assert linked.json() == {"linked": True, "username": "lbuser"}

            with app.state.session_factory() as db:
                link = db.scalar(
                    select(Link).where(Link.key == f"relay:listenbrainz:{user_id}")
                )
                assert link is not None
                assert decrypt_secret(link.secret, app.state.settings.app_key) == (
                    "lb-token-good"
                )
                assert link.extra == {"username": "lbuser"}

            status = client.get("/api/relay")
            assert status.json()["listenbrainz"] == {
                "linked": True,
                "username": "lbuser",
            }

            deleted = client.delete(
                "/api/relay/listenbrainz", headers=headers
            )
            assert deleted.status_code == 200
            assert deleted.json() == {"ok": True}
            with app.state.session_factory() as db:
                assert (
                    db.scalar(
                        select(Link).where(
                            Link.key == f"relay:listenbrainz:{user_id}"
                        )
                    )
                    is None
                )

            again = client.delete("/api/relay/lastfm", headers=headers)
            assert again.status_code == 200
            assert again.json() == {"ok": True}
    finally:
        lb_http.close()


def test_relay_job_batches_lastfm_and_marks_sent(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="lastfm",
        token="lastfm-session",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=120)
    job = make_running_job(db)
    fake = FakeLastfmProvider()
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: fake
    )

    relay_jobs.handle(db, job, settings)

    assert [len(batch["tracks"]) for batch in fake.batches] == [50, 50, 20]
    assert all(batch["session_key"] == "lastfm-session" for batch in fake.batches)
    assert fake.batches[0]["tracks"][0]["artist"] == "Artist"
    assert isinstance(fake.batches[0]["tracks"][0]["timestamp"], int)
    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert len(rows) == 120
    assert all(row.state == "sent" for row in rows)
    assert all(row.attempts == 0 for row in rows)
    assert all(row.last_error is None for row in rows)
    assert all(row.next_attempt_at is None for row in rows)


def test_relay_job_batches_listenbrainz_single(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="listenbrainz",
        token="lb-token",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="listenbrainz", count=1001)
    job = make_running_job(db)
    fake = FakeListenBrainzProvider()
    monkeypatch.setattr(
        relay_jobs, "listenbrainz_provider_for", lambda settings, db: fake
    )

    relay_jobs.handle(db, job, settings)

    assert len(fake.submitted) == 1001
    assert [len(entry["listens"]) for entry in fake.submitted] == [1] * 1001
    assert all(entry["listen_type"] == "single" for entry in fake.submitted)
    assert all(entry["token"] == "lb-token" for entry in fake.submitted)
    assert [
        entry["listens"][0]["track_metadata"]["track_name"]
        for entry in fake.submitted
    ] == [f"Track {index}" for index in range(1001)]
    first = fake.submitted[0]["listens"][0]
    assert first["track_metadata"]["artist_name"] == "Artist"
    assert first["track_metadata"]["track_name"] == "Track 0"
    assert isinstance(first["listened_at"], int)
    states = set(db.scalars(select(RelayOutbox.state)).all())
    assert states == {"sent"}


def test_relay_job_missing_link_and_future_rows(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=2)
    # A future retry row must not be picked up.
    future_listen = Listen(
        user_id=int(user.id),
        server_account_id=None,
        listened_at=utcnow(),
        duration_ms=200_000,
        played_ms=None,
        source="plex_webhook",
        client="plexamp",
        artist_name="Future",
        track_name="Future Track",
        artist_mbids=[],
        match_status="pending",
        sources=["plex_webhook"],
        extra={},
    )
    db.add(future_listen)
    db.flush()
    db.add(
        RelayOutbox(
            listen_id=int(future_listen.id),
            user_id=int(user.id),
            target="listenbrainz",
            state="pending",
            attempts=0,
            next_attempt_at=utcnow() + timedelta(hours=1),
        )
    )
    db.commit()
    job = make_running_job(db)
    lastfm_fake = FakeLastfmProvider()
    lb_fake = FakeListenBrainzProvider()
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: lastfm_fake
    )
    monkeypatch.setattr(
        relay_jobs, "listenbrainz_provider_for", lambda settings, db: lb_fake
    )

    relay_jobs.handle(db, job, settings)

    assert lastfm_fake.calls == []
    assert lb_fake.submitted == []
    failed = db.scalars(
        select(RelayOutbox).where(RelayOutbox.target == "lastfm")
    ).all()
    assert len(failed) == 2
    assert all(row.state == "failed" for row in failed)
    assert all(row.last_error == "not linked" for row in failed)
    assert all(row.next_attempt_at is None for row in failed)
    future = db.scalar(
        select(RelayOutbox).where(RelayOutbox.target == "listenbrainz")
    )
    assert future is not None
    assert future.state == "pending"


def test_relay_job_failure_backoff_sanitizes_and_gives_up(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="lastfm",
        token="sk-secret-123",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=1)
    job = make_running_job(db)
    fake = FakeLastfmProvider(
        scrobble_error=RuntimeError(
            "boom sk-secret-123 https://ws.audioscrobbler.com/2.0/?api_key=abc "
            "Authorization: Bearer sk-secret-123"
        )
    )
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: fake
    )

    before = utcnow()
    relay_jobs.handle(db, job, settings)
    row = db.scalar(select(RelayOutbox))
    assert row is not None
    assert row.state == "pending"
    assert row.attempts == 1
    assert row.last_error is not None
    assert "sk-secret-123" not in row.last_error
    assert "api_key=abc" not in row.last_error
    assert len(row.last_error) <= 200
    assert row.next_attempt_at is not None
    attempt_at = row.next_attempt_at
    if attempt_at.tzinfo is None:
        attempt_at = attempt_at.replace(tzinfo=UTC)
    assert before + timedelta(seconds=100) <= attempt_at <= utcnow() + timedelta(
        seconds=150
    )

    row.next_attempt_at = utcnow() - timedelta(seconds=1)
    row.attempts = 9
    db.commit()
    relay_jobs.handle(db, job, settings)
    final = db.scalar(select(RelayOutbox))
    assert final is not None
    assert final.attempts == 10
    assert final.state == "failed"
    assert final.next_attempt_at is None


def test_relay_job_lastfm_invalid_session_unlinks_and_notifies(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="lastfm",
        token="stale-session",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=2)
    job = make_running_job(db)
    fake = FakeLastfmProvider(scrobble_error=LastfmInvalidSession("Invalid session key"))
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: fake
    )

    relay_jobs.handle(db, job, settings)

    rows = db.scalars(select(RelayOutbox)).all()
    assert len(rows) == 2
    assert all(row.state == "failed" for row in rows)
    assert all(row.last_error == "invalid session" for row in rows)
    assert all(row.next_attempt_at is None for row in rows)
    link = db.scalar(select(Link).where(Link.key == f"relay:lastfm:{user.id}"))
    assert link is None
    notifications = db.scalars(select(Notification)).all()
    assert len(notifications) == 1
    assert notifications[0].kind == "link_failed"
    assert notifications[0].user_id == user.id


def test_listen_import_job_stores_result_and_keeps_file(
    db: Session, settings: Settings, tmp_path: Any
) -> None:
    user = add_user(db)
    path = tmp_path / "history.csv"
    path.write_text(
        'Artist One,Album One,Track One,"31 Jan 2020 12:34"\n'
        'Artist Two,,Track Two,"01 Feb 2020 00:05"\n',
        encoding="utf-8",
    )
    job = make_running_job(
        db,
        kind="listen_import",
        payload={
            "path": str(path),
            "user_id": int(user.id),
            "format": "lastfm_csv",
        },
    )

    relay_jobs.handle(db, job, settings)

    assert path.exists()
    db.expire_all()
    stored = db.get(Job, int(job.id))
    assert stored is not None
    assert stored.extra["imported"] == 2
    assert stored.extra["skipped"] == 0
    assert stored.extra["duplicates"] == 0
    listens = db.scalars(select(Listen).order_by(Listen.listened_at)).all()
    assert len(listens) == 2
    assert all(row.source == "import_lastfm" for row in listens)
    assert all(row.client == "other" for row in listens)
    assert all(row.user_id == user.id for row in listens)
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0


# Per-request ListenBrainz accounting and Last.fm scrobble acks (SCR-06, INT-18)


def test_lastfm_client_scrobble_parses_ignored_messages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "scrobbles": {
                    "scrobble": [
                        {"ignoredMessage": {"code": "0", "#text": ""}},
                        {
                            "ignoredMessage": {
                                "code": "1",
                                "#text": "Timestamp too old",
                            }
                        },
                    ],
                    "@attr": {"accepted": 1, "ignored": 1},
                }
            },
        )

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = LastfmClient(
        api_key="key",
        api_secret="secret",
        client=transport_client,
    )
    try:
        result = client.scrobble(
            "session-key",
            [
                {"artist": "Artist One", "track": "Track One", "timestamp": 1},
                {"artist": "Artist Two", "track": "Track Two", "timestamp": 2},
            ],
        )
    finally:
        transport_client.close()

    assert result.accepted == 1
    assert result.ignored == 1
    assert result.complete is True
    assert [ack.status for ack in result.acks] == ["accepted", "ignored"]
    assert result.acks[1].code == "1"
    assert result.acks[1].message == "Timestamp too old"


def test_lastfm_client_scrobble_validates_ignored_codes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "scrobbles": {
                    "scrobble": [
                        {"ignoredMessage": {"code": 0, "#text": ""}},
                        {"ignoredMessage": {"code": 1, "#text": "Too old"}},
                        {"ignoredMessage": {"code": "99", "#text": "Too new"}},
                        {"ignoredMessage": {"code": ["1"], "#text": "List code"}},
                        {
                            "ignoredMessage": {
                                "code": {"nested": "1"},
                                "#text": "Dict code",
                            }
                        },
                        {"ignoredMessage": {"code": "abc", "#text": "Bad code"}},
                        {"ignoredMessage": {"code": True, "#text": "Bool code"}},
                        {"ignoredMessage": {"code": "100", "#text": "Too high"}},
                        {"ignoredMessage": {"code": -1, "#text": "Negative"}},
                    ],
                    "@attr": {"accepted": 1, "ignored": 8},
                }
            },
        )

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = LastfmClient(
        api_key="key",
        api_secret="secret",
        client=transport_client,
    )
    tracks = [
        {"artist": f"Artist {index}", "track": f"Track {index}", "timestamp": index}
        for index in range(9)
    ]
    try:
        result = client.scrobble("session-key", tracks)
    finally:
        transport_client.close()

    assert [ack.status for ack in result.acks] == [
        "accepted",
        "ignored",
        "ignored",
        "unknown",
        "unknown",
        "unknown",
        "unknown",
        "unknown",
        "unknown",
    ]
    assert result.accepted == 1
    assert result.ignored == 2
    assert result.unknown == 6
    assert result.acks[1].code == "1"
    assert result.acks[1].message == "Too old"
    assert result.acks[2].code == "99"
    assert result.acks[2].message == "Too new"
    assert result.complete is False


def test_lastfm_client_scrobble_requires_unambiguous_acknowledgement() -> None:
    responses = iter(
        [
            {"scrobbles": {"@attr": {"accepted": 2, "ignored": 0}}},
            {"scrobbles": {"@attr": {"accepted": 2}}},
            {"scrobbles": {"@attr": {"accepted": 2, "ignored": 1}}},
            {"scrobbles": {"@attr": {"accepted": 1, "ignored": 1}}},
            {"scrobbles": {}},
            {
                "scrobbles": {
                    "scrobble": [
                        {"ignoredMessage": {"code": "0", "#text": ""}},
                        {},
                    ]
                }
            },
            {
                "scrobbles": {
                    "scrobble": [
                        "not-a-dict",
                        {"ignoredMessage": {"code": None}},
                    ]
                }
            },
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = LastfmClient(
        api_key="key",
        api_secret="secret",
        client=transport_client,
    )
    tracks = [
        {"artist": "Artist One", "track": "Track One", "timestamp": 1},
        {"artist": "Artist Two", "track": "Track Two", "timestamp": 2},
    ]
    try:
        complete = client.scrobble("session-key", tracks)
        missing_ignored = client.scrobble("session-key", tracks)
        extra_ignored = client.scrobble("session-key", tracks)
        partial = client.scrobble("session-key", tracks)
        empty = client.scrobble("session-key", tracks)
        mixed_entries = client.scrobble("session-key", tracks)
        malformed_entries = client.scrobble("session-key", tracks)
    finally:
        transport_client.close()
    assert complete.complete is True
    assert complete.accepted == 2
    assert [ack.status for ack in complete.acks] == ["accepted", "accepted"]
    for result in (missing_ignored, extra_ignored, partial, empty):
        assert result.complete is False
        assert result.accepted == 0
        assert result.ignored == 0
        assert result.unknown == 2
        assert [ack.status for ack in result.acks] == ["unknown", "unknown"]
    assert mixed_entries.complete is False
    assert mixed_entries.accepted == 1
    assert mixed_entries.unknown == 1
    assert [ack.status for ack in mixed_entries.acks] == ["accepted", "unknown"]
    assert [ack.status for ack in malformed_entries.acks] == ["unknown", "unknown"]


def test_relay_job_listenbrainz_failure_persists_sent_progress(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="listenbrainz",
        token="lb-token",
    )
    add_listens_with_outbox(
        db, user_id=int(user.id), target="listenbrainz", count=5
    )
    job = make_running_job(db)
    fake = FakeListenBrainzProvider(fail_after=2)
    monkeypatch.setattr(
        relay_jobs, "listenbrainz_provider_for", lambda settings, db: fake
    )

    relay_jobs.handle(db, job, settings)

    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert [row.state for row in rows] == [
        "sent",
        "sent",
        "pending",
        "pending",
        "pending",
    ]
    assert [row.attempts for row in rows] == [0, 0, 1, 0, 0]
    assert rows[2].last_error is not None
    assert rows[2].next_attempt_at is not None
    for row in rows[3:]:
        assert row.last_error is None
        assert row.next_attempt_at is None
    assert [
        entry["listens"][0]["track_metadata"]["track_name"]
        for entry in fake.submitted
    ] == ["Track 0", "Track 1"]

    fake.fail_after = None
    fake.submitted.clear()
    rows[2].next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()

    relay_jobs.handle(db, job, settings)

    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert all(row.state == "sent" for row in rows)
    assert [row.attempts for row in rows] == [0, 0, 1, 0, 0]
    assert [
        entry["listens"][0]["track_metadata"]["track_name"]
        for entry in fake.submitted
    ] == ["Track 2", "Track 3", "Track 4"]


def test_relay_job_lastfm_ignored_scrobble_is_permanently_failed(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="lastfm",
        token="lastfm-session",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=2)
    job = make_running_job(db)
    fake = FakeLastfmProvider(ignored_codes=[None, "1"])
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: fake
    )

    relay_jobs.handle(db, job, settings)

    assert [len(batch["tracks"]) for batch in fake.batches] == [2]
    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert [row.state for row in rows] == ["sent", "failed"]
    assert rows[1].attempts == 0
    assert rows[1].next_attempt_at is None
    assert rows[1].last_error is not None
    assert rows[1].last_error.startswith("ignored code 1")


def test_relay_job_lastfm_4xx_failure_is_not_retried(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="lastfm",
        token="lastfm-session",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=2)
    job = make_running_job(db)
    fake = FakeLastfmProvider(
        scrobble_error=LastfmError(
            "Invalid parameters", code=6, status_code=400
        )
    )
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: fake
    )

    relay_jobs.handle(db, job, settings)

    assert fake.batches == []
    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert [row.state for row in rows] == ["failed", "failed"]
    assert [row.attempts for row in rows] == [0, 0]
    assert all(row.next_attempt_at is None for row in rows)
    assert all(
        row.last_error is not None and "Invalid parameters" in row.last_error
        for row in rows
    )


class _StubLastfmProvider:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.batches: list[list[dict[str, Any]]] = []

    def scrobble(
        self, session_key: str, tracks: list[dict[str, Any]]
    ) -> Any:
        self.batches.append(list(tracks))
        return self.result


@pytest.mark.parametrize(
    "unknown_result",
    [
        None,
        ScrobbleResult((ScrobbleAck("unknown"), ScrobbleAck("unknown"))),
        ScrobbleResult(()),
        [None, {"bad": "entry"}],
    ],
    ids=["none", "unknown-statuses", "empty", "malformed-items"],
)
def test_relay_job_lastfm_unknown_acks_retry_all(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    unknown_result: Any,
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="lastfm",
        token="lastfm-session",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=2)
    job = make_running_job(db)
    provider = _StubLastfmProvider(unknown_result)
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: provider
    )

    relay_jobs.handle(db, job, settings)

    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert [row.state for row in rows] == ["pending", "pending"]
    assert [row.attempts for row in rows] == [1, 1]
    assert all(row.next_attempt_at is not None for row in rows)
    assert all(
        row.last_error is not None and "Ambiguous" in row.last_error
        for row in rows
    )

    provider.result = ScrobbleResult(
        (ScrobbleAck("accepted"), ScrobbleAck("accepted"))
    )
    for row in rows:
        row.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    relay_jobs.handle(db, job, settings)

    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert [row.state for row in rows] == ["sent", "sent"]
    assert len(provider.batches) == 2


def test_relay_job_lastfm_mixed_known_and_unknown_acks_commits_known_only(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    add_relay_link(
        db,
        settings,
        user_id=int(user.id),
        target="lastfm",
        token="lastfm-session",
    )
    add_listens_with_outbox(db, user_id=int(user.id), target="lastfm", count=3)
    job = make_running_job(db)
    provider = _StubLastfmProvider(
        ScrobbleResult(
            (
                ScrobbleAck("accepted"),
                ScrobbleAck("ignored", code="1", message="Timestamp too old"),
                ScrobbleAck("unknown"),
            )
        )
    )
    monkeypatch.setattr(
        relay_jobs, "lastfm_provider_for", lambda settings, db: provider
    )

    relay_jobs.handle(db, job, settings)

    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert [row.state for row in rows] == ["sent", "failed", "pending"]
    assert [row.attempts for row in rows] == [0, 0, 1]
    assert rows[1].last_error is not None
    assert rows[1].last_error.startswith("ignored code 1")
    assert rows[1].next_attempt_at is None
    assert rows[2].last_error is not None
    assert "Ambiguous" in rows[2].last_error
    assert rows[2].next_attempt_at is not None
    assert [len(batch) for batch in provider.batches] == [3]

    provider.result = ScrobbleResult((ScrobbleAck("accepted"),))
    rows[2].next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    relay_jobs.handle(db, job, settings)

    rows = db.scalars(select(RelayOutbox).order_by(RelayOutbox.id)).all()
    assert [row.state for row in rows] == ["sent", "failed", "sent"]
    assert [row.attempts for row in rows] == [0, 0, 1]
    assert [len(batch) for batch in provider.batches] == [3, 1]
    assert provider.batches[1][0]["track"] == "Track 2"
