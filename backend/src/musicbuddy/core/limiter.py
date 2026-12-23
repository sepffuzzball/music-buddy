"""Rate limiting, caps, backoff, quiet hours and disk guard helpers.

Covers RATE-01 (shared token bucket), RATE-03 (pacing throttle), RATE-04
(daily caps), RATE-05 (429 backoff), RATE-07 (disk guard), JOB-03 (quiet
hours).
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.db.music import ProviderState, RateBucket, UsageDaily

# Injectable for tests so the disk guard can run without touching real volumes.
statvfs: Callable[[Any], Any] = os.statvfs

TIDAL_PROVIDER = "tidal"
TIDAL_API_HOST = "api.tidal.com"


class ProviderBlocked(Exception):
    """Raised before an HTTP call while a provider is backed off or paused."""

    def __init__(self, provider: str, until: datetime) -> None:
        self.provider = provider
        self.until = until
        super().__init__(f"{provider} is blocked until {until.isoformat()}")


def _normalize_engine(engine: Any) -> Engine:
    candidate = getattr(engine, "engine", engine)
    return candidate if isinstance(candidate, Engine) else engine


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _as_utc_optional(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return _as_utc(value)


def _is_bucket_timeout_error(exc: DBAPIError) -> bool:
    original = getattr(exc, "orig", None)
    for attribute in ("sqlstate", "pgcode"):
        if getattr(original, attribute, None) in ("55P03", "57014"):
            return True
    return False


def acquire(
    engine: Engine,
    host: str,
    *,
    rate: float,
    burst: int,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] | None = None,
    max_wait: float | None = None,
    blocked_provider: str = TIDAL_PROVIDER,
) -> None:
    """Consume one token from the persisted per-host bucket (RATE-01).

    The bucket lives in ``rate_buckets`` and the row is locked for the short
    transaction that refills and consumes it, so every pod sharing the database
    observes the same limits.  Time is sampled with PostgreSQL ``clock_timestamp()``
    after the row lock; when no token is available the lock is released before
    sleeping, then the bucket is retried.  When ``max_wait`` is set and the next
    wait exceeds it, raises ``ProviderBlocked`` instead of sleeping.
    """
    engine = _normalize_engine(engine)
    if rate <= 0 or burst < 1:
        return
    min_current: datetime | None = None
    waited = 0.0
    while True:
        remaining = None if max_wait is None else max(0.0, max_wait - waited)
        try:
            with engine.begin() as conn:
                if remaining is not None:
                    timeout_ms = max(1, math.ceil(max(remaining, 0.001) * 1000))
                    conn.execute(
                        text(
                            "SELECT set_config('statement_timeout', :statement, true), "
                            "set_config('lock_timeout', :lock, true)"
                        ),
                        {
                            "statement": f"{timeout_ms}ms",
                            "lock": f"{timeout_ms}ms",
                        },
                    )
                if now is None:
                    seed_time = _as_utc(conn.execute(select(func.clock_timestamp())).scalar_one())
                else:
                    seed_time = _as_utc(now())
                conn.execute(
                    pg_insert(RateBucket)
                    .values(host=host, tokens=float(burst), updated_at=seed_time)
                    .on_conflict_do_nothing(index_elements=[RateBucket.host])
                )
                row = conn.execute(
                    select(RateBucket).where(RateBucket.host == host).with_for_update()
                ).mappings().one()
                if now is None:
                    sampled = _as_utc(conn.execute(select(func.clock_timestamp())).scalar_one())
                else:
                    sampled = _as_utc(now())
                current = sampled if min_current is None else max(sampled, min_current)
                updated_at = _as_utc(row["updated_at"])
                elapsed = max(0.0, (current - updated_at).total_seconds())
                tokens = min(float(burst), float(row["tokens"]) + elapsed * rate)
                if tokens >= 1.0:
                    new_updated_at = max(updated_at, sampled)
                    conn.execute(
                        update(RateBucket)
                        .where(RateBucket.host == host)
                        .values(tokens=tokens - 1.0, updated_at=new_updated_at)
                    )
                    return
                wait = (1.0 - tokens) / rate
                wait += max(0.0, (updated_at - current).total_seconds())
                if max_wait is not None and waited + wait > max_wait:
                    until = current + timedelta(seconds=wait)
                    raise ProviderBlocked(blocked_provider, until)
        except DBAPIError as exc:
            if max_wait is not None and _is_bucket_timeout_error(exc):
                clock_now = _as_utc(now()) if now is not None else utcnow()
                until = clock_now + timedelta(
                    seconds=max(max_wait - waited, 0.0)
                )
                raise ProviderBlocked(blocked_provider, until) from None
            raise
        sleep(wait)
        waited += wait
        min_current = current + timedelta(seconds=wait)


def record_response(
    engine: Engine,
    provider: str,
    status: int,
    retry_after: float | None = None,
    request_started_at: datetime | None = None,
) -> datetime | None:
    """Record an HTTP response for a provider (RATE-05).

    Returns the latest active backoff or pause deadline after recording, if any.
    """
    engine = _normalize_engine(engine)
    current = utcnow()
    with engine.begin() as conn:
        conn.execute(
            pg_insert(ProviderState)
            .values(provider=provider)
            .on_conflict_do_nothing(index_elements=[ProviderState.provider])
        )
        row = conn.execute(
            select(ProviderState).where(ProviderState.provider == provider).with_for_update()
        ).mappings().one()
        consecutive = int(row["consecutive_429"] or 0)
        backoff_until = _as_utc_optional(row["backoff_until"])
        paused_until = _as_utc_optional(row["paused_until"])
        last_error = row["last_error"]
        recorded_at = _as_utc_optional(row["updated_at"])
        updated_at = current

        if status < 400:
            if request_started_at is not None:
                started = _as_utc(request_started_at)
                newer_429 = (
                    last_error == "HTTP 429"
                    and recorded_at is not None
                    and recorded_at > started
                )
                keep_deadline = (
                    backoff_until is not None
                    and backoff_until > current
                    and backoff_until > started
                )
                if not keep_deadline:
                    backoff_until = None
                if not newer_429:
                    consecutive = 0
                    last_error = None
                else:
                    if recorded_at is not None:
                        updated_at = recorded_at
            else:
                consecutive = 0
                backoff_until = None
                last_error = None
        elif status == 429:
            consecutive += 1
            exponential = min(60.0 * (2 ** (consecutive - 1)), 3600.0)
            retry_delay = min(max(float(retry_after or 0.0), 0.0), 24 * 3600.0)
            delay = max(retry_delay, exponential)
            candidate = current + timedelta(seconds=delay)
            if backoff_until is not None and backoff_until > current:
                backoff_until = max(backoff_until, candidate)
            else:
                backoff_until = candidate
            last_error = f"HTTP {status}"
            if consecutive == 3:
                pause_deadline = current + timedelta(hours=6)
                if paused_until is not None and paused_until > pause_deadline:
                    pause_deadline = paused_until
                paused_until = pause_deadline
                consecutive = 0
                from musicbuddy.core.notify import notify

                with Session(
                    bind=conn, join_transaction_mode="create_savepoint"
                ) as notify_session:
                    notify(
                        notify_session,
                        kind="provider_paused",
                        title=f"{provider.upper()} paused after repeated 429s",
                        body=(
                            f"{provider.upper()} returned HTTP 429 three times in a row; "
                            "pausing downloads for 6 hours."
                        ),
                        dedupe_key=f"provider_paused:{provider}:{paused_until.isoformat()}",
                    )
                    notify_session.commit()
        elif 500 <= status < 600:
            if retry_after is not None:
                backoff_until = current + timedelta(seconds=max(0.0, float(retry_after)))
            last_error = f"HTTP {status}"

        conn.execute(
            update(ProviderState)
            .where(ProviderState.provider == provider)
            .values(
                consecutive_429=consecutive,
                backoff_until=backoff_until,
                paused_until=paused_until,
                last_error=last_error,
                updated_at=updated_at,
            )
        )
        deadlines = [value for value in (backoff_until, paused_until) if value is not None]
        return max(deadlines) if deadlines else None


def blocked_until(db: Session, provider: str) -> datetime | None:
    """Return the latest future backoff or pause deadline for a provider."""
    state = db.get(ProviderState, provider)
    if state is None:
        return None
    current = utcnow()
    candidates: list[datetime] = []
    for value in (state.backoff_until, state.paused_until):
        if value is None:
            continue
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        if value > current:
            candidates.append(value)
    return max(candidates) if candidates else None


def _today_for(timezone_name: str) -> Any:
    zone = ZoneInfo(timezone_name)
    return utcnow().astimezone(zone).date()


def record_usage(db: Session, provider: str, *, tracks: int = 0, bytes_: int = 0) -> None:
    """Upsert today's provider usage in the settings timezone (RATE-04)."""
    settings = settings_store.load(db)
    today = _today_for(settings.timezone)
    db.execute(
        pg_insert(UsageDaily)
        .values(day=today, provider=provider, tracks=0, bytes=0)
        .on_conflict_do_nothing(index_elements=[UsageDaily.day, UsageDaily.provider])
    )
    row = db.execute(
        select(UsageDaily)
        .where(UsageDaily.day == today, UsageDaily.provider == provider)
        .with_for_update()
    ).scalar_one()
    row.tracks = int(row.tracks or 0) + int(tracks)
    row.bytes = int(row.bytes or 0) + int(bytes_)
    db.commit()


