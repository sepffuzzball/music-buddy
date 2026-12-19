"""Prometheus metrics computed from database state (OBS-02).

The snapshot is gathered with cheap aggregate queries and cached briefly per
process. Database failures never break the scrape: they are reported through
``musicbuddy_metrics_scrape_error`` instead.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings

METRICS_CACHE_TTL_SECONDS = 15.0
DURATION_BUCKETS: tuple[float, ...] = (1.0, 5.0, 30.0, 120.0, 600.0, 1800.0, 3600.0)
JOB_STATUSES: tuple[str, ...] = ("queued", "running", "pending_approval", "paused")
DEFAULT_PROVIDER = "tidal"
PER_USER_LINKS: tuple[str, ...] = ("tidal_personal", "lastfm", "listenbrainz")


@dataclass
class MetricsSnapshot:
    scrape_error: bool = False
    jobs: dict[tuple[str, str], int] = field(default_factory=dict)
    durations: dict[str, list[float]] = field(default_factory=dict)
    failures: dict[str, int] = field(default_factory=dict)
    downloads_completed_24h: int = 0
    tracks_today: dict[str, int] = field(default_factory=dict)
    bytes_today: dict[str, int] = field(default_factory=dict)
    provider_consecutive_429: dict[str, int] = field(default_factory=dict)
    provider_blocked: dict[str, int] = field(default_factory=dict)
    provider_blocked_until_seconds: dict[str, float] = field(default_factory=dict)
    link_up: dict[str, int] = field(default_factory=dict)
    link_status: dict[tuple[str, str], int] = field(default_factory=dict)
    relay_outbox: dict[tuple[str, str], int] = field(default_factory=dict)
    notifications_pending: int = 0
    review_items_open: dict[str, int] = field(default_factory=dict)


def _empty_snapshot() -> MetricsSnapshot:
    snapshot = MetricsSnapshot()
    snapshot.jobs = {("download", status): 0 for status in JOB_STATUSES}
    snapshot.durations = {"download": []}
    snapshot.failures = {"download": 0}
    snapshot.tracks_today = {DEFAULT_PROVIDER: 0}
    snapshot.bytes_today = {DEFAULT_PROVIDER: 0}
    snapshot.provider_consecutive_429 = {DEFAULT_PROVIDER: 0}
    snapshot.provider_blocked = {DEFAULT_PROVIDER: 0}
    snapshot.provider_blocked_until_seconds = {DEFAULT_PROVIDER: 0.0}
    snapshot.link_up = {"tidal_download": 0, "plex": 0}
    snapshot.link_status = {
        (link, status): 0 for link in PER_USER_LINKS for status in ("linked", "unlinked")
    }
    return snapshot


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    raise TypeError(f"Expected datetime, got {type(value).__name__}")


def _today_in_timezone(now: datetime, timezone_name: str) -> date:
    try:
        zone = ZoneInfo(timezone_name)
    except Exception:
        zone = ZoneInfo("UTC")
    return now.astimezone(zone).date()


def collect_metrics(
    engine: Engine | None,
    settings: Settings,
    now: datetime | None = None,
) -> MetricsSnapshot:
    """Gather a metrics snapshot, returning scrape_error on any DB failure."""
    current = _as_utc(now if now is not None else datetime.now(UTC))
    snapshot = _empty_snapshot()
    if engine is None:
        return snapshot
    try:
        _populate_snapshot(snapshot, engine, settings, current)
    except Exception:
        failed = _empty_snapshot()
        failed.scrape_error = True
        return failed
    return snapshot


def _populate_snapshot(
    snapshot: MetricsSnapshot,
    engine: Engine,
    settings: Settings,
    now: datetime,
) -> None:
    cutoff = now.replace(microsecond=0) - timedelta(hours=24)
    with Session(engine) as db:
        try:
            app_settings = settings_store.load(db, settings.app_key)
            timezone_name = app_settings.timezone
        except Exception:
            timezone_name = "UTC"
        today = _today_in_timezone(now, timezone_name)

        job_rows = db.execute(
            text(
                "SELECT kind, status, count(*) FROM jobs "
                "WHERE status IN ('queued', 'running', 'pending_approval', 'paused') "
                "GROUP BY kind, status"
            )
        ).all()
        jobs: dict[tuple[str, str], int] = {}
        for kind, status, count in job_rows:
            jobs[(str(kind), str(status))] = int(count)
        if jobs:
            kinds = sorted({kind for kind, _ in jobs})
            snapshot.jobs = {
                (kind, status): jobs.get((kind, status), 0)
                for kind in kinds
                for status in JOB_STATUSES
            }
        else:
            snapshot.jobs = {("download", status): 0 for status in JOB_STATUSES}

        run_rows = db.execute(
            text(
                "SELECT j.kind, r.started_at, r.finished_at, r.status "
                "FROM job_runs r JOIN jobs j ON j.id = r.job_id "
                "WHERE r.finished_at IS NOT NULL AND r.finished_at >= :cutoff"
            ),
            {"cutoff": cutoff},
        ).all()
        durations: dict[str, list[float]] = {}
        failures: dict[str, int] = {}
        for kind_raw, started_raw, finished_raw, status_raw in run_rows:
            kind = str(kind_raw)
            started = _as_utc(started_raw)
            finished = _as_utc(finished_raw)
            duration = max(0.0, (finished - started).total_seconds())
            durations.setdefault(kind, []).append(duration)
            failures.setdefault(kind, 0)
            if str(status_raw) == "failed":
                failures[kind] = failures.get(kind, 0) + 1
        if durations:
            snapshot.durations = durations
        if failures:
            snapshot.failures = failures
        for kind in snapshot.durations:
            snapshot.failures.setdefault(kind, 0)

        completed_raw = db.execute(
            text(
                "SELECT count(*) FROM jobs "
                "WHERE kind = 'download' AND status = 'done' "
                "AND finished_at IS NOT NULL AND finished_at >= :cutoff"
            ),
            {"cutoff": cutoff},
        ).scalar_one()
        snapshot.downloads_completed_24h = int(completed_raw or 0)

        usage_rows = db.execute(
            text(
                "SELECT provider, COALESCE(sum(tracks), 0), COALESCE(sum(bytes), 0) "
                "FROM usage_daily WHERE day = :today GROUP BY provider"
            ),
            {"today": today},
        ).all()
        tracks: dict[str, int] = {DEFAULT_PROVIDER: 0}
        byte_counts: dict[str, int] = {DEFAULT_PROVIDER: 0}
        for provider_raw, tracks_raw, bytes_raw in usage_rows:
            provider = str(provider_raw)
            tracks[provider] = int(tracks_raw or 0)
            byte_counts[provider] = int(bytes_raw or 0)
        snapshot.tracks_today = tracks
        snapshot.bytes_today = byte_counts

        provider_rows = db.execute(
            text(
                "SELECT provider, consecutive_429, backoff_until, paused_until "
                "FROM provider_state"
            )
        ).all()
        consecutive: dict[str, int] = {DEFAULT_PROVIDER: 0}
        blocked: dict[str, int] = {DEFAULT_PROVIDER: 0}
        blocked_until_seconds: dict[str, float] = {DEFAULT_PROVIDER: 0.0}
        for provider_raw, streak_raw, backoff_raw, paused_raw in provider_rows:
            provider = str(provider_raw)
            consecutive[provider] = int(streak_raw or 0)
            deadlines: list[datetime] = []
            for deadline_raw in (backoff_raw, paused_raw):
                if deadline_raw is not None:
                    deadline = _as_utc(deadline_raw)
                    if deadline > now:
                        deadlines.append(deadline)
            if deadlines:
                until = max(deadlines)
                blocked[provider] = 1
                blocked_until_seconds[provider] = max(
                    0.0, (until - now).total_seconds()
                )
            else:
                blocked[provider] = 0
                blocked_until_seconds[provider] = 0.0
        snapshot.provider_consecutive_429 = consecutive
        snapshot.provider_blocked = blocked
        snapshot.provider_blocked_until_seconds = blocked_until_seconds

        link_row = db.execute(
            text(
                "SELECT "
                "count(*) FILTER (WHERE key = 'tidal:download'), "
                "count(*) FILTER (WHERE key = 'plex_webhook'), "
                "count(*) FILTER (WHERE key LIKE 'tidal:personal:%'), "
                "count(*) FILTER (WHERE key LIKE 'relay:lastfm:%'), "
                "count(*) FILTER (WHERE key LIKE 'relay:listenbrainz:%') "
                "FROM links"
            )
        ).one()
        tidal_download = int(link_row[0] or 0)
        plex_webhook = int(link_row[1] or 0)
        linked_counts = {
            "tidal_personal": int(link_row[2] or 0),
            "lastfm": int(link_row[3] or 0),
            "listenbrainz": int(link_row[4] or 0),
        }
        total_users_raw = db.execute(
            text("SELECT count(*) FROM users WHERE disabled = false")
        ).scalar_one()
        total_users = int(total_users_raw or 0)
        snapshot.link_up = {
            "tidal_download": 1 if tidal_download > 0 else 0,
            "plex": 1 if plex_webhook > 0 else 0,
        }
        link_status: dict[tuple[str, str], int] = {}
        for link in PER_USER_LINKS:
            linked = linked_counts[link]
            link_status[(link, "linked")] = linked
            link_status[(link, "unlinked")] = max(0, total_users - linked)
        snapshot.link_status = link_status

        outbox_rows = db.execute(
            text("SELECT target, state, count(*) FROM relay_outbox GROUP BY target, state")
        ).all()
        snapshot.relay_outbox = {
            (str(target), str(state)): int(count)
            for target, state, count in outbox_rows
        }

        pending_raw = db.execute(
            text("SELECT count(*) FROM notifications WHERE state = 'pending'")
        ).scalar_one()
        snapshot.notifications_pending = int(pending_raw or 0)

        review_table = db.execute(
            text("SELECT to_regclass('public.review_items')")
        ).scalar_one()
        if review_table is not None:
            columns = {
                str(row[0])
                for row in db.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = 'review_items'"
                    )
                ).all()
            }
            kind_column = next(
                (name for name in ("kind", "item_kind", "type") if name in columns),
                None,
            )
            if kind_column is not None:
                where = ""
                if "status" in columns:
                    where = "WHERE lower(status::text) = 'open'"
                elif "resolved_at" in columns:
                    where = "WHERE resolved_at IS NULL"
                elif "resolved" in columns:
                    where = "WHERE resolved = false"
                rows = db.execute(
                    text(
                        f"SELECT {kind_column}::text, count(*) FROM review_items "
                        f"{where} GROUP BY {kind_column}"
                    )
                ).all()
                snapshot.review_items_open = {
                    str(kind): int(count) for kind, count in rows
                }


class MetricsCache:
    """Per-process cache with a short TTL for computed metrics."""

    def __init__(self, ttl: float = METRICS_CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._snapshot: MetricsSnapshot | None = None
        self._expires_at: float = 0.0

    def get(
        self,
        engine: Engine | None,
        settings: Settings,
        now: float | None = None,
    ) -> MetricsSnapshot:
        current = time.time() if now is None else now
        if self._snapshot is not None and current < self._expires_at:
            return self._snapshot
        snapshot = collect_metrics(
            engine, settings, datetime.fromtimestamp(current, UTC)
        )
        self._snapshot = snapshot
        self._expires_at = current + self._ttl
        return snapshot

    def clear(self) -> None:
        self._snapshot = None
        self._expires_at = 0.0


def _escape_label(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _format_value(value: float | int) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if value != value or value in (float("inf"), float("-inf")):
        return str(value)
    if value == int(value):
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _sample(
    name: str,
    labels: dict[str, str],
    value: float | int,
) -> str:
    if labels:
        rendered = ",".join(
            f'{key}="{_escape_label(str(val))}"' for key, val in labels.items()
        )
        return f"{name}{{{rendered}}} {_format_value(value)}"
    return f"{name} {_format_value(value)}"


def _family(
    lines: list[str],
    name: str,
    type_name: str,
    help_text: str,
    samples: list[tuple[dict[str, str], float | int]],
) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {type_name}")
    for labels, value in samples:
        lines.append(_sample(name, labels, value))


def render_metrics(snapshot: MetricsSnapshot) -> str:
    """Render computed metric families in Prometheus text format."""
    lines: list[str] = []

    _family(
        lines,
        "musicbuddy_metrics_scrape_error",
        "gauge",
        "1 when the last metrics database scrape failed.",
        [({}, 1 if snapshot.scrape_error else 0)],
    )

    _family(
        lines,
        "musicbuddy_jobs",
        "gauge",
        "Jobs by kind and status (queue depth).",
        [
            ({"kind": kind, "status": status}, count)
            for (kind, status), count in sorted(snapshot.jobs.items())
        ],
    )

    lines.append(
        "# HELP musicbuddy_job_duration_seconds Job run duration over the last 24 hours."
    )
    lines.append("# TYPE musicbuddy_job_duration_seconds histogram")
    duration_items = sorted(snapshot.durations.items())
    if not duration_items:
        duration_items = [("download", [])]
    for kind, durations in duration_items:
        total = len(durations)
        for bound in DURATION_BUCKETS:
            count = sum(1 for value in durations if value <= bound)
            lines.append(
                _sample(
                    "musicbuddy_job_duration_seconds_bucket",
                    {"kind": kind, "le": _format_value(bound)},
                    count,
                )
            )
        lines.append(
            _sample(
                "musicbuddy_job_duration_seconds_bucket",
                {"kind": kind, "le": "+Inf"},
                total,
            )
        )
        lines.append(
            _sample(
                "musicbuddy_job_duration_seconds_sum",
                {"kind": kind},
                sum(durations),
            )
        )
        lines.append(
            _sample(
                "musicbuddy_job_duration_seconds_count",
                {"kind": kind},
                total,
            )
        )

    _family(
        lines,
        "musicbuddy_job_failures_24h",
        "gauge",
        "Failed job runs over the last 24 hours by kind.",
        [
            ({"kind": kind}, count)
            for kind, count in sorted(snapshot.failures.items())
        ],
    )

    _family(
        lines,
        "musicbuddy_downloads_completed_24h",
        "gauge",
        "Download jobs completed over the last 24 hours.",
        [({}, snapshot.downloads_completed_24h)],
    )

    _family(
        lines,
        "musicbuddy_tracks_downloaded_today",
        "gauge",
        "Tracks downloaded today in the configured timezone by provider.",
        [
            ({"provider": provider}, count)
            for provider, count in sorted(snapshot.tracks_today.items())
        ],
    )

    _family(
        lines,
        "musicbuddy_bytes_downloaded_today",
        "gauge",
        "Bytes downloaded today in the configured timezone by provider.",
        [
            ({"provider": provider}, count)
            for provider, count in sorted(snapshot.bytes_today.items())
        ],
    )

    _family(
        lines,
        "musicbuddy_provider_consecutive_429",
        "gauge",
        "Consecutive HTTP 429 responses per provider.",
        [
            ({"provider": provider}, count)
            for provider, count in sorted(
                snapshot.provider_consecutive_429.items()
            )
        ],
    )

    _family(
        lines,
        "musicbuddy_provider_blocked",
        "gauge",
        "1 when a provider is backed off or paused, else 0.",
        [
            ({"provider": provider}, flag)
            for provider, flag in sorted(snapshot.provider_blocked.items())
        ],
    )

    _family(
        lines,
        "musicbuddy_provider_blocked_until_seconds",
        "gauge",
        "Seconds until the current provider block ends, or 0.",
        [
            ({"provider": provider}, seconds)
            for provider, seconds in sorted(
                snapshot.provider_blocked_until_seconds.items()
            )
        ],
    )

    link_samples: list[tuple[dict[str, str], float | int]] = [
        ({"link": link}, flag)
        for link, flag in sorted(snapshot.link_up.items())
    ]
    link_samples.extend(
        ({"link": link, "status": status}, count)
        for (link, status), count in sorted(snapshot.link_status.items())
    )
    _family(
        lines,
        "musicbuddy_link_up",
        "gauge",
        "Core link up state (1/0) and per-user link counts by status.",
        link_samples,
    )

    _family(
        lines,
        "musicbuddy_relay_outbox",
        "gauge",
        "Relay outbox rows by target and state.",
        [
            ({"target": target, "state": state}, count)
            for (target, state), count in sorted(snapshot.relay_outbox.items())
        ],
    )

    _family(
        lines,
        "musicbuddy_notifications_pending",
        "gauge",
        "Pending notification outbox rows.",
        [({}, snapshot.notifications_pending)],
    )

    _family(
        lines,
        "musicbuddy_review_items_open",
        "gauge",
        "Open review items by kind.",
        [
            ({"kind": kind}, count)
            for kind, count in sorted(snapshot.review_items_open.items())
        ],
    )

    lines.append("")
    return "\n".join(lines)


__all__ = [
    "DURATION_BUCKETS",
    "METRICS_CACHE_TTL_SECONDS",
    "MetricsCache",
    "MetricsSnapshot",
    "collect_metrics",
    "render_metrics",
]
