"""Tests for Plex avatars: parsing, storage, allowlist, caching and the route."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from alembic import command as alembic_command
from conftest import (
    PUBLIC_BASE_URL,
    bootstrap_login,
    complete_plex_callback,
    get_csrf,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.api import avatars as avatars_api
from musicbuddy.api.avatars import (
    AVATAR_CACHE_MAX_BYTES,
    AVATAR_CACHE_TTL_SECONDS,
    AVATAR_MAX_BYTES,
    AvatarError,
    AvatarFetcher,
    AvatarImage,
    avatar_path,
    is_allowed_avatar_url,
)
from musicbuddy.db.models import User
from musicbuddy.db.music import Job
from musicbuddy.db.session import (
    alembic_config,
    create_engine_from_url,
    current_revision,
    make_session_factory,
)
from musicbuddy.jobs import listening
from musicbuddy.main import create_app
from musicbuddy.providers.plex import PlexAccount, _parse_account
from musicbuddy.providers.plex.fake import TINY_PNG
from musicbuddy.providers.plex.fake_history import FakePlexHistoryProvider
from musicbuddy.providers.plex.history import PlexApiHistoryProvider

THUMB = "https://plex.tv/users/111/avatar"
OTHER_THUMB = "https://plex.tv/users/222/avatar"
PUBLIC_IP = "93.184.216.34"


def _resolver(*addresses: str) -> Any:
    async def resolve(host: str, port: int) -> list[str]:
        del host, port
        return list(addresses)

    return resolve


async def _public_resolver(host: str, port: int) -> list[str]:
    del host, port
    return [PUBLIC_IP]


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def _insert_user(
    database_url: str,
    *,
    name: str = "Profile User",
    role: str = "member",
    auth_source: str = "plex",
    plex_account_id: int | None = None,
    plex_thumb: str | None = None,
    disabled: bool = False,
) -> int:
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            """
            INSERT INTO users (
                name, role, auth_source, plex_account_id, plex_thumb, disabled
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (name, role, auth_source, plex_account_id, plex_thumb, disabled),
        ).fetchone()
        conn.commit()
    assert row is not None
    return int(row[0])


def _make_job(db: Session) -> Job:
    job = Job(
        kind="plex_accounts_sync",
        user_id=None,
        status="running",
        priority=0,
        payload={},
        extra={},
        progress=0,
        attempts=1,
        claim_token="test-token",
    )
    db.add(job)
    db.commit()
    return job


def test_parse_account_thumb() -> None:
    account = _parse_account(
        {"id": 111, "username": "Alice", "thumb": f"  {THUMB}  "}
    )
    assert account.thumb == THUMB
    assert _parse_account({"id": 111, "username": "Alice"}).thumb is None
    assert _parse_account({"id": 111, "username": "Alice", "thumb": ""}).thumb is None
    assert _parse_account({"id": 111, "username": "Alice", "thumb": 5}).thumb is None


def test_history_provider_exposes_owner_and_home_user_thumbs() -> None:
    class FakeServer:
        machineIdentifier = "server-1"

        def myPlexAccount(self) -> Any:
            def users() -> list[Any]:
                return [
                    SimpleNamespace(
                        id=20, title="Alice", username="alice", thumb=OTHER_THUMB
                    )
                ]

            def resources() -> list[Any]:
                return [
                    SimpleNamespace(machineIdentifier="server-1", owned=True)
                ]

            return SimpleNamespace(
                id=10,
                title="Owner",
                username="owner",
                thumb=THUMB,
                users=users,
                resources=resources,
            )

    provider = PlexApiHistoryProvider(
        url="http://plex.test:32400", token="secret-token", section="5"
    )
    provider._server = FakeServer()

    assert provider.owner() == {
        "plex_account_id": 10,
        "name": "Owner",
        "thumb": THUMB,
    }
    assert provider.home_users() == [
        {
            "plex_account_id": 10,
            "name": "Owner",
            "username": "owner",
            "thumb": THUMB,
        },
        {
            "plex_account_id": 20,
            "name": "Alice",
            "username": "alice",
            "thumb": OTHER_THUMB,
        },
    ]