def caps_reached(db: Session, s: AppSettings) -> bool:
    """Return True when today's TIDAL usage meets either daily cap (RATE-04)."""
    today = _today_for(s.timezone)
    row = db.get(UsageDaily, (today, TIDAL_PROVIDER))
    tracks = int(row.tracks) if row is not None else 0
    used_bytes = int(row.bytes) if row is not None else 0
    if tracks >= s.daily_tracks:
        return True
    return used_bytes >= s.daily_gb * 1024**3


def _parse_hhmm(value: str) -> int:
    hours, minutes = value.split(":", 1)
    return int(hours) * 60 + int(minutes)


def in_quiet_hours(now: datetime, s: AppSettings) -> bool:
    """Return True when ``now`` falls inside the configured quiet window (JOB-03)."""
    if not s.quiet_hours_start or not s.quiet_hours_end:
        return False
    start = _parse_hhmm(s.quiet_hours_start)
    end = _parse_hhmm(s.quiet_hours_end)
    if start == end:
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    local = now.astimezone(ZoneInfo(s.timezone))
    current = local.hour * 60 + local.minute
    if start < end:
        return start <= current < end
    return current >= start or current < end


def disk_ok(path: Path, s: AppSettings) -> bool:
    """Return True when the library volume has enough free space (RATE-07)."""
    target = Path(path)
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        stats = statvfs(target)
    except OSError:
        return False
    total = float(stats.f_blocks) * float(stats.f_frsize)
    if total <= 0:
        return False
    free = float(stats.f_bavail) * float(stats.f_frsize)
    return (free / total) * 100.0 >= s.disk_min_free_pct


class Throttle:
    """Pace byte consumption to an average rate (RATE-04 bandwidth cap)."""

    def __init__(self, bytes_per_s: float) -> None:
        self._bytes_per_s = float(bytes_per_s)
        self._next_at: float | None = None

    def consume(self, n: int) -> None:
        if n <= 0 or self._bytes_per_s <= 0:
            return
        now = time.monotonic()
        if self._next_at is None or self._next_at < now:
            self._next_at = now
        self._next_at += n / self._bytes_per_s
        delay = self._next_at - now
        if delay > 0:
            time.sleep(delay)


__all__ = [
    "TIDAL_API_HOST",
    "TIDAL_PROVIDER",
    "ProviderBlocked",
    "Throttle",
    "acquire",
    "blocked_until",
    "caps_reached",
    "disk_ok",
    "in_quiet_hours",
    "record_response",
    "record_usage",
    "statvfs",
]
