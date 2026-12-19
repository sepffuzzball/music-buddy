from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from musicbuddy.core import limiter, settings_store
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.db.music import Notification, ProviderState, RateBucket, UsageDaily
from musicbuddy.db.session import create_engine_from_url, make_session_factory


class FakeClock:
    """Deterministic clock whose sleep advances time instead of blocking."""

    def __init__(self, start: datetime) -> None:
        self.now = start
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def get(self) -> datetime:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture
def session_factory(database_url: str) -> Any:
    engine = create_engine_from_url(database_url)
    try:
        yield engine, make_session_factory(engine)
    finally:
        engine.dispose()


def test_token_bucket_paces_with_fake_clock(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    try:
        # burst allows immediate tokens, then each token needs 1/rate seconds.
        limiter.acquire(
            engine, "api.tidal.com", rate=2.0, burst=2, sleep=clock.sleep, now=clock.get
        )
        limiter.acquire(
            engine, "api.tidal.com", rate=2.0, burst=2, sleep=clock.sleep, now=clock.get
        )
        assert clock.sleeps == []
        limiter.acquire(
            engine, "api.tidal.com", rate=2.0, burst=2, sleep=clock.sleep, now=clock.get
        )
        assert clock.sleeps == [0.5]
        limiter.acquire(
            engine, "api.tidal.com", rate=2.0, burst=2, sleep=clock.sleep, now=clock.get
        )
        assert clock.sleeps == [0.5, 0.5]

        # Refilling is capped at burst: a long idle period only yields burst tokens.
        clock.now += timedelta(seconds=60)
        clock.sleeps.clear()
        for _ in range(2):
            limiter.acquire(
                engine, "api.tidal.com", rate=2.0, burst=2, sleep=clock.sleep, now=clock.get
            )
        assert clock.sleeps == []
        limiter.acquire(
            engine, "api.tidal.com", rate=2.0, burst=2, sleep=clock.sleep, now=clock.get
        )
        assert clock.sleeps == [0.5]
    finally:
        engine.dispose()


def test_concurrent_acquirers_share_one_persisted_bucket(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            limiter.acquire(
                engine,
                "shared.example.test",
                rate=10.0,
                burst=1,
                sleep=clock.sleep,
                now=clock.get,
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        # Only one token exists in the shared bucket, so exactly one request waits 0.1 s.
        assert len(clock.sleeps) == 1
        assert clock.sleeps[0] == pytest.approx(0.1)
        with Session(engine) as db:
            row = db.get(RateBucket, "shared.example.test")
            assert row is not None
            assert row.tokens == pytest.approx(0.0)
    finally:
        engine.dispose()


def test_backoff_doubles_pauses_six_hours_and_notifies(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.backoff_until is not None
            first = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 55 <= first <= 66

        limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 2
            assert state.backoff_until is not None
            second = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 115 <= second <= 126
            assert state.paused_until is None
            assert db.scalar(select(func.count(Notification.id))) == 0

        limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            # A fresh strike cycle starts after the pause.
            assert state.consecutive_429 == 0
            assert state.backoff_until is not None
            third = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 235 <= third <= 246
            assert state.paused_until is not None
            pause = (state.paused_until - datetime.now(UTC)).total_seconds()
            assert 5.9 * 3600 <= pause <= 6.1 * 3600
            notifications = db.scalars(select(Notification)).all()
            assert len(notifications) == 1
            note = notifications[0]
            assert note.user_id is None
            assert note.kind == "provider_paused"
            assert note.title
            assert note.body
            assert note.dedupe_key == (
                f"provider_paused:tidal:{state.paused_until.isoformat()}"
            )

        blocked = None
        with Session(engine) as db:
            blocked = limiter.blocked_until(db, "tidal")
        assert blocked is not None
        assert blocked == state.paused_until

        # A success resets the 429 streak and clears the backoff.
        limiter.record_response(engine, "tidal", 200)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 0
            assert state.backoff_until is None
        limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.backoff_until is not None
            reset = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert reset <= 66
    finally:
        engine.dispose()


def test_retry_after_and_other_5xx(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        limiter.record_response(engine, "tidal", 429, retry_after=300)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None and state.backoff_until is not None
            assert 295 <= (state.backoff_until - datetime.now(UTC)).total_seconds() <= 306

        # A newer 429 deadline is kept when Retry-After is smaller.
        limiter.record_response(engine, "tidal", 429, retry_after=10)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None and state.backoff_until is not None
            assert 290 <= (state.backoff_until - datetime.now(UTC)).total_seconds() <= 306

        # Other 5xx honor Retry-After only and do not count as 429s.
        limiter.record_response(engine, "tidal", 503, retry_after=45)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 2
            assert state.backoff_until is not None
            assert 40 <= (state.backoff_until - datetime.now(UTC)).total_seconds() <= 50

        limiter.record_response(engine, "tidal", 500)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 2
    finally:
        engine.dispose()


def test_blocked_until_ignores_past_values(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        with Session(engine) as db:
            assert limiter.blocked_until(db, "tidal") is None
        limiter.record_response(engine, "tidal", 503, retry_after=0.01)
        with Session(engine) as db:
            db.get(ProviderState, "tidal")
        with Session(engine) as db:
            row = db.get(ProviderState, "tidal")
            assert row is not None
            row.backoff_until = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()
        with Session(engine) as db:
            assert limiter.blocked_until(db, "tidal") is None
    finally:
        engine.dispose()


def test_record_usage_caps_and_timezone_day(
    session_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, factory = session_factory
    try:
        fixed = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        monkeypatch.setattr(limiter, "utcnow", lambda: fixed)
        with factory() as db:
            # Kiritimati is UTC+14, so noon UTC is already 2026-01-02 locally.
            settings_store.update(db, {"timezone": "Pacific/Kiritimati"})
            limiter.record_usage(db, "tidal", tracks=2, bytes_=1000)
            limiter.record_usage(db, "tidal", tracks=1, bytes_=500)
        with factory() as db:
            rows = db.scalars(select(UsageDaily)).all()
            assert len(rows) == 1
            row = rows[0]
            assert row.day.isoformat() == "2026-01-02"
            assert row.provider == "tidal"
            assert row.tracks == 3
            assert row.bytes == 1500
            tz = "Pacific/Kiritimati"
            assert (
                limiter.caps_reached(
                    db, AppSettings(timezone=tz, daily_tracks=4, daily_gb=1)
                )
                is False
            )
            assert (
                limiter.caps_reached(
                    db, AppSettings(timezone=tz, daily_tracks=3, daily_gb=1)
                )
                is True
            )
            assert (
                limiter.caps_reached(
                    db, AppSettings(timezone=tz, daily_tracks=10, daily_gb=0.000001)
                )
                is True
            )
            assert (
                limiter.caps_reached(
                    db, AppSettings(timezone=tz, daily_tracks=10, daily_gb=10)
                )
                is False
            )
    finally:
        engine.dispose()


def test_caps_reached_without_usage_is_false(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            assert limiter.caps_reached(db, AppSettings()) is False
    finally:
        engine.dispose()


def test_in_quiet_hours_crosses_midnight_and_uses_timezone() -> None:
    quiet = AppSettings(
        quiet_hours_start="22:00",
        quiet_hours_end="06:00",
        timezone="America/New_York",
    )
    # 03:00 UTC is 22:00 EST (previous day).
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 3, 0, tzinfo=UTC), quiet) is True
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 4, 0, tzinfo=UTC), quiet) is True
    # 06:00 local is the exclusive end.
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 11, 0, tzinfo=UTC), quiet) is False
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 12, 0, tzinfo=UTC), quiet) is False
    # 21:59 local is still outside.
    assert limiter.in_quiet_hours(datetime(2026, 1, 2, 2, 59, tzinfo=UTC), quiet) is False
    assert limiter.in_quiet_hours(datetime(2026, 1, 2, 3, 0, tzinfo=UTC), quiet) is True
    # Naive timestamps are interpreted as UTC.
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 3, 30), quiet) is True

    daytime = AppSettings(
        quiet_hours_start="09:00",
        quiet_hours_end="17:00",
        timezone="Europe/Berlin",
    )
    # 08:00 UTC is 09:00 CET in winter.
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 8, 0, tzinfo=UTC), daytime) is True
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 7, 59, tzinfo=UTC), daytime) is False
    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 16, 0, tzinfo=UTC), daytime) is False

    assert limiter.in_quiet_hours(datetime(2026, 1, 1, 12, 0, tzinfo=UTC), AppSettings()) is False