def test_plex_login_stores_thumb_and_exposes_avatar(
    app: Any,
    fake_provider: Any,
    database_url: str,
) -> None:
    client = TestClient(app)
    _, auth = start_plex(client)
    callback = complete_plex_callback(
        client,
        fake_provider,
        auth,
        PlexAccount(id=111, username="Admin Alice", thumb=THUMB),
    )
    assert callback.status_code == 302

    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT id, plex_thumb FROM users WHERE plex_account_id = 111"
        ).fetchone()
    assert row is not None and row[1] == THUMB
    user_id = int(row[0])
    expected_avatar = avatar_path(user_id, THUMB)
    assert expected_avatar == (
        f"/api/users/{user_id}/avatar?v="
        f"{hashlib.sha256(THUMB.encode()).hexdigest()[:12]}"
    )
    session = client.get("/api/session").json()
    assert session["user"]["avatar"] == expected_avatar

    users = client.get("/api/users").json()
    assert users[0]["avatar"] == expected_avatar

    # A later sign-in with no thumb leaves the stored value intact.
    second = TestClient(app)
    _, second_auth = start_plex(second)
    second_cb = complete_plex_callback(
        second,
        fake_provider,
        second_auth,
        PlexAccount(id=111, username="Admin Alice"),
    )
    assert second_cb.status_code == 302
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute(
                "SELECT plex_thumb FROM users WHERE plex_account_id = 111"
            ).fetchone()[0]
            == THUMB
        )

    # A changed thumb is stored on the next sign-in.
    third = TestClient(app)
    _, third_auth = start_plex(third)
    third_cb = complete_plex_callback(
        third,
        fake_provider,
        third_auth,
        PlexAccount(id=111, username="Admin Alice", thumb=OTHER_THUMB),
    )
    assert third_cb.status_code == 302
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute(
                "SELECT plex_thumb FROM users WHERE plex_account_id = 111"
            ).fetchone()[0]
            == OTHER_THUMB
        )


def test_sync_stores_and_updates_only_thumb(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(
        plex_url="http://plex.test:32400",
        plex_token="secret-token",
        plex_section="1",
    )
    existing = User(
        name="Custom Name",
        role="admin",
        theme="dark",
        auth_source="plex",
        username="custom",
        password_hash="hash-value",
        plex_account_id=20,
        plex_thumb=THUMB,
        disabled=False,
    )
    db.add(existing)
    db.commit()

    fake = FakePlexHistoryProvider()
    fake.add_home_user(10, "Owner", username="owner", thumb=OTHER_THUMB)
    fake.add_home_user(20, "Alice", username="alice", thumb=THUMB)
    fake.add_home_user(30, "No Thumb", username="nothumb")
    fake.set_owner(10, "Owner", thumb=OTHER_THUMB)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    listening.handle(db, _make_job(db), settings)

    rows = {
        int(user.plex_account_id): user
        for user in db.scalars(select(User).order_by(User.id)).all()
        if user.plex_account_id is not None
    }
    assert set(rows) == {10, 20, 30}
    assert rows[10].plex_thumb == OTHER_THUMB
    assert rows[30].plex_thumb is None
    db.refresh(existing)
    assert existing.plex_thumb == THUMB
    assert existing.name == "Custom Name"
    assert existing.role == "admin"
    assert existing.theme == "dark"
    assert existing.username == "custom"
    assert existing.password_hash == "hash-value"

    # New thumb updates only plex_thumb on an existing user.
    fake.users = []
    fake.add_home_user(20, "Renamed Alice", username="renamed", thumb=OTHER_THUMB)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    listening.handle(db, _make_job(db), settings)
    db.refresh(existing)
    assert existing.plex_thumb == OTHER_THUMB
    assert existing.name == "Custom Name"
    assert existing.role == "admin"
    assert existing.theme == "dark"
    assert existing.username == "custom"
    assert existing.password_hash == "hash-value"

    # Missing thumb leaves the stored thumb intact.
    fake.users = []
    fake.add_home_user(20, "Renamed Alice", username="renamed")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    listening.handle(db, _make_job(db), settings)
    db.refresh(existing)
    assert existing.plex_thumb == OTHER_THUMB


def test_avatar_field_is_null_without_thumb(app: Any, client: TestClient) -> None:
    login = bootstrap_login(client)
    assert login.status_code == 200
    assert login.json()["user"]["avatar"] is None
    users = client.get("/api/users").json()
    assert users[0]["avatar"] is None
    assert client.get(f"/api/users/{users[0]['id']}/avatar").status_code == 404


def test_avatar_route_requires_auth_and_returns_404_when_missing(
    app: Any, client: TestClient, database_url: str, settings_factory: Any
) -> None:
    user_id = _insert_user(database_url, name="Alice", plex_thumb=THUMB)
    thumbless_id = _insert_user(database_url, name="Bob")

    assert client.get(f"/api/users/{user_id}/avatar").status_code == 401
    assert bootstrap_login(client).status_code == 200
    assert client.get("/api/users/99999/avatar").status_code == 404
    assert client.get(f"/api/users/{thumbless_id}/avatar").status_code == 404

    async def serve(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=TINY_PNG, headers={"content-type": "image/png"})

    app.state.avatar_fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
    )
    ok = client.get(f"/api/users/{user_id}/avatar")
    assert ok.status_code == 200

    demo_settings = settings_factory(
        demo_mode=True,
        database_url="postgresql://localhost:1/unreachable",
    )
    demo_app = create_app(demo_settings)
    with TestClient(demo_app) as demo_client:
        assert demo_client.get(f"/api/users/{user_id}/avatar").status_code == 404


