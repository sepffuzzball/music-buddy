"""Tests for scheduler leader election and cron ticking (ARCH-02, JOB-01)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen, RelayOutbox
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist, Job, Notification, Release, SchedulerRun
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import control, monitor, scheduler, worker
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.tidal import TidalNotLinkedError


def _wait_try_become_leader(conn: Any, timeout: float = 5.0) -> bool:
    """Poll until the advisory lock is acquirable after a backend disconnect."""
    deadline = time.monotonic() + timeout
    while True:
        if scheduler.try_become_leader(conn) is True:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def test_leader_lock_is_exclusive_across_two_connections(database_url: str) -> None:
    engine1 = create_engine_from_url(database_url)
    engine2 = create_engine_from_url(database_url)
    try:
        with engine1.connect() as conn1:
            assert scheduler.try_become_leader(conn1) is True
            assert scheduler.holds_leader_lock(conn1) is True
            with engine2.connect() as conn2:
                assert scheduler.try_become_leader(conn2) is False
                assert scheduler.holds_leader_lock(conn2) is False
        engine1.dispose()
        with engine2.connect() as conn3:
            assert _wait_try_become_leader(conn3) is True
    finally:
        engine1.dispose()
        engine2.dispose()


def test_tick_fires_once_per_window_and_spreads_artists(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(
        db,
        {
            "schedules": {
                "release_check": "0 * * * *",
                "discography_sync": "0 2 * * *",
                "recycle_purge": "0 2 * * *",
                "link_health": "0 * * * *",
                "discovery": "0 3 * * *",
            }
        },
    )
    for index in range(1, 9):
        db.add(
            Artist(
                name=f"Artist {index}",
                monitored=index != 8,
                extra={},
            )
        )
    db.commit()

    # New or revised schedules initialize from now and do not fire immediately.
    init_now = datetime(2026, 1, 7, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init_now) == []
    assert db.scalars(select(Job)).all() == []

    # 2026-01-07 is a Wednesday (weekday 2): only id % 7 == 2 syncs.
    now = datetime(2026, 1, 7, 2, 0, tzinfo=UTC)
    fired = scheduler.tick(db, settings, now)
    assert fired == [
        "discography_sync",
        "link_health",
        "recycle_purge",
        "release_check",
    ]

    jobs = db.scalars(select(Job).order_by(Job.id)).all()
    by_kind: dict[str, list[Job]] = {}
    for job in jobs:
        by_kind.setdefault(job.kind, []).append(job)
    assert set(by_kind) == {
        "release_check",
        "discography_sync",
        "recycle_purge",
        "link_health",
    }
    assert len(by_kind["release_check"]) == 1
    assert by_kind["release_check"][0].priority == PRIORITY["discovery"]
    assert len(by_kind["discography_sync"]) == 1
    assert by_kind["discography_sync"][0].payload == {"artist_id": 2}
    assert by_kind["discography_sync"][0].priority == PRIORITY["backfill"]
    assert by_kind["recycle_purge"][0].priority == PRIORITY["upgrade"]
    assert by_kind["link_health"][0].priority == PRIORITY["discovery"]

    discovery_row = db.get(SchedulerRun, "discovery")
    assert discovery_row is not None
    assert discovery_row.last_run is None
    assert discovery_row.next_run == datetime(2026, 1, 7, 3, 0, tzinfo=UTC)
    assert "discovery" not in fired

    # Ticking again inside the same cron windows must not duplicate jobs.
    assert scheduler.tick(db, settings, now) == []
    assert len(db.scalars(select(Job)).all()) == len(jobs)

    # A missed window still fires only once when the worker catches up.
    later = datetime(2026, 1, 9, 5, 0, tzinfo=UTC)
    later_fired = scheduler.tick(db, settings, later)
    assert later_fired == [
        "discography_sync",
        "discovery",
        "link_health",
        "recycle_purge",
        "release_check",
    ]
    discography_jobs = db.scalars(
        select(Job).where(Job.kind == "discography_sync").order_by(Job.id)
    ).all()
    assert len(discography_jobs) == 2
    # 2026-01-09 is a Friday (weekday 4): only id % 7 == 4 syncs.
    assert discography_jobs[1].payload == {"artist_id": 4}
    discovery_jobs = db.scalars(
        select(Job).where(Job.kind == "discovery_refresh").order_by(Job.id)
    ).all()
    assert len(discovery_jobs) == 1
    assert discovery_jobs[0].user_id is None
    assert discovery_jobs[0].payload == {"scope": "all"}
    assert discovery_jobs[0].priority == PRIORITY["discovery"]
    discovery_row = db.get(SchedulerRun, "discovery")
    assert discovery_row is not None
    assert discovery_row.last_run is not None
    assert discovery_row.next_run == datetime(2026, 1, 10, 3, 0, tzinfo=UTC)


def test_tick_enqueues_nightly_discovery_refresh(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {"discovery": "0 3 * * *"}})
    init_now = datetime(2026, 1, 7, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init_now) == []
    assert db.scalars(select(Job)).all() == []

    due = datetime(2026, 1, 7, 3, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, due) == ["discovery"]
    jobs = db.scalars(select(Job).where(Job.kind == "discovery_refresh")).all()
    assert len(jobs) == 1
    assert jobs[0].user_id is None
    assert jobs[0].payload == {"scope": "all"}
    assert jobs[0].priority == PRIORITY["discovery"]
    assert jobs[0].status == "queued"

    assert scheduler.tick(db, settings, due) == []
    assert (
        len(db.scalars(select(Job).where(Job.kind == "discovery_refresh")).all()) == 1
    )

    jobs[0].status = "done"
    db.commit()
    next_night = datetime(2026, 1, 8, 3, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, next_night) == ["discovery"]
    assert (
        len(db.scalars(select(Job).where(Job.kind == "discovery_refresh")).all()) == 2
    )


def test_changed_schedule_revision_does_not_fire_immediately(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {"release_check": "0 * * * *"}})
    init = datetime(2026, 2, 1, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init) == []

    due = datetime(2026, 2, 1, 2, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, due) == ["release_check"]
    first_row = db.get(SchedulerRun, "release_check")
    assert first_row is not None
    first_revision = first_row.revision
    assert first_revision is not None
    assert first_row.next_run == datetime(2026, 2, 1, 3, 0, tzinfo=UTC)

    settings_store.update(db, {"schedules": {"release_check": "*/15 * * * *"}})
    changed_at = datetime(2026, 2, 1, 2, 5, tzinfo=UTC)
    assert scheduler.tick(db, settings, changed_at) == []
    assert len(db.scalars(select(Job).where(Job.kind == "release_check")).all()) == 1
    row = db.get(SchedulerRun, "release_check")
    assert row is not None
    assert row.revision != first_revision
    assert row.occurrence is None
    assert row.next_run == datetime(2026, 2, 1, 2, 15, tzinfo=UTC)

    assert scheduler.tick(db, settings, datetime(2026, 2, 1, 2, 15, tzinfo=UTC)) == [
        "release_check"
    ]

    # A timezone change also revises the schedule and reschedules from now.
    settings_store.update(db, {"timezone": "America/New_York"})
    tz_changed_at = datetime(2026, 2, 1, 2, 20, tzinfo=UTC)
    assert scheduler.tick(db, settings, tz_changed_at) == []
    tz_row = db.get(SchedulerRun, "release_check")
    assert tz_row is not None
    assert tz_row.next_run is not None
    assert tz_row.next_run > tz_changed_at


def test_dst_fold_fires_once_for_local_midnight_half_hour(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(
        db,
        {
            "timezone": "America/New_York",
            "schedules": {"release_check": "30 1 * * *"},
        },
    )
    # 2026-11-01 01:30 happens twice in America/New_York (EDT then EST).
    assert scheduler.tick(db, settings, datetime(2026, 11, 1, 4, 0, tzinfo=UTC)) == []
    first_fold = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert scheduler.tick(db, settings, first_fold) == ["release_check"]
    # Second 01:30 (EST, fold=1) must not fire again.
    second_fold = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    assert scheduler.tick(db, settings, second_fold) == []
    assert scheduler.tick(db, settings, datetime(2026, 11, 1, 7, 0, tzinfo=UTC)) == []
    jobs = db.scalars(select(Job).where(Job.kind == "release_check")).all()
    assert len(jobs) == 1
    # The next day fires normally.
    next_day = datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
    assert scheduler.tick(db, settings, next_day) == ["release_check"]
    row = db.get(SchedulerRun, "release_check")
    assert row is not None
    assert row.occurrence == next_day
    assert row.last_run == next_day


def test_late_tick_uses_latest_occurrence_local_weekday(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {"discography_sync": "0 2 * * *"}})
    for index in range(1, 8):
        db.add(Artist(name=f"Late Artist {index}", monitored=True, extra={}))
    db.commit()
    assert scheduler.tick(db, settings, datetime(2026, 1, 7, 1, 0, tzinfo=UTC)) == []
    # Miss several days; latest occurrence is Friday 2026-01-09 02:00 UTC.
    fired = scheduler.tick(db, settings, datetime(2026, 1, 9, 5, 0, tzinfo=UTC))
    assert fired == ["discography_sync"]
    jobs = db.scalars(select(Job).where(Job.kind == "discography_sync")).all()
    assert len(jobs) == 1
    assert jobs[0].payload == {"artist_id": 4}


def test_tick_enqueues_due_availability_checks_without_duplicates(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {}})
    artist = Artist(name="Due Artist", monitored=True, extra={})
    db.add(artist)
    db.flush()
    now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    due = Release(
        artist_id=artist.id,
        title="Due Release",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        status="announced",
        next_check=now,
        extra={},
    )
    later = Release(
        artist_id=artist.id,
        title="Later Release",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        status="announced",
        next_check=now.replace(hour=13),
        extra={},
    )
    available = Release(
        artist_id=artist.id,
        title="Available Release",
        kind="album",
        release_date=now.date(),
        source="musicbrainz",
        status="available",
        next_check=now,
        extra={},
    )
    db.add_all([due, later, available])
    db.commit()

    scheduler.tick(db, settings, now)
    jobs = db.scalars(select(Job).where(Job.kind == "availability_check")).all()
    assert len(jobs) == 1
    assert jobs[0].payload == {"release_id": due.id}

    scheduler.tick(db, settings, now)
    jobs = db.scalars(select(Job).where(Job.kind == "availability_check")).all()
    assert len(jobs) == 1


def test_tick_fires_plex_poll_and_enqueues_relay_listens_only_when_due(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {"plex_poll": "*/10 * * * *"}})
    init_now = datetime(2026, 1, 7, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init_now) == []
    assert db.scalars(select(Job)).all() == []

    user = User(
        name="Relay User",
        role="member",
        theme="system",
        auth_source="bootstrap",
        username="relay-user",
    )
    db.add(user)
    db.flush()
    listen = Listen(
        user_id=user.id,
        server_account_id=None,
        listened_at=init_now,
        source="plex_history",
        client="plex",
        artist_name="Artist",
        track_name="Track",
        match_status="pending",
        sources=["plex_history"],
        extra={},
    )
    db.add(listen)
    db.flush()
    future_attempt = init_now + timedelta(minutes=20)
    db.add(
        RelayOutbox(
            listen_id=listen.id,
            user_id=user.id,
            target="listenbrainz",
            state="pending",
            attempts=0,
            next_attempt_at=future_attempt,
        )
    )
    db.add(
        RelayOutbox(
            listen_id=listen.id,
            user_id=user.id,
            target="lastfm",
            state="sent",
            attempts=1,
            next_attempt_at=None,
        )
    )
    db.commit()

    now = datetime(2026, 1, 7, 1, 10, tzinfo=UTC)
    assert scheduler.tick(db, settings, now) == ["plex_poll"]
    kinds = db.scalars(select(Job.kind).order_by(Job.id)).all()
    assert kinds == ["plex_poll"]

    due_now = datetime(2026, 1, 7, 1, 20, tzinfo=UTC)
    assert scheduler.tick(db, settings, due_now) == ["plex_poll"]
    kinds = db.scalars(select(Job.kind).order_by(Job.id)).all()
    assert kinds == ["plex_poll", "relay_listens"]
    relay_job = db.scalar(select(Job).where(Job.kind == "relay_listens"))
    assert relay_job is not None
    assert relay_job.user_id is None
    assert relay_job.payload == {}
    assert relay_job.priority == PRIORITY["backfill"]

    assert scheduler.tick(db, settings, due_now) == []
    kinds = db.scalars(select(Job.kind).order_by(Job.id)).all()
    assert kinds == ["plex_poll", "relay_listens"]


def test_tick_enqueues_listen_match_without_plex_configured(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {"listen_match": "*/30 * * * *"}})
    init_now = datetime(2026, 1, 7, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init_now) == []
    assert db.scalars(select(Job)).all() == []

    due = datetime(2026, 1, 7, 1, 30, tzinfo=UTC)
    assert scheduler.tick(db, settings, due) == ["listen_match"]
    jobs = db.scalars(select(Job)).all()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.kind == "listen_match"
    assert job.user_id is None
    assert job.payload == {}
    assert job.priority == PRIORITY["backfill"]


def test_leader_election_enqueues_startup_plex_poll_once(database_url: str) -> None:
    first_engine = create_engine_from_url(database_url)
    second_engine = create_engine_from_url(database_url)
    check_engine = create_engine_from_url(database_url)
    try:
        with first_engine.connect() as first:
            assert scheduler.try_become_leader(first) is True
        first_engine.dispose()
        with second_engine.connect() as second:
            assert _wait_try_become_leader(second) is True
        second_engine.dispose()

        with check_engine.connect() as check:
            kinds = check.execute(
                select(Job.kind).where(Job.kind == "plex_poll")
            ).scalars().all()
        assert list(kinds) == ["plex_poll"]
    finally:
        first_engine.dispose()
        second_engine.dispose()
        check_engine.dispose()


def test_worker_leader_retry_and_lost_lock_detection(
    database_url: str, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    engine1 = worker._create_leader_engine(database_url)
    engine2 = worker._create_leader_engine(database_url)
    tick_engine = create_engine_from_url(database_url)
    try:
        first = worker._try_leader(engine1)
        assert first is not None
        assert scheduler.holds_leader_lock(first) is True
        assert worker._try_leader(engine2) is None

        # A dropped leader connection releases the lock so the next loop retries.
        worker._drop_leader(first)
        second = worker._try_leader(engine2)
        assert second is not None
        assert scheduler.holds_leader_lock(second) is True
        # Real tick writes commit on a separate pooled connection without losing its lock.
        worker._tick_on_leader(second, settings, tick_engine)
        assert scheduler.holds_leader_lock(second) is True

        # Losing the advisory lock is detected before a tick can write anything.
        second.exec_driver_sql(
            "SELECT pg_advisory_unlock(%s)", (scheduler.SCHEDULER_LOCK_KEY,)
        )
        with pytest.raises(RuntimeError, match="leadership lost"):
            worker._tick_on_leader(second, settings, tick_engine)
        worker._drop_leader(second)

        # The next attempt reconnects and becomes leader again.
        third = worker._try_leader(engine1)
        assert third is not None
        assert scheduler.holds_leader_lock(third) is True
        worker._drop_leader(third)
    finally:
        tick_engine.dispose()
        engine1.dispose()
        engine2.dispose()


def test_drop_leader_invalidates_connection_when_unlock_fails(database_url: str) -> None:
    engine1 = worker._create_leader_engine(database_url)
    engine2 = worker._create_leader_engine(database_url)
    try:
        leader = worker._try_leader(engine1)
        assert leader is not None

        class FailingUnlock:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def rollback(self) -> None:
                self._inner.rollback()

            def exec_driver_sql(self, sql: str, params: Any = ()) -> Any:
                del sql, params
                raise RuntimeError("unlock failed")

            def invalidate(self) -> None:
                self._inner.invalidate()

            def close(self) -> None:
                self._inner.close()

        worker._drop_leader(FailingUnlock(leader))  # type: ignore[arg-type]

        replacement = worker._try_leader(engine2)
        assert replacement is not None
        assert scheduler.holds_leader_lock(replacement) is True
        worker._drop_leader(replacement)
    finally:
        engine1.dispose()
        engine2.dispose()


def test_worker_loop_tick_commits_for_independent_connection(
    database_url: str, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings: Settings = settings_factory()
    monkeypatch.setattr(control, "_shutdown_event", threading.Event())
    now = utcnow()
    engine = create_engine_from_url(database_url)
    try:
        with make_session_factory(engine)() as setup:
            settings_store.update(setup, {"schedules": {"release_check": "0 * * * *"}})
            assert scheduler.tick(setup, settings, now - timedelta(days=1)) == []
            row = setup.get(SchedulerRun, "release_check")
            assert row is not None
            row.next_run = now - timedelta(minutes=1)
            row.occurrence = None
            row.last_run = None
            artist = Artist(name="Loop Artist", tidal_id="1001", monitored=True, extra={})
            setup.add(artist)
            setup.flush()
            release = Release(
                artist_id=artist.id,
                title="Loop Album",
                kind="album",
                release_date=now.date(),
                source="musicbrainz",
                status="announced",
                first_check=now - timedelta(days=1),
                next_check=now - timedelta(minutes=1),
                extra={},
            )
            setup.add(release)
            setup.commit()
    finally:
        engine.dispose()

    class _FakeApp:
        def open(self) -> Any:
            class _Context:
                def __enter__(self) -> None:
                    return None

                def __exit__(self, *args: Any) -> None:
                    return None

            return _Context()

    class _StopLoop(Exception):
        pass

    observed: dict[str, Any] = {}

    def fake_sleep(seconds: float, stop_event: Any) -> None:
        del seconds, stop_event
        check_engine = create_engine_from_url(database_url)
        try:
            with make_session_factory(check_engine)() as check:
                row = check.get(SchedulerRun, "release_check")
                observed["last_run"] = row.last_run if row is not None else None
                observed["occurrence"] = row.occurrence if row is not None else None
                observed["kinds"] = sorted(
                    check.scalars(select(Job.kind)).all()
                )
        finally:
            check_engine.dispose()
        raise _StopLoop()

    monkeypatch.setattr(worker, "create_worker_app", lambda *args, **kwargs: _FakeApp())
    monkeypatch.setattr(worker, "_install_signal_handlers", lambda stop: None)
    monkeypatch.setattr(worker, "_drain_queue", lambda settings_arg, stop: None)
    monkeypatch.setattr(
        worker, "_deliver_notifications", lambda settings_arg: None
    )
    monkeypatch.setattr(worker, "_interruptible_sleep", fake_sleep)

    with pytest.raises(_StopLoop):
        worker.run_worker(database_url, settings)

    assert isinstance(observed.get("last_run"), datetime)
    assert isinstance(observed.get("occurrence"), datetime)
    assert observed.get("kinds") == ["availability_check", "plex_poll", "release_check"]


def test_unlinked_availability_job_parks_release_and_tick_does_not_reenqueue(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {}})
    fixed_now = utcnow()
    monkeypatch.setattr(monitor, "utcnow", lambda: fixed_now)
    artist = Artist(name="Unlinked Artist", tidal_id="1001", monitored=True, extra={})
    db.add(artist)
    db.flush()
    release = Release(
        artist_id=artist.id,
        title="Unlinked Album",
        kind="album",
        release_date=fixed_now.date(),
        source="musicbrainz",
        status="announced",
        first_check=fixed_now - timedelta(days=1),
        next_check=fixed_now - timedelta(minutes=1),
        extra={},
    )
    db.add(release)
    db.commit()

    assert scheduler.tick(db, settings, fixed_now) == []
    jobs = db.scalars(select(Job).where(Job.kind == "availability_check")).all()
    assert len(jobs) == 1
    job = jobs[0]
    job.status = "running"
    job.claim_token = "scheduler-token"
    db.commit()

    def unlinked(db_arg: Session, settings_arg: Settings) -> Any:
        del db_arg, settings_arg
        raise TidalNotLinkedError("TIDAL download account is not linked")

    monkeypatch.setattr(monitor, "source_for", unlinked)
    monitor.handle(db, job, settings)
    db.refresh(release)
    assert release.status == "announced"
    assert release.next_check == fixed_now + timedelta(hours=6)
    assert release.extra.get("blocked_reason") == "tidal_unlinked"
    notifications = db.scalars(
        select(Notification).where(Notification.dedupe_key == "tidal_unlinked")
    ).all()
    assert len(notifications) == 1
    assert notifications[0].user_id is None

    job.status = "done"
    job.claim_token = None
    db.commit()
    assert scheduler.tick(db, settings, fixed_now) == []
    jobs = db.scalars(select(Job).where(Job.kind == "availability_check")).all()
    assert len(jobs) == 1


def test_worker_ticks_before_bounded_drain_and_never_starves(
    database_url: str, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings: Settings = settings_factory()
    monkeypatch.setattr(control, "_shutdown_event", threading.Event())

    class _FakeApp:
        def open(self) -> Any:
            class _Context:
                def __enter__(self) -> None:
                    return None

                def __exit__(self, *args: Any) -> None:
                    return None

            return _Context()

    events: list[str] = []

    def fake_tick(db: Session, settings_arg: Settings, now: datetime) -> list[str]:
        del db, settings_arg, now
        events.append("tick")
        return []

    def fake_run_next(settings_arg: Settings) -> bool:
        del settings_arg
        events.append("job")
        return True

    def fake_deliver(settings_arg: Settings) -> None:
        del settings_arg
        events.append("notify")

    sleep_calls = {"count": 0}

    class _StopLoop(Exception):
        pass

    def fake_sleep(seconds: float, stop_event: Any) -> None:
        del seconds, stop_event
        events.append("sleep")
        sleep_calls["count"] += 1
        if sleep_calls["count"] >= 2:
            raise _StopLoop()

    monkeypatch.setattr(worker, "create_engine_from_url", create_engine_from_url)
    monkeypatch.setattr(worker, "create_worker_app", lambda *args, **kwargs: _FakeApp())
    monkeypatch.setattr(worker, "_install_signal_handlers", lambda stop: None)
    monkeypatch.setattr(worker.scheduler, "tick", fake_tick)
    monkeypatch.setattr(worker, "run_next", fake_run_next)
    monkeypatch.setattr(worker, "_deliver_notifications", fake_deliver)
    monkeypatch.setattr(worker, "_interruptible_sleep", fake_sleep)
    monkeypatch.setattr(worker, "MAX_DRAIN_JOBS", 2)
    monkeypatch.setattr(worker, "MAX_DRAIN_SECONDS", 60.0)

    with pytest.raises(_StopLoop):
        worker.run_worker(database_url, settings)

    # Each loop ticks first, drains at most two jobs, then delivers notifications
    # and sleeps; a deep queue cannot postpone the next tick.
    assert events == [
        "tick",
        "job",
        "job",
        "notify",
        "sleep",
        "tick",
        "job",
        "job",
        "notify",
        "sleep",
    ]


def test_worker_sleep_slices_are_short_and_check_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = threading.Event()
    monkeypatch.setattr(control, "_shutdown_event", event)
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        control.request_shutdown()

    monkeypatch.setattr(worker.time, "sleep", fake_sleep)
    worker._interruptible_sleep(5.0, threading.Event())
    assert sleeps == [0.5]
    assert control.shutdown_requested() is True
