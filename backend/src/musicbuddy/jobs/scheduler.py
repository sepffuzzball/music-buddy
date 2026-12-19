"""Scheduler leader lock and cron tick (ARCH-02, JOB-01)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from sqlalchemy import insert, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import load as load_settings
from musicbuddy.db.listening import RelayOutbox
from musicbuddy.db.music import Artist, Job, Release, SchedulerRun
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.registry import PRIORITY

SCHEDULER_LOCK_KEY = 727277
SKIPPED_SCHEDULES: frozenset[str] = frozenset()
SUPPORTED_SCHEDULES = frozenset(
    {
        "plex_poll",
        "plex_accounts_sync",
        "plex_library_map",
        "listen_match",
        "release_check",
        "discovery",
        "discography_sync",
        "metadata_verify",
        "quality_scan",
        "recycle_purge",
        "link_health",
    }
)


def _has_active_poll(connection: Connection) -> bool:
    existing = connection.execute(
        select(Job.id)
        .where(
            Job.kind == "plex_poll",
            Job.status.in_(("queued", "running")),
            Job.user_id.is_(None),
            Job.payload == {},
        )
        .limit(1)
    ).first()
    return existing is not None


def _enqueue_startup_poll(conn: Any) -> None:
    """Enqueue the startup Plex poll once a worker becomes scheduler leader."""
    try:
        if isinstance(conn, Connection):
            engine = conn.engine
            with engine.begin() as other:
                if _has_active_poll(other):
                    return
                now = utcnow()
                other.execute(
                    insert(Job).values(
                        kind="plex_poll",
                        user_id=None,
                        status="queued",
                        priority=PRIORITY["backfill"],
                        payload={},
                        extra={},
                        progress=0,
                        attempts=0,
                        next_run=now,
                        created_at=now,
                    )
                )
            return
        cursor_factory = getattr(conn, "cursor", None)
        if callable(cursor_factory):
            cursor = cursor_factory()
            try:
                cursor.execute(
                    "SELECT id FROM jobs WHERE kind = 'plex_poll' "
                    "AND status IN ('queued', 'running') "
                    "AND user_id IS NULL AND payload = '{}'::jsonb LIMIT 1"
                )
                if cursor.fetchone() is not None:
                    return
                cursor.execute(
                    "INSERT INTO jobs (kind, user_id, status, priority, payload, "
                    "extra, progress, attempts, next_run, created_at) VALUES "
                    "('plex_poll', NULL, 'queued', %s, '{}'::jsonb, '{}'::jsonb, "
                    "0, 0, now(), now())",
                    (PRIORITY["backfill"],),
                )
                commit = getattr(conn, "commit", None)
                if callable(commit):
                    commit()
            finally:
                cursor.close()
    except Exception:
        pass


def try_become_leader(conn: Any) -> bool:
    """Try to take the session-level Postgres advisory lock for the scheduler."""
    sql = "SELECT pg_try_advisory_lock(%s)"
    if isinstance(conn, Connection):
        value = bool(conn.exec_driver_sql(sql, (SCHEDULER_LOCK_KEY,)).scalar_one())
        if value:
            _enqueue_startup_poll(conn)
        return value
    cursor_factory = getattr(conn, "cursor", None)
    if callable(cursor_factory):
        cursor = cursor_factory()
        try:
            cursor.execute(sql, (SCHEDULER_LOCK_KEY,))
            row = cursor.fetchone()
        finally:
            cursor.close()
        value = bool(row and row[0])
        if value:
            _enqueue_startup_poll(conn)
        return value
    row = conn.execute(sql, (SCHEDULER_LOCK_KEY,)).fetchone()
    value = bool(row and row[0])
    if value:
        _enqueue_startup_poll(conn)
    return value


def holds_leader_lock(conn: Any) -> bool:
    """Return True when this connection still owns the scheduler advisory lock."""
    sql = (
        "SELECT EXISTS ("
        "SELECT 1 FROM pg_locks "
        "WHERE locktype = 'advisory' "
        "AND pid = pg_backend_pid() "
        "AND objsubid = 1 "
        "AND ((classid::bigint << 32) | objid::bigint) = %s"
        ")"
    )
    if isinstance(conn, Connection):
        value = conn.exec_driver_sql(sql, (SCHEDULER_LOCK_KEY,)).scalar_one()
        return bool(value)
    cursor_factory = getattr(conn, "cursor", None)
    if callable(cursor_factory):
        cursor = cursor_factory()
        try:
            cursor.execute(sql, (SCHEDULER_LOCK_KEY,))
            row = cursor.fetchone()
        finally:
            cursor.close()
        return bool(row and row[0])
    row = conn.execute(sql, (SCHEDULER_LOCK_KEY,)).fetchone()
    return bool(row and row[0])


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _schedule_revision(expression: str, zone_name: str) -> str:
    payload = f"{expression}{zone_name}".encode()
    return hashlib.sha256(payload).hexdigest()


def _weekday(value: datetime) -> int:
    return value.weekday()


def _local_wall(value_local: datetime) -> datetime:
    return value_local.replace(tzinfo=None, fold=0)


def _next_occurrence(
    expression: str,
    zone: tzinfo,
    after_utc: datetime,
    *,
    skip_local: datetime | None = None,
) -> datetime | None:
    base = (after_utc + timedelta(microseconds=1)).astimezone(zone)
    try:
        iterator = croniter(expression, base)
    except (ValueError, KeyError):
        return None
    for _ in range(100):
        try:
            candidate = cast(datetime, iterator.get_next(datetime))
        except (ValueError, KeyError):
            return None
        if candidate.tzinfo is None:
            candidate = candidate.replace(tzinfo=zone)
        local = candidate.astimezone(zone)
        if skip_local is not None and _local_wall(local) == _local_wall(skip_local):
            continue
        return local.astimezone(UTC)
    return None


def _latest_occurrence(
    expression: str,
    zone: tzinfo,
    now_utc: datetime,
) -> tuple[datetime, datetime] | None:
    base = (now_utc + timedelta(microseconds=1)).astimezone(zone)
    try:
        iterator = croniter(expression, base)
        candidate = cast(datetime, iterator.get_prev(datetime))
    except (ValueError, KeyError):
        return None
    if candidate.tzinfo is None:
        candidate = candidate.replace(tzinfo=zone)
    local = candidate.astimezone(zone)
    return local, local.astimezone(UTC)


def _enqueue_schedule(
    db: Session,
    name: str,
    weekday: int,
) -> None:
    if name == "release_check":
        enqueue(
            db,
            "release_check",
            None,
            {},
            priority=PRIORITY["discovery"],
        )
    elif name == "discovery":
        enqueue(
            db,
            "discovery_refresh",
            None,
            {"scope": "all"},
            priority=PRIORITY["discovery"],
        )
    elif name == "discography_sync":
        artist_ids = db.scalars(
            select(Artist.id).where(Artist.monitored.is_(True)).order_by(Artist.id)
        ).all()
        for artist_id in artist_ids:
            if int(artist_id) % 7 != weekday:
                continue
            enqueue(
                db,
                "discography_sync",
                None,
                {"artist_id": int(artist_id)},
                priority=PRIORITY["backfill"],
            )
    elif name == "recycle_purge":
        enqueue(
            db,
            "recycle_purge",
            None,
            {},
            priority=PRIORITY["upgrade"],
        )
    elif name == "link_health":
        enqueue(
            db,
            "link_health",
            None,
            {},
            priority=PRIORITY["discovery"],
        )
    elif name == "plex_poll":
        enqueue(
            db,
            "plex_poll",
            None,
            {},
            priority=PRIORITY["backfill"],
        )
    elif name == "plex_accounts_sync":
        enqueue(
            db,
            "plex_accounts_sync",
            None,
            {},
            priority=PRIORITY["backfill"],
        )
    elif name == "plex_library_map":
        enqueue(
            db,
            "plex_library_map",
            None,
            {},
            priority=PRIORITY["backfill"],
        )
    elif name == "listen_match":
        enqueue(
            db,
            "listen_match",
            None,
            {},
            priority=PRIORITY["backfill"],
        )
    elif name == "metadata_verify":
        enqueue(
            db,
            "metadata_verify",
            None,
            {},
            priority=PRIORITY["upgrade"],
        )
    elif name == "quality_scan":
        enqueue(
            db,
            "quality_scan",
            None,
            {},
            priority=PRIORITY["upgrade"],
        )
        enqueue(
            db,
            "duplicate_scan",
            None,
            {},
            priority=PRIORITY["upgrade"],
        )


def _enqueue_availability_checks(db: Session, now_utc: datetime) -> None:
    release_ids = db.scalars(
        select(Release.id)
        .where(
            Release.status == "announced",
            Release.next_check.is_not(None),
            Release.next_check <= now_utc,
        )
        .order_by(Release.id)
    ).all()
    for release_id in release_ids:
        enqueue(
            db,
            "availability_check",
            None,
            {"release_id": int(release_id)},
            priority=PRIORITY["discovery"],
        )


def _enqueue_relay_listens(db: Session, now_utc: datetime) -> None:
    due = db.scalar(
        select(RelayOutbox.id)
        .where(
            RelayOutbox.state == "pending",
            or_(
                RelayOutbox.next_attempt_at.is_(None),
                RelayOutbox.next_attempt_at <= now_utc,
            ),
        )
        .limit(1)
    )
    if due is not None:
        enqueue(db, "relay_listens", None, {}, priority=PRIORITY["backfill"])


def tick(db: Session, settings: Settings, now: datetime) -> list[str]:
    """Fire every schedule that is due once, spreading artists across weekdays."""
    del settings
    app_settings = load_settings(db)
    zone: tzinfo
    zone_name = app_settings.timezone
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
    now_utc = _as_utc(now)
    fired: list[str] = []
    for name in sorted(app_settings.schedules):
        expression = app_settings.schedules[name]
        revision = _schedule_revision(expression, zone_name)
        row = db.get(SchedulerRun, name)
        if row is None or row.revision != revision:
            next_run = _next_occurrence(expression, zone, now_utc)
            if next_run is None:
                continue
            if row is None:
                row = SchedulerRun(name=name, revision=revision)
                db.add(row)
            row.revision = revision
            row.next_run = next_run
            row.occurrence = None
            continue
        if row.next_run is None:
            next_run = _next_occurrence(expression, zone, now_utc)
            row.next_run = next_run
            continue
        if _as_utc(row.next_run) > now_utc:
            continue
        latest = _latest_occurrence(expression, zone, now_utc)
        if latest is None:
            continue
        occurrence_local, occurrence_utc = latest
        previous = _as_utc(row.occurrence) if row.occurrence is not None else None
        previous_wall = (
            _local_wall(previous.astimezone(zone)) if previous is not None else None
        )
        duplicate_occurrence = previous is not None and (
            occurrence_utc <= previous
            or previous_wall == _local_wall(occurrence_local)
        )
        if not duplicate_occurrence:
            if name not in SKIPPED_SCHEDULES and name in SUPPORTED_SCHEDULES:
                _enqueue_schedule(db, name, _weekday(occurrence_local))
                fired.append(name)
            row.occurrence = occurrence_utc
            row.last_run = now_utc
        row.next_run = _next_occurrence(
            expression,
            zone,
            now_utc,
            skip_local=occurrence_local,
        )
    _enqueue_availability_checks(db, now_utc)
    _enqueue_relay_listens(db, now_utc)
    db.commit()
    return fired


__all__ = [
    "SCHEDULER_LOCK_KEY",
    "holds_leader_lock",
    "tick",
    "try_become_leader",
]