def test_avatar_allowlist_validation() -> None:
    assert is_allowed_avatar_url("https://plex.tv/users/1/avatar")
    assert is_allowed_avatar_url("https://images.plex.tv/avatar.png")
    assert is_allowed_avatar_url("https://a.b.plex.tv:443/x")
    assert not is_allowed_avatar_url("http://plex.tv/users/1/avatar")
    assert not is_allowed_avatar_url("https://plex.tv:8443/users/1/avatar")
    assert not is_allowed_avatar_url("https://images.plex.tv:80/avatar.png")
    assert not is_allowed_avatar_url("https://example.com/avatar.png")
    assert not is_allowed_avatar_url("https://plex.tv.evil.com/avatar.png")
    assert not is_allowed_avatar_url("https://evilplex.tv/avatar.png")
    assert not is_allowed_avatar_url("https://user:pass@plex.tv/avatar.png")
    assert not is_allowed_avatar_url("https://plex.tv\\@evil.com/avatar.png")
    assert not is_allowed_avatar_url("")
    assert not is_allowed_avatar_url(None)


def test_avatar_route_serves_headers_and_caches(
    app: Any,
    client: TestClient,
    database_url: str,
) -> None:
    user_id = _insert_user(database_url, name="Alice", plex_thumb=THUMB)
    other_id = _insert_user(
        database_url, name="Other", plex_account_id=222, plex_thumb=OTHER_THUMB
    )
    assert bootstrap_login(client).status_code == 200

    calls: list[str] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert request.url.host == PUBLIC_IP
        assert request.headers["host"] == "plex.tv"
        assert request.extensions["sni_hostname"] == "plex.tv"
        return httpx.Response(
            200,
            content=TINY_PNG,
            headers={"content-type": "image/png", "content-length": str(len(TINY_PNG))},
        )

    now = [1000.0]
    fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
        clock=lambda: now[0],
    )
    app.state.avatar_fetcher = fetcher

    first = client.get(f"/api/users/{user_id}/avatar")
    assert first.status_code == 200
    assert first.content == TINY_PNG
    assert first.headers["content-type"] == "image/png"
    assert first.headers["cache-control"] == "private, max-age=3600"
    assert first.headers["x-content-type-options"] == "nosniff"
    assert first.headers["etag"]
    assert THUMB not in str(first.headers)
    assert THUMB.encode() not in first.content
    assert len(calls) == 1

    cached = client.get(f"/api/users/{user_id}/avatar")
    assert cached.status_code == 200
    assert len(calls) == 1

    # Cache key includes the user id even when the thumb is the same.
    same_thumb_id = _insert_user(database_url, name="Same", plex_thumb=THUMB)
    assert client.get(f"/api/users/{same_thumb_id}/avatar").status_code == 200
    assert len(calls) == 2

    # Another thumb (and user) is fetched and cached.
    assert client.get(f"/api/users/{other_id}/avatar").status_code == 200
    assert len(calls) == 3

    # Expired entries are refetched.
    now[0] += AVATAR_CACHE_TTL_SECONDS + 1
    assert client.get(f"/api/users/{user_id}/avatar").status_code == 200
    assert len(calls) == 4


