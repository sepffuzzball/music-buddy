"""Web resilience tests: health probes and bounded TIDAL waits."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import Executor, Future
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import ANY, Mock

import anyio
import httpx
import psycopg
import pytest
from conftest import (
    BOOTSTRAP_PASSWORD,
    BOOTSTRAP_USERNAME,
    bootstrap_login,
    mutation_headers,
)
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from musicbuddy.api import ingest as ingest_api
from musicbuddy.api import tidal as tidal_api
from musicbuddy.core import limiter
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import hash_token
from musicbuddy.db.music import Artist, Link, RateBucket
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.main import create_app
from musicbuddy.providers import tidal as tidal_provider
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    TIDAL_TOKEN_LOCK_KEY,
    FakeSourceProvider,
    TidalSourceProvider,
    encode_tokens,
    source_for,
)


async def test_probes_answer_while_anyio_threadpool_is_occupied(
    settings_factory: Any,
) -> None:
    app = create_app(settings_factory())
    limiter_state = anyio.to_thread.current_default_thread_limiter()
    original_tokens = limiter_state.total_tokens
    limiter_state.total_tokens = 1
    entered = threading.Event()
    release = threading.Event()

    async def hold_pool() -> None:
        def block() -> None:
            entered.set()
            release.wait(5.0)

        await anyio.to_thread.run_sync(block)

    try:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(hold_pool)
            assert await asyncio.to_thread(entered.wait, 5.0)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                started = time.monotonic()
                health = await client.get("/healthz")
                ready = await client.get("/readyz")
                elapsed = time.monotonic() - started
            assert health.status_code == 200
            assert health.json()["status"] == "ok"
            assert ready.status_code == 200
            assert ready.json()["database"] is True
            assert ready.json()["migrations"] is True
            assert elapsed < 1.0
            release.set()
            task_group.cancel_scope.cancel()
    finally:
        release.set()
        limiter_state.total_tokens = original_tokens


async def test_readyz_times_out_to_503_when_database_check_hangs(
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from musicbuddy import main as main_module

    app = create_app(settings_factory())
    pending: Future[tuple[bool, bool]] = Future()
    pending.set_running_or_notify_cancel()
    executor = Mock(spec=Executor)
    executor.submit.return_value = pending
    spy_asyncio = Mock(wraps=asyncio)
    monkeypatch.setattr(main_module, "_readiness_executor", lambda: executor)
    monkeypatch.setattr(main_module, "asyncio", spy_asyncio)
    monkeypatch.setattr(main_module, "READINESS_CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(main_module, "_READYZ_WARNING_TIMES", {})
    try:
        with caplog.at_level("WARNING", logger="musicbuddy.main"):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                # Outer deadlock guard, not a latency threshold.
                async with asyncio.timeout(5.0):
                    response = await client.get("/readyz")
    finally:
        assert pending.running()
        pending.set_result((True, True))
    assert response.status_code == 503
    assert response.json()["database"] is False
    assert response.json()["migrations"] is False
    executor.submit.assert_called_once_with(
        main_module.check_ready, app.state.readiness_engine
    )
    spy_asyncio.wait_for.assert_called_once_with(ANY, timeout=0.05)
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "musicbuddy.main"
    ]
    assert any("readiness check timed out" in message for message in messages)


def test_source_for_advisory_lock_wait_is_bounded(
    settings_factory: Any,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    monkeypatch.setattr(
        tidal_provider, "TIDAL_SOURCE_LOCK_TIMEOUT_SECONDS", 0.2
    )
    try:
        with psycopg.connect(database_url, autocommit=True) as holder:
            holder.execute("SELECT pg_advisory_lock(%s)", (TIDAL_TOKEN_LOCK_KEY,))
            try:
                with factory() as db:
                    started = time.monotonic()
                    with pytest.raises(ProviderBlocked) as excinfo:
                        source_for(db, settings)
                    elapsed = time.monotonic() - started
            finally:
                holder.execute(
                    "SELECT pg_advisory_unlock(%s)", (TIDAL_TOKEN_LOCK_KEY,)
                )
        assert excinfo.value.provider == "tidal"
        assert 0.1 <= elapsed < 2.0
    finally:
        engine.dispose()


def test_limiter_max_wait_raises_instead_of_sleeping(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    sleeps: list[float] = []
    try:
        with Session(engine) as db:
            db.add(
                RateBucket(
                    host=limiter.TIDAL_API_HOST,
                    tokens=0.0,
                    updated_at=now,
                )
            )
            db.commit()
        with pytest.raises(ProviderBlocked) as excinfo:
            limiter.acquire(
                engine,
                limiter.TIDAL_API_HOST,
                rate=0.5,
                burst=1,
                sleep=sleeps.append,
                now=lambda: now,
                max_wait=1.0,
            )
        assert sleeps == []
        expected_until = now + timedelta(seconds=2.0)
        assert abs(
            (excinfo.value.until - expected_until).total_seconds()
        ) < 0.001
        with Session(engine) as db:
            row = db.get(RateBucket, limiter.TIDAL_API_HOST)
            assert row is not None
            assert row.tokens == pytest.approx(0.0)
    finally:
        engine.dispose()



def test_limiter_max_wait_is_cumulative_across_retries(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    sleeps: list[float] = []
    reset = False
    try:
        with Session(engine) as db:
            db.add(
                RateBucket(
                    host=limiter.TIDAL_API_HOST,
                    tokens=0.0,
                    updated_at=now,
                )
            )
            db.commit()

        def sleep(seconds: float) -> None:
            nonlocal reset
            sleeps.append(seconds)
            if reset:
                return
            reset = True
            with Session(engine) as db:
                row = db.get(RateBucket, limiter.TIDAL_API_HOST)
                assert row is not None
                row.tokens = -1.0
                row.updated_at = now
                db.commit()

        with pytest.raises(ProviderBlocked):
            limiter.acquire(
                engine,
                limiter.TIDAL_API_HOST,
                rate=0.5,
                burst=1,
                sleep=sleep,
                now=lambda: now,
                max_wait=2.5,
            )
        assert sleeps == [2.0]
    finally:
        engine.dispose()


class _EmptyCatalogSession:
    def __init__(self) -> None:
        self.token_type = "Bearer"
        self.access_token = "access"
        self.refresh_token = "refresh"
        self.expiry_time = datetime(2030, 1, 1, tzinfo=UTC)
        self.is_pkce = True

    def search(self, query: str, models: Any = None) -> dict[str, Any]:
        del query, models
        return {"artists": [], "albums": []}


def test_provider_max_wait_blocks_tidal_requests(
    database_url: str,
) -> None:
    from musicbuddy.core.settings_store import AppSettings

    engine = create_engine_from_url(database_url)
    try:
        with Session(engine) as db:
            db.add(
                RateBucket(
                    host=limiter.TIDAL_API_HOST,
                    tokens=0.0,
                    updated_at=datetime.now(UTC),
                )
            )
            db.commit()
        provider = TidalSourceProvider(
            _EmptyCatalogSession(),
            engine=engine,
            app_settings=AppSettings(tidal_rps=0.5, tidal_burst=1),
            max_wait=1.0,
        )
        before = datetime.now(UTC)
        started = time.monotonic()
        with pytest.raises(ProviderBlocked) as excinfo:
            provider.search("echo")
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert excinfo.value.provider == "tidal"
        assert excinfo.value.until > before + timedelta(seconds=1.5)
        assert excinfo.value.until < before + timedelta(seconds=3.5)
    finally:
        engine.dispose()


def test_source_for_applies_max_wait_to_provider(
    settings_factory: Any,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    session = _EmptyCatalogSession()
    monkeypatch.setattr(
        tidal_provider,
        "create_tidal_session",
        lambda tokens, **kwargs: session,
    )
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
                            "expiry_time": (
                                datetime(2030, 1, 1, tzinfo=UTC).isoformat()
                            ),
                            "is_pkce": True,
                        },
                        settings,
                    ),
                    extra={"kind": "download"},
                )
            )
            db.commit()
            with Session(engine) as seed:
                seed.add(
                    RateBucket(
                        host=limiter.TIDAL_API_HOST,
                        tokens=0.0,
                        updated_at=datetime.now(UTC),
                    )
                )
                seed.commit()
            provider = source_for(db, settings, max_wait=0.1)
            started = time.monotonic()
            with pytest.raises(ProviderBlocked):
                provider.search("echo")
            assert time.monotonic() - started < 1.0
    finally:
        engine.dispose()


def test_catalog_endpoints_request_bounded_provider_wait(
    app: Any,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert bootstrap_login(client).status_code == 200
    captured: list[float | None] = []

    def fake_source(
        db: Session, settings: Any, max_wait: float | None = None
    ) -> FakeSourceProvider:
        del db, settings
        captured.append(max_wait)
        return FakeSourceProvider()

    monkeypatch.setattr(tidal_api, "source_for", fake_source)
    search = client.get("/api/catalog?q=echo")
    assert search.status_code == 200, search.text
    albums = client.get("/api/catalog/artists/1001/albums")
    assert albums.status_code == 200, albums.text
    assert captured == [5.0, 5.0]


def test_artist_tidal_and_add_artist_request_bounded_provider_wait(
    app: Any,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    login = bootstrap_login(client)
    assert login.status_code == 200, login.text
    headers = mutation_headers(str(login.json()["csrf"]))
    captured: list[float | None] = []

    def fake_source(
        db: Session, settings: Any, max_wait: float | None = None
    ) -> FakeSourceProvider:
        del db, settings
        captured.append(max_wait)
        return FakeSourceProvider(
            artists=[{"id": "555", "name": "Tidal Artist"}],
            albums=[],
        )

    monkeypatch.setattr(tidal_api, "source_for", fake_source)
    with app.state.session_factory() as db:
        db.add(
            Link(key=DOWNLOAD_LINK_KEY, user_id=1, secret="secret", extra={})
        )
        artist = Artist(name="Tidal Artist", tidal_id="555", extra={})
        db.add(artist)
        db.commit()
        artist_id = int(artist.id)

    detail = client.get(f"/api/artists/{artist_id}/tidal")
    assert detail.status_code == 200, detail.text
    added = client.post(
        "/api/library/artists",
        json={"tidal_id": "555", "name": "Whatever"},
        headers=headers,
    )
    assert added.status_code == 200, added.text
    assert captured == [5.0, 5.0]


def test_artist_tidal_releases_request_connection_before_provider_call(
    app: Any,
    client: TestClient,
) -> None:
    assert bootstrap_login(client).status_code == 200
    engine = app.state.engine
    checked_out: list[int] = []

    class CheckingProvider(FakeSourceProvider):
        def __init__(self) -> None:
            super().__init__(
                artists=[{"id": "556", "name": "DB Free Artist"}],
                albums=[],
            )

        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            checked_out.append(int(engine.pool.checkedout()))
            return super().artist_details(
                artist_tidal_id,
                top_tracks_limit=top_tracks_limit,
                include_bio=include_bio,
            )

    app.state.tidal_source_provider = CheckingProvider()
    with app.state.session_factory() as db:
        db.add(
            Link(key=DOWNLOAD_LINK_KEY, user_id=1, secret="secret", extra={})
        )
        artist = Artist(name="DB Free Artist", tidal_id="556", extra={})
        db.add(artist)
        db.commit()
        artist_id = int(artist.id)

    response = client.get(f"/api/artists/{artist_id}/tidal")
    assert response.status_code == 200, response.text
    assert checked_out == [0]


def test_readiness_engine_is_small_and_dedicated(
    settings_factory: Any,
) -> None:
    app = create_app(settings_factory())
    request_engine = app.state.engine
    ready_engine = app.state.readiness_engine
    assert request_engine is not None
    assert ready_engine is not None
    assert ready_engine is not request_engine
    assert ready_engine.pool.size() == 1
    assert ready_engine.pool._max_overflow == 1
    assert ready_engine.pool._timeout == 2
    ready_engine.dispose()
    request_engine.dispose()


def test_source_for_max_wait_bounds_advisory_lock_wait(
    settings_factory: Any,
    database_url: str,
) -> None:
    settings = settings_factory()
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with psycopg.connect(database_url, autocommit=True) as holder:
            holder.execute(
                "SELECT pg_advisory_lock(%s)", (TIDAL_TOKEN_LOCK_KEY,)
            )
            try:
                with factory() as db:
                    started = time.monotonic()
                    with pytest.raises(ProviderBlocked) as excinfo:
                        source_for(db, settings, max_wait=0.1)
                    elapsed = time.monotonic() - started
            finally:
                holder.execute(
                    "SELECT pg_advisory_unlock(%s)", (TIDAL_TOKEN_LOCK_KEY,)
                )
        assert excinfo.value.provider == "tidal"
        assert 0.05 <= elapsed < 1.0
    finally:
        engine.dispose()


def test_locked_token_refresh_max_wait_bounds_advisory_lock(
    settings_factory: Any,
    database_url: str,
) -> None:
    settings = settings_factory()
    engine = create_engine_from_url(database_url)

    class FakeTidalSession:
        def token_refresh(self, refresh_token: str) -> bool:
            del refresh_token
            return True

    session = FakeTidalSession()
    tidal_provider._install_locked_token_refresh(
        session,
        db_engine=engine,
        link_id=1,
        settings=settings,
        state={"expected_secret": "stored"},
        deadline=tidal_provider._WebDeadline(0.1),
    )
    try:
        with psycopg.connect(database_url, autocommit=True) as holder:
            holder.execute(
                "SELECT pg_advisory_lock(%s)", (TIDAL_TOKEN_LOCK_KEY,)
            )
            try:
                started = time.monotonic()
                with pytest.raises(ProviderBlocked):
                    session.token_refresh("refresh")
                elapsed = time.monotonic() - started
            finally:
                holder.execute(
                    "SELECT pg_advisory_unlock(%s)", (TIDAL_TOKEN_LOCK_KEY,)
                )
        assert 0.05 <= elapsed < 1.0
    finally:
        engine.dispose()


def test_limiter_boundary_shares_cumulative_deadline_across_admits(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from musicbuddy.core.settings_store import AppSettings

    engine = create_engine_from_url(database_url)
    waits: list[float | None] = []

    def slow_acquire(
        acquire_engine: Any,
        host: str,
        *,
        rate: float,
        burst: int,
        **kwargs: Any,
    ) -> None:
        del acquire_engine, host, rate, burst
        waits.append(kwargs.get("max_wait"))
        time.sleep(0.1)

    monkeypatch.setattr(tidal_provider.limiter, "acquire", slow_acquire)
    try:
        boundary = tidal_provider._LimiterBoundary(
            engine,
            AppSettings(tidal_rps=1.0, tidal_burst=1),
            deadline=tidal_provider._WebDeadline(0.25),
        )
        with pytest.raises(ProviderBlocked):
            for _ in range(10):
                boundary.admit()
        assert len(waits) >= 2
        assert waits[0] is not None and waits[1] is not None
        assert waits[0] > waits[1] + 0.05
        assert all(value is not None and value <= 0.25 for value in waits)
    finally:
        engine.dispose()


def test_plex_webhook_closes_check_transaction_before_reading_body(
    app: Any,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with app.state.session_factory() as db:
        db.add(
            Link(
                key="plex_webhook",
                user_id=None,
                secret=hash_token("hook-secret"),
                extra={},
            )
        )
        db.commit()
    engine = app.state.engine
    checked_out: list[int] = []
    body = (
        b"--bb\r\n"
        b'Content-Disposition: form-data; name="payload"\r\n\r\n'
        b'{"event":"media.unknown"}\r\n'
        b"--bb--\r\n"
    )

    async def fake_read_body(request: Any, limit: int) -> bytes:
        del request, limit
        checked_out.append(int(engine.pool.checkedout()))
        return body

    monkeypatch.setattr(ingest_api, "_read_body", fake_read_body)
    response = client.post(
        "/hooks/plex/hook-secret",
        headers={"content-type": "multipart/form-data; boundary=bb"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {}
    assert checked_out == [0]


def test_catalog_endpoints_release_request_connection_before_provider_call(
    app: Any,
    client: TestClient,
) -> None:
    assert bootstrap_login(client).status_code == 200
    engine = app.state.engine
    checked_out: list[int] = []

    class CheckingProvider(FakeSourceProvider):
        def search(self, q: str) -> dict[str, Any]:
            checked_out.append(int(engine.pool.checkedout()))
            return super().search(q)

        def discography(
            self,
            artist_id: str,
            *,
            on_page: Any = None,
        ) -> list[dict[str, Any]]:
            del on_page
            checked_out.append(int(engine.pool.checkedout()))
            return []

    app.state.tidal_source_provider = CheckingProvider()
    search = client.get("/api/catalog?q=echo")
    assert search.status_code == 200, search.text
    albums = client.get("/api/catalog/artists/1001/albums")
    assert albums.status_code == 200, albums.text
    assert checked_out == [0, 0]


async def test_mixed_load_single_worker_keeps_probes_responsive(
    settings_factory: Any,
) -> None:
    app = create_app(settings_factory())
    limiter_state = anyio.to_thread.current_default_thread_limiter()
    original_tokens = limiter_state.total_tokens
    entered = threading.Event()
    release = threading.Event()

    class BlockingProvider(FakeSourceProvider):
        def search(self, q: str) -> dict[str, Any]:
            entered.set()
            release.wait(5.0)
            return super().search(q)

    app.state.tidal_source_provider = BlockingProvider()
    transport = httpx.ASGITransport(app=app)
    tasks: list[asyncio.Task[Any]] = []
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            session = await client.get("/api/session")
            assert session.status_code == 200
            csrf = session.json()["csrf"]
            login = await client.post(
                "/api/auth/bootstrap",
                json={
                    "username": BOOTSTRAP_USERNAME,
                    "password": BOOTSTRAP_PASSWORD,
                },
                headers=mutation_headers(str(csrf)),
            )
            assert login.status_code == 200, login.text

            limiter_state.total_tokens = 1
            tasks.append(
                asyncio.create_task(client.get("/api/catalog?q=echo"))
            )
            deadline = time.monotonic() + 3.0
            while not entered.is_set():
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)

            tasks.append(
                asyncio.create_task(
                    client.post(
                        "/api/listens/import",
                        data={"format": "lastfm_csv"},
                        files={
                            "file": (
                                "history.csv",
                                b"Artist,Album,Track,\"31 Jan 2020 12:34\"\n",
                                "text/csv",
                            )
                        },
                    )
                )
            )
            tasks.append(
                asyncio.create_task(
                    client.post(
                        "/hooks/plex/wrong-secret",
                        content=b"{}",
                        headers={"content-type": "application/json"},
                    )
                )
            )
            await asyncio.sleep(0.05)
            assert not tasks[1].done()
            assert not tasks[2].done()

            health_started = time.monotonic()
            health = await asyncio.wait_for(
                client.get("/healthz"), timeout=1.0
            )
            health_elapsed = time.monotonic() - health_started
            assert health.status_code == 200
            assert health_elapsed < 1.0

            ready_started = time.monotonic()
            ready = await asyncio.wait_for(
                client.get("/readyz"), timeout=4.0
            )
            ready_elapsed = time.monotonic() - ready_started
            assert ready.status_code in (200, 503)
            assert ready.json()["status"] in ("ready", "not ready")
            assert ready_elapsed < 4.0
    finally:
        release.set()
        limiter_state.total_tokens = original_tokens
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def test_readiness_engine_sets_connect_and_statement_timeouts(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import event, text

    from musicbuddy.db import session as session_module

    captured: dict[str, Any] = {}
    real_create_engine = session_module.create_engine

    def capture_create_engine(url: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_create_engine(url, **kwargs)

    monkeypatch.setattr(session_module, "create_engine", capture_create_engine)
    engine = session_module.create_readiness_engine_from_url(database_url)
    try:
        connect_args = captured["connect_args"]
        assert connect_args == {"connect_timeout": 2}
        assert "options" not in connect_args
        with engine.connect() as connection:
            default_timeout = str(
                connection.execute(text("SHOW statement_timeout")).scalar_one()
            )
        observed: list[str] = []

        def record_timeout(
            conn: Any,
            cursor: Any,
            statement: str,
            parameters: Any,
            context: Any,
            executemany: bool,
        ) -> None:
            del cursor, parameters, context, executemany
            if statement.strip().upper() == "SELECT 1":
                with conn.connection.cursor() as probe:
                    probe.execute("SHOW statement_timeout")
                    row = probe.fetchone()
                if row is not None:
                    observed.append(str(row[0]))

        event.listen(engine, "after_cursor_execute", record_timeout)
        assert session_module.check_ready(engine) == (True, True)
        assert observed == ["2s"]
        with engine.connect() as connection:
            after_timeout = str(
                connection.execute(text("SHOW statement_timeout")).scalar_one()
            )
        assert after_timeout == default_timeout
    finally:
        engine.dispose()


def test_check_ready_logs_throttled_warning_on_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from musicbuddy.db import session as session_module

    class BrokenEngine:
        def connect(self) -> Any:
            raise psycopg.OperationalError(
                "connection failed password=top-secret"
            )

    monkeypatch.setattr(session_module, "_readiness_warning_times", {})
    monkeypatch.setattr(session_module.time, "monotonic", lambda: 1000.0)
    with caplog.at_level("WARNING", logger="musicbuddy.db.session"):
        assert session_module.check_ready(BrokenEngine()) == (False, False)
        assert session_module.check_ready(BrokenEngine()) == (False, False)
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "musicbuddy.db.session"
    ]
    assert len(messages) == 1
    assert "OperationalError" in messages[0]
    assert "top-secret" not in messages[0]
    assert "password=***" in messages[0]

    monkeypatch.setattr(session_module.time, "monotonic", lambda: 1061.0)
    with caplog.at_level("WARNING", logger="musicbuddy.db.session"):
        assert session_module.check_ready(BrokenEngine()) == (False, False)
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "musicbuddy.db.session"
    ]
    assert len(messages) == 2


def test_tidal_deadline_caps_request_timeout_and_keeps_worker_path(
    database_url: str,
) -> None:
    import requests
    from requests.adapters import BaseAdapter

    from musicbuddy.core.settings_store import AppSettings

    seen: list[Any] = []

    class RecordingAdapter(BaseAdapter):
        def send(
            self,
            request: Any,
            stream: bool = False,
            timeout: Any = None,
            verify: Any = True,
            cert: Any = None,
            proxies: Any = None,
        ) -> Any:
            del stream, verify, cert, proxies
            seen.append(timeout)
            response = requests.Response()
            response.status_code = 200
            response._content = b"{}"
            response.headers["Content-Type"] = "application/json"
            response.url = str(request.url)
            response.request = request
            return response

        def close(self) -> None:
            return None

    class FakeSession:
        token_type = "Bearer"
        access_token = "access"
        refresh_token = "refresh"
        expiry_time = datetime(2030, 1, 1, tzinfo=UTC)
        is_pkce = True

        def __init__(self) -> None:
            self.request_session = requests.Session()
            self.request_session.mount(
                "https://api.tidal.com/", RecordingAdapter()
            )

    engine = create_engine_from_url(database_url)
    session = FakeSession()
    try:
        TidalSourceProvider(
            session,
            engine=engine,
            app_settings=AppSettings(tidal_rps=1000.0, tidal_burst=10),
            deadline=tidal_provider._WebDeadline(1.5),
        )
        session.request_session.get("https://api.tidal.com/v1/artists/1001")
        assert len(seen) == 1
        timeout = seen[0]
        assert isinstance(timeout, tuple)
        assert all(0.5 <= float(part) <= 1.5 for part in timeout)

        short = tidal_provider._LimiterBoundary(
            None, deadline=tidal_provider._WebDeadline(0.01)
        )
        assert short.http_timeout(None) == (0.5, 0.5)
        assert short.http_timeout(5) == pytest.approx(0.5)
        worker = tidal_provider._LimiterBoundary(None)
        assert worker.http_timeout(None) is None
        assert worker.http_timeout(5) == 5
        assert worker.http_timeout((4, 9)) == (4, 9)
    finally:
        session.request_session.close()
        engine.dispose()


def test_limiter_max_wait_applies_local_statement_and_lock_timeouts(
    database_url: str,
) -> None:
    from sqlalchemy import event

    engine = create_engine_from_url(database_url)
    host = "limiter-deadline-sql.example.test"
    statements: list[str] = []
    try:
        with Session(engine) as db:
            db.add(
                RateBucket(
                    host=host,
                    tokens=0.0,
                    updated_at=datetime.now(UTC),
                )
            )
            db.commit()
        event.listen(
            engine,
            "before_cursor_execute",
            lambda conn, cursor, statement, parameters, context, executemany: (
                statements.append(statement)
            ),
        )
        with psycopg.connect(database_url) as holder:
            holder.execute(
                "SELECT 1 FROM rate_buckets WHERE host = %s FOR UPDATE", (host,)
            )
            try:
                started = time.monotonic()
                with pytest.raises(ProviderBlocked) as excinfo:
                    limiter.acquire(
                        engine,
                        host,
                        rate=1.0,
                        burst=1,
                        max_wait=0.1,
                    )
                elapsed = time.monotonic() - started
            finally:
                holder.rollback()
        assert excinfo.value.provider == "tidal"
        assert 0.05 <= elapsed < 1.0
        assert any(
            "statement_timeout" in statement and "lock_timeout" in statement
            for statement in statements
        )
    finally:
        engine.dispose()
