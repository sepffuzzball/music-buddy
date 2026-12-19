from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient

from musicbuddy.core.config import Settings
from musicbuddy.db.session import run_migrations
from musicbuddy.main import create_app
from musicbuddy.providers.plex import FakePlexProvider, PlexAccount

TEST_APP_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
PUBLIC_BASE_URL = "http://127.0.0.1"
BOOTSTRAP_USERNAME = "boss"
BOOTSTRAP_PASSWORD = "secret-pass"
DEFAULT_ADMIN_DATABASE_URL = "postgresql://localhost/postgres"

_CREATED_DATABASES: set[str] = set()


def _url_with_db(url: str, dbname: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + dbname, parts.query, parts.fragment))


def _db_name(url: str) -> str:
    return urlsplit(url).path.lstrip("/")


def _validate_test_db_name(dbname: str, source: str) -> str:
    if not (dbname == "musicbuddy_test" or dbname.startswith("musicbuddy_test_")):
        raise RuntimeError(f"{source} must point to a musicbuddy_test_* database")
    return dbname


def _admin_database_url() -> str:
    configured = os.environ.get("TEST_ADMIN_DATABASE_URL")
    if configured:
        return configured
    provided = os.environ.get("TEST_DATABASE_URL")
    if provided:
        _validate_test_db_name(_db_name(provided), "TEST_DATABASE_URL")
        return _url_with_db(provided, "postgres")
    return DEFAULT_ADMIN_DATABASE_URL


def _current_database(url: str) -> str:
    with psycopg.connect(url) as conn:
        row = conn.execute("SELECT current_database()").fetchone()
    assert row is not None
    return str(row[0])


def _create_unique_database(admin_url: str) -> tuple[str, str]:
    dbname = f"musicbuddy_test_{os.getpid()}_{secrets.token_hex(4)}"
    _validate_test_db_name(dbname, "Created database")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{dbname}"')
    _CREATED_DATABASES.add(dbname)
    url = _url_with_db(admin_url, dbname)
    actual = _current_database(url)
    if actual != dbname:
        raise RuntimeError(f"Connected to {actual!r}, expected newly created {dbname!r}")
    return dbname, url


def _drop_created_database(admin_url: str, dbname: str) -> None:
    if dbname not in _CREATED_DATABASES:
        raise RuntimeError(f"Refusing to drop database not created by tests: {dbname!r}")
    _validate_test_db_name(dbname, "Dropped database")
    target_url = _url_with_db(admin_url, dbname)
    actual = _current_database(target_url)
    if actual != dbname:
        raise RuntimeError(f"Refusing to drop database {dbname!r}: current_database is {actual!r}")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (dbname,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
    _CREATED_DATABASES.discard(dbname)


def _truncate(url: str) -> None:
    expected = _validate_test_db_name(_db_name(url), "Truncated database")
    with psycopg.connect(url, autocommit=True) as conn:
        actual = conn.execute("SELECT current_database()").fetchone()
        if actual is None or actual[0] != expected:
            raise RuntimeError(
                f"Refusing to truncate {expected!r}: connected to {actual and actual[0]!r}"
            )
        conn.execute(
            "TRUNCATE TABLE users, sessions, app_state, plex_auth_states, "
            "auth_rate_limits, jobs, job_runs, usage_ledger, links, tracks, albums, artists, "
            "releases, notifications, rate_buckets, provider_state, "
            "usage_daily, app_settings, scheduler_runs, "
            "plex_accounts, listens, listen_observations, playback_sessions, "
            "now_playing, relay_outbox, recommendations, discovery_feedback, "
            "discovery_prefs, discovery_auto_adds, similar_cache, review_items "
            "RESTART IDENTITY CASCADE"
        )


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    provided = os.environ.get("TEST_DATABASE_URL")
    if provided:
        _validate_test_db_name(_db_name(provided), "TEST_DATABASE_URL")
    admin_url = _admin_database_url()
    dbname, url = _create_unique_database(admin_url)
    try:
        run_migrations(url)
        yield url
    finally:
        _drop_created_database(admin_url, dbname)


@pytest.fixture
def fresh_db_url() -> Iterator[str]:
    """A newly created, empty musicbuddy_test_* database for migration/CLI tests."""
    admin_url = _admin_database_url()
    dbname, url = _create_unique_database(admin_url)
    try:
        yield url
    finally:
        _drop_created_database(admin_url, dbname)


@pytest.fixture(autouse=True)
def _clean_database(database_url: str) -> Iterator[None]:
    _truncate(database_url)
    yield


@pytest.fixture
def settings_factory(database_url: str) -> Any:
    def make(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "database_url": database_url,
            "app_key": TEST_APP_KEY,
            "public_base_url": PUBLIC_BASE_URL,
            "bootstrap_username": BOOTSTRAP_USERNAME,
            "bootstrap_password": BOOTSTRAP_PASSWORD,
            "plex_admin_ids": "111",
            "plex_member_ids": "222,333",
            "version": "9.9.9",
            "demo_mode": False,
        }
        values.update(overrides)
        return Settings(**values)

    return make


@pytest.fixture
def settings(settings_factory: Any) -> Settings:
    return settings_factory()


@pytest.fixture
def fake_provider() -> FakePlexProvider:
    return FakePlexProvider()


@pytest.fixture
def app(settings: Settings, fake_provider: FakePlexProvider) -> Any:
    return create_app(settings, plex_provider=fake_provider)


@pytest.fixture
def client(app: Any) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


def mutation_headers(csrf: str, origin: str = PUBLIC_BASE_URL) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Origin": origin}


def get_csrf(client: TestClient) -> str:
    response = client.get("/api/session")
    assert response.status_code == 200
    csrf = response.json()["csrf"]
    assert isinstance(csrf, str)
    return csrf


def bootstrap_login(
    client: TestClient,
    username: str = BOOTSTRAP_USERNAME,
    password: str = BOOTSTRAP_PASSWORD,
    *,
    headers: dict[str, str] | None = None,
) -> Any:
    csrf = get_csrf(client)
    request_headers = headers if headers is not None else mutation_headers(csrf)
    return client.post(
        "/api/auth/bootstrap",
        json={"username": username, "password": password},
        headers=request_headers,
    )


def parse_plex_auth_url(url: str) -> dict[str, str]:
    from urllib.parse import parse_qs, urlsplit

    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "app.plex.tv"
    assert parts.path == "/auth"
    query = parse_qs(parts.fragment.lstrip("?"))
    forward_url = query["forwardUrl"][0]
    state = parse_qs(urlsplit(forward_url).query)["state"][0]
    return {
        "client_id": query["clientID"][0],
        "code": query["code"][0],
        "state": state,
        "forward_url": forward_url,
    }


def start_plex(client: TestClient) -> tuple[Any, dict[str, str]]:
    csrf = get_csrf(client)
    response = client.post("/api/auth/plex", headers=mutation_headers(csrf))
    assert response.status_code == 200, response.text
    return response, parse_plex_auth_url(response.json()["url"])


def complete_plex_callback(
    client: TestClient,
    provider: FakePlexProvider,
    auth: dict[str, str],
    account: PlexAccount,
    *,
    follow_redirects: bool = False,
) -> Any:
    provider.authorize_code(auth["code"], account)
    return client.get(
        f"/auth/plex/callback?state={auth['state']}",
        follow_redirects=follow_redirects,
    )