def test_avatar_cache_evicts_oldest_and_is_bounded() -> None:
    async def serve(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=TINY_PNG, headers={"content-type": "image/png"})

    fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
        cache_max=2,
    )

    async def run() -> None:
        await fetcher.get(1, THUMB)
        await fetcher.get(2, THUMB)
        assert fetcher.cache_size == 2
        await fetcher.get(3, THUMB)
        assert fetcher.cache_size == 2

    pytest.importorskip("pytest_asyncio")
    import asyncio

    asyncio.run(run())


async def test_avatar_cache_evicts_by_byte_budget() -> None:
    assert AVATAR_CACHE_MAX_BYTES == 32 * 1024 * 1024

    async def serve(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, content=b"x" * 10, headers={"content-type": "image/png"}
        )

    fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
        cache_max_bytes=15,
    )
    await fetcher.get(1, THUMB)
    await fetcher.get(2, THUMB)
    assert fetcher.cache_size == 1
    assert fetcher.cache_bytes == 10


async def test_avatar_dns_lookup_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_resolver(host: str, port: int) -> list[str]:
        del host, port
        await asyncio.sleep(5.0)
        return [PUBLIC_IP]

    async def serve(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, content=TINY_PNG, headers={"content-type": "image/png"}
        )

    monkeypatch.setattr(avatars_api, "AVATAR_DNS_TIMEOUT_SECONDS", 0.05)
    fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=slow_resolver,
    )
    started = asyncio.get_running_loop().time()
    with pytest.raises(AvatarError):
        await fetcher.get(1, THUMB)
    assert asyncio.get_running_loop().time() - started < 0.5


async def test_avatar_fetcher_redirects_and_limits() -> None:
    methods: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(
            (request.method, request.url.path, request.headers["host"])
        )
        assert request.url.host == PUBLIC_IP
        if request.url.path == "/users/111/avatar":
            return httpx.Response(
                302, headers={"location": "https://images.plex.tv/final.png"}
            )
        if request.url.path == "/final.png":
            assert request.extensions["sni_hostname"] == "images.plex.tv"
            return httpx.Response(
                200, content=TINY_PNG, headers={"content-type": "image/jpeg"}
            )
        return httpx.Response(404)

    fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        resolver=_public_resolver,
    )
    image = await fetcher.get(1, THUMB)
    assert isinstance(image, AvatarImage)
    assert image.data == TINY_PNG
    assert image.content_type == "image/jpeg"
    assert methods == [
        ("GET", "/users/111/avatar", "plex.tv"),
        ("GET", "/final.png", "images.plex.tv"),
    ]


async def test_avatar_fetcher_rejects_non_public_destinations() -> None:
    requested: list[httpx.Request] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        return httpx.Response(
            200, content=TINY_PNG, headers={"content-type": "image/png"}
        )

    bad_resolutions = [
        ["10.0.0.1"],
        ["172.16.0.1"],
        ["192.168.1.1"],
        ["127.0.0.1"],
        ["169.254.1.1"],
        ["224.0.0.1"],
        ["240.0.0.1"],
        ["0.0.0.0"],
        ["100.64.0.1"],
        ["100.127.255.255"],
        ["::1"],
        ["fc00::1"],
        ["fd12:3456::1"],
        ["fe80::1"],
        ["ff02::1"],
        ["::"],
        ["::ffff:10.0.0.1"],
        ["::ffff:127.0.0.1"],
        ["2002:7f00:1::"],
        ["2002:0a00:1::"],
        [PUBLIC_IP, "10.0.0.1"],
        ["2606:4700:4700::1111", "::1"],
    ]
    for addresses in bad_resolutions:
        fetcher = AvatarFetcher(
            client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
            resolver=_resolver(*addresses),
        )
        with pytest.raises(AvatarError):
            await fetcher.get(1, THUMB)
    assert requested == []


