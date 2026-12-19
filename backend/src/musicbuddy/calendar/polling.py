"""Release availability polling schedule (CAL-03).

Release dates become available on TIDAL from the day before release. Polling runs
every six hours for the first fourteen days after the window opens, then daily up
to sixty days, and finally marks the release ``not_on_tidal``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

POLL_INTERVAL = timedelta(hours=6)
DAILY_INTERVAL = timedelta(days=1)
FAST_WINDOW = timedelta(days=14)
MAX_WINDOW = timedelta(days=60)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def release_window_start(release_date: date) -> datetime:
    """Return 00:00 UTC on the day before the release date."""
    day_before = release_date - timedelta(days=1)
    return datetime.combine(day_before, time.min, tzinfo=UTC)


def next_check(
    release_date: date,
    now: datetime,
    first_check: datetime | None,
) -> tuple[datetime | None, str | None]:
    """Return the next availability check time and an optional terminal reason.

    Before the day-before-release window, the next check is scheduled for
    00:00 UTC on the day before release. Inside the window, a release that has
    never been checked is due immediately. After the first check, checks run
    every six hours for fourteen days from the window opening, then daily until
    sixty days, after which the release is marked ``not_on_tidal``.
    """
    current = _as_utc(now)
    window_start = release_window_start(release_date)
    if current < window_start:
        return window_start, None
    if first_check is None:
        return current, None

    elapsed = current - window_start
    if elapsed >= MAX_WINDOW:
        return None, "not_on_tidal"
    if elapsed < FAST_WINDOW:
        return current + POLL_INTERVAL, None
    return current + DAILY_INTERVAL, None


__all__ = ["MAX_WINDOW", "FAST_WINDOW", "next_check", "release_window_start"]
