"""Background worker: job dispatch loop and scheduler leader (JOB-01, REL-02)."""

from __future__ import annotations

import signal
import threading
import time
from types import FrameType

from procrastinate import App, PsycopgConnector
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from musicbuddy.core import notify
from musicbuddy.core.config import DEMO_APP_KEY, Settings, load_settings
from musicbuddy.core.security import utcnow
from musicbuddy.db.session import (
    create_engine_from_url,
    make_session_factory,
    to_psycopg_conninfo,
    to_sqlalchemy_url,
)
from musicbuddy.jobs import control, scheduler
from musicbuddy.jobs.dispatch import run_next

RUN_NEXT_CRON = "* * * * * */5"
WORKER_POLL_SECONDS = 5.0
MAX_DRAIN_JOBS = 10
MAX_DRAIN_SECONDS = 5.0
SLEEP_SLICE_SECONDS = 0.5


def _worker_settings(database_url: str) -> Settings:
    try:
        loaded = load_settings()
    except ValueError:
        loaded = None
    if loaded is not None and not loaded.demo_mode and loaded.database_url == database_url:
        return loaded
    return Settings(database_url=database_url, app_key=DEMO_APP_KEY)


def create_worker_app(database_url: str, settings: Settings | None = None) -> App:
    connector = PsycopgConnector(conninfo=to_psycopg_conninfo(database_url))
    app = App(connector=connector)
    worker_settings = settings or _worker_settings(database_url)

    @app.periodic(
        cron=RUN_NEXT_CRON,
        periodic_id="run_next",
        queueing_lock="musicbuddy.run_next",
        lock="musicbuddy.run_next",
    )
    @app.task(name="musicbuddy.run_next")
    def _run_next_task(timestamp: int) -> None:
        run_next(worker_settings)

    return app


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def _handle(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        control.request_shutdown()
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)


def _create_leader_engine(database_url: str) -> Engine:
    """Create a non-pooled engine so closing a leader closes its backend."""
    return create_engine(
        to_sqlalchemy_url(database_url),
        poolclass=NullPool,
        future=True,
    )


def _try_leader(engine: Engine) -> Connection | None:
    candidate: Connection | None = None
    try:
        candidate = engine.connect()
        if scheduler.try_become_leader(candidate):
            # End the lock-probe transaction; only the session lock remains.
            candidate.commit()
            return candidate
    except Exception:
        pass
    if candidate is not None:
        try:
            candidate.rollback()
        except Exception:
            pass
        try:
            candidate.close()
        except Exception:
            pass
    return None


def _tick_on_leader(
    leader_conn: Connection,
    settings: Settings,
    engine: Engine | None = None,
) -> None:
    if not scheduler.holds_leader_lock(leader_conn):
        raise RuntimeError("Scheduler leadership lost")
    if leader_conn.in_transaction():
        leader_conn.rollback()
    tick_engine = engine if engine is not None else create_engine_from_url(settings.database_url)
    try:
        factory = make_session_factory(tick_engine)
        with factory() as db:
            scheduler.tick(db, settings, utcnow())
    finally:
        if engine is None:
            tick_engine.dispose()


def _drop_leader(leader_conn: Connection | None) -> None:
    if leader_conn is None:
        return
    try:
        leader_conn.rollback()
    except Exception:
        try:
            leader_conn.invalidate()
        except Exception:
            pass
        try:
            leader_conn.close()
        except Exception:
            pass
        return
    unlocked = False
    try:
        unlocked = bool(
            leader_conn.exec_driver_sql(
                "SELECT pg_advisory_unlock(%s)", (scheduler.SCHEDULER_LOCK_KEY,)
            ).scalar_one()
        )
    except Exception:
        unlocked = False
    if unlocked:
        try:
            leader_conn.commit()
        except Exception:
            try:
                leader_conn.invalidate()
            except Exception:
                pass
    else:
        try:
            leader_conn.invalidate()
        except Exception:
            pass
    try:
        leader_conn.close()
    except Exception:
        pass


def _drain_queue(settings: Settings, stop_event: threading.Event) -> None:
    started = time.monotonic()
    for _ in range(MAX_DRAIN_JOBS):
        if stop_event.is_set() or control.shutdown_requested():
            return
        if time.monotonic() - started >= MAX_DRAIN_SECONDS:
            return
        if not run_next(settings):
            return


def _deliver_notifications(settings: Settings) -> None:
    engine = create_engine_from_url(settings.database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            notify.deliver_pending(db, app_key=settings.app_key)
    finally:
        engine.dispose()


def _interruptible_sleep(seconds: float, stop_event: threading.Event) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if stop_event.is_set() or control.shutdown_requested():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(SLEEP_SLICE_SECONDS, remaining))


def run_worker(database_url: str, settings: Settings | None = None) -> None:
    """Run the dispatch loop, ticking the scheduler on the elected leader."""
    worker_settings = settings or _worker_settings(database_url)
    stop_event = threading.Event()
    _install_signal_handlers(stop_event)
    app = create_worker_app(database_url, worker_settings)
    engine = create_engine_from_url(database_url)
    leader_engine = _create_leader_engine(database_url)
    leader_conn: Connection | None = None
    try:
        with app.open():
            while not control.shutdown_requested() and not stop_event.is_set():
                if leader_conn is None:
                    leader_conn = _try_leader(leader_engine)
                if leader_conn is not None:
                    try:
                        _tick_on_leader(leader_conn, worker_settings, engine)
                    except Exception:
                        _drop_leader(leader_conn)
                        leader_conn = None
                _drain_queue(worker_settings, stop_event)
                try:
                    _deliver_notifications(worker_settings)
                except Exception:
                    pass
                _interruptible_sleep(WORKER_POLL_SECONDS, stop_event)
    finally:
        _drop_leader(leader_conn)
        engine.dispose()
        leader_engine.dispose()