async def test_avatar_fetcher_pins_validated_ip_and_keeps_host_and_sni() -> None:
    requests: list[httpx.Request] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, content=TINY_PNG, headers={"content-type": "image/png"}
        )

    fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_resolver(PUBLIC_IP),
    )
    await fetcher.get(1, THUMB)
    request = requests[0]
    assert request.url.host == PUBLIC_IP
    assert request.url.scheme == "https"
    assert request.url.port in (None, 443)
    assert request.url.path == "/users/111/avatar"
    assert request.headers["host"] == "plex.tv"
    assert request.extensions["sni_hostname"] == "plex.tv"

    # Public IPv6 and IPv4-mapped addresses are accepted too.
    for address in ("2606:4700:4700::1111", "::ffff:8.8.8.8"):
        requests.clear()
        fetcher = AvatarFetcher(
            client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
            resolver=_resolver(address),
        )
        await fetcher.get(1, THUMB)
        assert requests[0].url.host == address
        assert requests[0].headers["host"] == "plex.tv"
        assert requests[0].extensions["sni_hostname"] == "plex.tv"


async def test_avatar_fetcher_validates_dns_on_every_redirect_hop() -> None:
    requests: list[httpx.Request] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/users/111/avatar":
            return httpx.Response(
                302, headers={"location": "https://images.plex.tv/final.png"}
            )
        return httpx.Response(
            200, content=TINY_PNG, headers={"content-type": "image/png"}
        )

    async def resolve(host: str, port: int) -> list[str]:
        del port
        if host == "plex.tv":
            return [PUBLIC_IP]
        return ["10.0.0.1"]

    fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=resolve,
    )
    with pytest.raises(AvatarError):
        await fetcher.get(1, THUMB)
    assert [request.url.path for request in requests] == ["/users/111/avatar"]


async def test_avatar_fetcher_rejects_malformed_redirect_locations() -> None:
    for location in (
        "http://[",
        "https://[::1",
        "https://plex.tv:99999/avatar",
        "//plex.tv:8443/avatar",
        "//evil.example/avatar",
    ):
        def handler(
            request: httpx.Request, location: str = location
        ) -> httpx.Response:
            del request
            return httpx.Response(302, headers={"location": location})

        fetcher = AvatarFetcher(
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            resolver=_public_resolver,
        )
        with pytest.raises(AvatarError):
            await fetcher.get(1, THUMB)