def test_disk_guard_uses_free_percentage(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = SimpleNamespace(f_bavail=50, f_blocks=1000, f_frsize=4096)
    monkeypatch.setattr(limiter, "statvfs", lambda path: stats)
    settings = AppSettings(disk_min_free_pct=10.0)
    assert limiter.disk_ok(Path("/library"), settings) is False

    stats_ok = SimpleNamespace(f_bavail=100, f_blocks=1000, f_frsize=4096)
    monkeypatch.setattr(limiter, "statvfs", lambda path: stats_ok)
    assert limiter.disk_ok(Path("/library"), settings) is True

    stats_zero = SimpleNamespace(f_bavail=0, f_blocks=1000, f_frsize=4096)
    monkeypatch.setattr(limiter, "statvfs", lambda path: stats_zero)
    assert limiter.disk_ok(Path("/library"), AppSettings(disk_min_free_pct=0.0)) is True

    def failing(path: Any) -> Any:
        raise OSError("missing")

    monkeypatch.setattr(limiter, "statvfs", failing)
    assert limiter.disk_ok(Path("/missing"), settings) is False


def test_throttle_keeps_average_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    sleeps: list[float] = []

    def monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    monkeypatch.setattr(limiter.time, "monotonic", monotonic)
    monkeypatch.setattr(limiter.time, "sleep", fake_sleep)
    throttle = limiter.Throttle(1_000_000.0)
    throttle.consume(1_000_000)
    assert sleeps == [pytest.approx(1.0)]
    throttle.consume(500_000)
    assert len(sleeps) == 2
    assert sleeps[1] == pytest.approx(0.5)
    assert sum(sleeps) == pytest.approx(1.5)


def test_quiet_and_timezone_helpers_are_pure() -> None:
    settings = AppSettings(quiet_hours_start="22:00", quiet_hours_end="06:00", timezone="UTC")
    local = datetime(2026, 1, 1, 23, 0, tzinfo=ZoneInfo("UTC"))
    assert limiter.in_quiet_hours(local, settings) is True


def test_out_of_order_clocks_give_no_extra_credit(database_url: str) -> None:
    engine1 = create_engine_from_url(database_url)
    engine2 = create_engine_from_url(database_url)
    later = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    host = "out-of-order.example.test"
    try:
        with Session(engine2) as db:
            db.add(RateBucket(host=host, tokens=0.0, updated_at=later))
            db.commit()
        earlier = later - timedelta(seconds=2)
        clock = FakeClock(earlier)
        limiter.acquire(
            engine1,
            host,
            rate=10.0,
            burst=1,
            sleep=clock.sleep,
            now=clock.get,
        )
        # The backwards clock cannot refill until the future updated_at passes,
        # and the stored timestamp must never move backwards.
        assert clock.sleeps == [pytest.approx(2.1)]
        with Session(engine2) as db:
            row = db.get(RateBucket, host)
            assert row is not None
            assert row.tokens == pytest.approx(0.0)
            assert abs(
                (row.updated_at - (later + timedelta(seconds=0.1))).total_seconds()
            ) < 0.001
    finally:
        engine1.dispose()
        engine2.dispose()


def test_bucket_lock_is_released_during_sleep(database_url: str) -> None:
    engine1 = create_engine_from_url(database_url)
    engine2 = create_engine_from_url(database_url)
    start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    host = "lock-release.example.test"
    sleeps: list[float] = []
    current = start
    try:
        with Session(engine1) as db:
            db.add(RateBucket(host=host, tokens=0.0, updated_at=start))
            db.commit()

        def fake_now() -> datetime:
            return current

        def fake_sleep(seconds: float) -> None:
            nonlocal current
            sleeps.append(seconds)
            # With the row lock still held this update would hit lock_timeout.
            with engine2.begin() as conn:
                conn.execute(text("SET LOCAL lock_timeout = '500ms'"))
                conn.execute(
                    update(RateBucket)
                    .where(RateBucket.host == host)
                    .values(tokens=1.0, updated_at=start)
                )
            current = current + timedelta(seconds=seconds)

        limiter.acquire(
            engine1,
            host,
            rate=1.0,
            burst=1,
            sleep=fake_sleep,
            now=fake_now,
        )
        assert sleeps == [pytest.approx(1.0)]
        with Session(engine2) as db:
            row = db.get(RateBucket, host)
            assert row is not None
            assert row.tokens == pytest.approx(0.0)
    finally:
        engine1.dispose()
        engine2.dispose()


def test_retry_after_7200_is_not_truncated(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        limiter.record_response(engine, "tidal", 429, retry_after=7200)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None and state.backoff_until is not None
            delay = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 7190 <= delay <= 7210
        limiter.record_response(engine, "tidal", 429, retry_after=200_000)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None and state.backoff_until is not None
            delay = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 86_390 <= delay <= 86_410
    finally:
        engine.dispose()


def test_late_success_does_not_clear_newer_backoff(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        started_before = datetime.now(UTC) - timedelta(seconds=10)
        limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            original_deadline = state.backoff_until
            assert original_deadline is not None
        limiter.record_response(
            engine, "tidal", 200, request_started_at=started_before
        )
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.backoff_until is not None
            assert abs(
                (state.backoff_until - original_deadline).total_seconds()
            ) < 0.001

        started_after = datetime.now(UTC) + timedelta(seconds=120)
        limiter.record_response(
            engine, "tidal", 200, request_started_at=started_after
        )
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 0
            assert state.backoff_until is None
    finally:
        engine.dispose()


def test_strike_cycle_resets_after_pause_and_notifies_with_dedupe(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    try:
        for _ in range(3):
            limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 0
            assert state.paused_until is not None
            first_pause = state.paused_until
            key = f"provider_paused:tidal:{first_pause.isoformat()}"
            notification = db.scalar(
                select(Notification).where(Notification.dedupe_key == key)
            )
            assert notification is not None
        limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
        limiter.record_response(engine, "tidal", 429)
        limiter.record_response(engine, "tidal", 429)
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 0
            assert state.paused_until is not None
            assert state.paused_until > first_pause
            assert db.scalar(select(func.count(Notification.id))) == 2
    finally:
        engine.dispose()
