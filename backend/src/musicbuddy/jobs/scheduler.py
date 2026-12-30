"""Scheduler leader lock and cron tick (ARCH-02, JOB-01)."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from time import monotonic
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from sqlalchemy import and_, bindparam, insert, or_, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import load as load_settings
from musicbuddy.db.listening import RelayOutbox
from musicbuddy.db.music import Artist, Job, Link, Release, SchedulerRun
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.registry import DOWNLOAD_KINDS, PRIORITY
from musicbuddy.providers.tidal import DOWNLOAD_LINK_KEY

logger = logging.getLogger(__name__)

SCHEDULER_LOCK_KEY = 727277
JOB_HISTORY_RETAINED = 1000
JOB_HISTORY_DELETE_LIMIT = 500
JOB_HISTORY_PRUNE_INTERVAL_SECONDS = 600
ARTIST_MATCH_BACKFILL = "artist_match_backfill"
ARTIST_MATCH_CHECK_INTERVAL = timedelta(minutes=1)
ARTIST_MATCH_FULL_INTERVAL = timedelta(days=7)
_ARTIST_MATCH_ACTIVE_STATUSES = ("queued", "running", "paused")
_last_job_history_prune: float | None = None
_monotonic: Callable[[], float] = monotonic
_PRUNE_JOB_HISTORY_SQL = text(
    """
    WITH ranked AS (
        SELECT id,
               ROW_NUMBER() OVER (
                   ORDER BY COALESCE(finished_at, created_at) DESC, id DESC
               ) AS rn
        FROM jobs
        WHERE status IN ('done', 'cancelled')
    ),
    victims AS (
        SELECT j.id
        FROM jobs AS j
        JOIN ranked AS r ON r.id = j.id
        WHERE r.rn > :retained
          AND j.status IN ('done', 'cancelled')
          AND j.claim_token IS NULL
          AND NOT EXISTS (
              SELECT 1
              FROM job_runs AS run
              WHERE run.job_id = j.id
                AND run.finished_at IS NULL
          )
          AND NOT (
              COALESCE(j.extra ->> 'upgrade_manifest_conflict', '') = 'true'
              OR (
                  j.kind IN :download_kinds
                  AND (
                      j.status = 'cancelled'
                      OR COALESCE(j.extra ->> 'phase', '') = 'published'
                  )
              )
          )
        ORDER BY COALESCE(j.finished_at, j.created_at) ASC, j.id ASC
        LIMIT :limit
        FOR UPDATE OF j SKIP LOCKED
    )
    DELETE FROM jobs AS victim
    USING victims
    WHERE victim.id = victims.id
      AND victim.status IN ('done', 'cancelled')
    RETURNING victim.id
    """
).bindparams(bindparam("download_kinds", expanding=True))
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


def _artist_match_blocked(db: Session) -> bool:
    blocked = db.scalar(
        select(Job.id)
        .where(
            or_(
                and_(Job.kind == "import", Job.status == "running"),
                and_(
                    Job.kind == "artist_match",
                    Job.status.in_(_ARTIST_MATCH_ACTIVE_STATUSES),
                ),
            )
        )
        .limit(1)
    )
    return blocked is not None


def _has_unlinked_artist(db: Session, since: datetime | None) -> bool:
    statement = select(Artist.id).where(Artist.tidal_id.is_(None))
    if since is not None:
        statement = statement.where(Artist.created_at > since)
    return db.scalar(statement.limit(1)) is not None


def _enqueue_artist_match_if_due(db: Session, now_utc: datetime) -> None:
    link_id = db.scalar(
        select(Link.id).where(Link.key == DOWNLOAD_LINK_KEY).limit(1)
    )
    if link_id is None:
        return
    marker = db.get(SchedulerRun, ARTIST_MATCH_BACKFILL)
    revision = str(link_id)
    new_account = marker is None or marker.revision != revision
    if (
        not new_account
        and marker is not None
        and marker.next_run is not None
        and _as_utc(marker.next_run) > now_utc
    ):
        return
    if _artist_match_blocked(db):
        return
    occurrence = (
        _as_utc(marker.occurrence)
        if marker is not None and marker.occurrence is not None
        else None
    )
    previous_last_run = (
        _as_utc(marker.last_run)
        if marker is not None and marker.last_run is not None
        else None
    )
    full = (
        new_account
        or occurrence is None
        or occurrence <= now_utc - ARTIST_MATCH_FULL_INTERVAL
    )
    if full or previous_last_run is None:
        eligible = _has_unlinked_artist(db, None)
    else:
        eligible = _has_unlinked_artist(db, previous_last_run)
    if eligible:
        job = enqueue(
            db,
            "artist_match",
            None,
            {},
            priority=PRIORITY["backfill"],
        )
        if not full and previous_last_run is not None:
            extra = dict(job.extra) if isinstance(job.extra, dict) else {}
            extra["since"] = previous_last_run.isoformat()
            job.extra = extra
    if marker is None:
        marker = SchedulerRun(name=ARTIST_MATCH_BACKFILL)
        db.add(marker)
    marker.revision = revision
    if eligible:
        marker.last_run = now_utc
    if full:
        marker.occurrence = now_utc
    marker.next_run = now_utc + ARTIST_MATCH_CHECK_INTERVAL


def prune_job_history(db: Session) -> int:
    """Delete old done/cancelled jobs beyond the retention cap, in its own transaction."""
    try:
        deleted = len(
            db.execute(
                _PRUNE_JOB_HISTORY_SQL,
                {
                    "retained": JOB_HISTORY_RETAINED,
                    "limit": JOB_HISTORY_DELETE_LIMIT,
                    "download_kinds": sorted(DOWNLOAD_KINDS),
                },
            )
            .scalars()
            .all()
        )
        db.commit()
        db.expire_all()
    except Exception:
        db.rollback()
        raise
    return deleted


def reset_job_history_prune_cadence() -> None:
    """Reset the job history pruning cadence timer (for tests)."""
    global _last_job_history_prune
    _last_job_history_prune = None


def _prune_job_history_if_due(db: Session) -> None:
    global _last_job_history_prune
    now_monotonic = _monotonic()
    if (
        _last_job_history_prune is not None
        and now_monotonic - _last_job_history_prune
        < JOB_HISTORY_PRUNE_INTERVAL_SECONDS
    ):
        return
    _last_job_history_prune = now_monotonic
    try:
        prune_job_history(db)
    except Exception:
        logger.exception("Failed to prune job history")
        db.rollback()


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
    _enqueue_artist_match_if_due(db, now_utc)
    db.commit()
    _prune_job_history_if_due(db)
    return fired


__all__ = [
    "JOB_HISTORY_DELETE_LIMIT",
    "JOB_HISTORY_PRUNE_INTERVAL_SECONDS",
    "JOB_HISTORY_RETAINED",
    "SCHEDULER_LOCK_KEY",
    "holds_leader_lock",
    "prune_job_history",
    "reset_job_history_prune_cadence",
    "tick",
    "try_become_leader",
]