async def test_avatar_fetcher_rejects_bad_urls_redirects_types_and_sizes() -> None:
    def make_fetcher(handler: Any) -> AvatarFetcher:
        return AvatarFetcher(
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            resolver=_public_resolver,
        )

    bad_urls = [
        "http://plex.tv/users/1/avatar",
        "https://example.com/avatar.png",
        "https://plex.tv.evil.com/avatar.png",
        "https://plex.tv@evil.com/avatar.png",
    ]
    for url in bad_urls:
        with pytest.raises(AvatarError):
            await make_fetcher(lambda request: httpx.Response(200)).get(1, url)

    def redirect_off_host(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(302, headers={"location": "https://evil.example/avatar.png"})

    with pytest.raises(AvatarError):
        await make_fetcher(redirect_off_host).get(1, THUMB)

    def redirect_loop(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": str(request.url)})

    with pytest.raises(AvatarError):
        await make_fetcher(redirect_loop).get(1, THUMB)

    def too_many_redirects(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            302,
            headers={"location": "https://images.plex.tv/next"},
        )

    with pytest.raises(AvatarError):
        await make_fetcher(too_many_redirects).get(1, THUMB)

    def bad_type(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=b"hello", headers={"content-type": "text/html"})

    with pytest.raises(AvatarError):
        await make_fetcher(bad_type).get(1, THUMB)

    def svg_type(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, content=b"<svg/>", headers={"content-type": "image/svg+xml"}
        )

    with pytest.raises(AvatarError):
        await make_fetcher(svg_type).get(1, THUMB)

    def header_too_large(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b"x",
            headers={
                "content-type": "image/png",
                "content-length": str(AVATAR_MAX_BYTES + 1),
            },
        )

    with pytest.raises(AvatarError):
        await make_fetcher(header_too_large).get(1, THUMB)

    def body_too_large(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b"x" * (AVATAR_MAX_BYTES + 1),
            headers={"content-type": "image/png"},
        )

    with pytest.raises(AvatarError):
        await make_fetcher(body_too_large).get(1, THUMB)


def test_avatar_route_never_exposes_thumb_or_token(
    app: Any,
    client: TestClient,
    database_url: str,
) -> None:
    secret_thumb = "https://plex.tv/users/333/avatar?token=super-secret-token"
    user_id = _insert_user(database_url, name="Secret", plex_thumb=secret_thumb)
    assert bootstrap_login(client).status_code == 200

    async def serve(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=TINY_PNG, headers={"content-type": "image/png"})

    app.state.avatar_fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
    )
    response = client.get(f"/api/users/{user_id}/avatar")
    assert response.status_code == 200
    assert "super-secret-token" not in response.text
    assert "super-secret-token" not in str(response.headers)
    assert "plex.tv" not in str(response.headers)


def test_avatar_route_member_session_can_view(
    app: Any,
    client: TestClient,
    database_url: str,
    fake_provider: Any,
) -> None:
    admin_id = _insert_user(
        database_url,
        name="Admin Alice",
        plex_account_id=111,
        plex_thumb=THUMB,
    )
    member = TestClient(app)
    _, auth = start_plex(member)
    callback = complete_plex_callback(
        member, fake_provider, auth, PlexAccount(id=222, username="Member Bob")
    )
    assert callback.status_code == 302

    async def serve(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=TINY_PNG, headers={"content-type": "image/png"})

    app.state.avatar_fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
    )
    response = member.get(f"/api/users/{admin_id}/avatar")
    assert response.status_code == 200


def test_avatar_route_hides_disabled_user(
    app: Any,
    client: TestClient,
    database_url: str,
) -> None:
    disabled_id = _insert_user(
        database_url,
        name="Disabled",
        plex_thumb=THUMB,
        disabled=True,
    )
    assert bootstrap_login(client).status_code == 200
    calls: list[httpx.Request] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, content=TINY_PNG, headers={"content-type": "image/png"}
        )

    app.state.avatar_fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
    )
    response = client.get(f"/api/users/{disabled_id}/avatar")
    assert response.status_code == 404
    assert calls == []


def test_0018_user_avatar_migration_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0017_plex_login")
        assert current_revision(engine) == "0017_plex_login"
        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO users (name, role, auth_source, plex_account_id) "
                "VALUES ('Existing', 'member', 'plex', 123)"
            )

        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]: row
                for row in conn.execute(
                    "SELECT column_name, is_nullable, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_name = 'users'"
                ).fetchall()
            }
            existing = conn.execute(
                "SELECT plex_thumb FROM users WHERE name = 'Existing'"
            ).fetchone()
        assert "plex_thumb" in columns
        assert columns["plex_thumb"][1] == "YES"
        assert columns["plex_thumb"][2] == "text"
        assert existing == (None,)

        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute("UPDATE users SET plex_thumb = %s", (THUMB,))
        alembic_command.downgrade(config, "0017_plex_login")
        assert current_revision(engine) == "0017_plex_login"
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'users'"
                ).fetchall()
            }
        assert "plex_thumb" not in columns
    finally:
        engine.dispose()


def test_member_can_view_avatar_with_any_signed_in_session(
    app: Any, client: TestClient, database_url: str
) -> None:
    target = _insert_user(database_url, name="Target", plex_thumb=THUMB)
    login = bootstrap_login(client)
    assert login.status_code == 200
    assert PUBLIC_BASE_URL

    async def serve(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=TINY_PNG, headers={"content-type": "image/png"})

    app.state.avatar_fetcher = AvatarFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
        resolver=_public_resolver,
    )
    response = client.get(f"/api/users/{target}/avatar")
    assert response.status_code == 200
    assert get_csrf(client)
    assert mutation_headers("token")
