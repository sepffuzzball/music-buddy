"""Pure listening rules: counting, identity and dedupe (SCR-03, SCR-04, QA-01)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from musicbuddy.listening.record import ListenInput

MAX_COUNT_MS = 240_000
DEFAULT_DEDUPE_WINDOW = timedelta(minutes=10)
DEDUPE_SKEW = timedelta(seconds=120)
# Supported listen interval length for dedupe. Tracks longer than two hours are
# clamped to this maximum so the indexed listened_at range always covers the
# candidate interval.
MAX_LISTEN_MS = 2 * 60 * 60 * 1000
CANDIDATE_LOOKBACK = timedelta(milliseconds=MAX_LISTEN_MS) + DEDUPE_SKEW

_FEAT_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|featuring|ft\.?)\s+[^)\]]*[\)\]]", re.IGNORECASE
)
_FEAT_TAIL_RE = re.compile(r"\s+(?:feat\.?|featuring|ft\.?)\s+.*$", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^\w\s]|_")


def counts(duration_ms: int | None, played_ms: int | None) -> bool:
    """SCR-03: counts once half the track or four minutes has played."""
    if played_ms is None:
        return True
    threshold = min(duration_ms // 2, MAX_COUNT_MS) if duration_ms else MAX_COUNT_MS
    return played_ms >= threshold


def normalize_text(value: str) -> str:
    """Normalize a name for identity matching: case, whitespace, feat suffixes, punctuation."""
    text = value.casefold().strip()
    text = _FEAT_BRACKET_RE.sub(" ", text)
    text = _FEAT_TAIL_RE.sub(" ", text)
    text = _PUNCT_RE.sub(" ", text)
    return " ".join(text.split())


def _clean_id(value: str | None) -> str:
    return value.strip() if value else ""


def identity(listen: ListenInput) -> tuple[str, str]:
    """Return the strongest available identity for a listen."""
    recording_mbid = _clean_id(listen.recording_mbid)
    if recording_mbid:
        return ("mbid", recording_mbid)
    isrc = _clean_id(listen.isrc)
    if isrc:
        return ("isrc", isrc)
    plex_rating_key = _clean_id(listen.plex_rating_key)
    if plex_rating_key:
        return ("plex", plex_rating_key)
    name = f"{normalize_text(listen.artist_name)}|{normalize_text(listen.track_name)}"
    return ("name", name)


def id_count(listen: ListenInput) -> int:
    """Count the non-empty identifiers attached to a listen."""
    total = 0
    for value in (
        listen.recording_mbid,
        listen.isrc,
        listen.tidal_id,
        listen.plex_rating_key,
        listen.release_mbid,
    ):
        if value and value.strip():
            total += 1
    if listen.artist_mbids:
        total += 1
    return total


def _shared_id(a: ListenInput, b: ListenInput) -> bool:
    fields = ("recording_mbid", "isrc", "plex_rating_key", "tidal_id")
    for field in fields:
        left = _clean_id(getattr(a, field)).casefold()
        right = _clean_id(getattr(b, field)).casefold()
        if left and right and left == right:
            return True
    return False


def same_recording(a: ListenInput, b: ListenInput) -> bool:
    """SCR-04: shared identifiers, otherwise normalized artist|track names match."""
    if _shared_id(a, b):
        return True
    left = (
        normalize_text(a.artist_name),
        normalize_text(a.track_name),
    )
    right = (
        normalize_text(b.artist_name),
        normalize_text(b.track_name),
    )
    return left[0] != "" and left[1] != "" and left == right


def dedupe_window(duration_ms: int | None) -> timedelta:
    """One track length, or ten minutes when the duration is unknown."""
    if duration_ms and duration_ms > 0:
        return timedelta(milliseconds=duration_ms)
    return DEFAULT_DEDUPE_WINDOW


def listen_duration_ms(duration_ms: int | None, played_ms: int | None) -> int:
    """Return the dedupe interval length, clamped to MAX_LISTEN_MS (two hours)."""
    for value in (duration_ms, played_ms):
        if value and value > 0:
            return min(int(value), MAX_LISTEN_MS)
    return 0


def listen_interval(
    listened_at: datetime,
    duration_ms: int | None,
    played_ms: int | None,
) -> tuple[datetime, datetime]:
    """Interval covered by a listen: [listened_at, listened_at + duration]."""
    return listened_at, listened_at + timedelta(
        milliseconds=listen_duration_ms(duration_ms, played_ms)
    )


def history_interval(
    viewed_at: datetime,
    duration_ms: int | None,
    played_ms: int | None,
) -> tuple[datetime, datetime]:
    """Plex history reports a viewed_at end time, so the interval ends there."""
    duration = listen_duration_ms(duration_ms, played_ms)
    return viewed_at - timedelta(milliseconds=duration), viewed_at


def intervals_overlap(
    a_start: datetime,
    a_end: datetime,
    b_start: datetime,
    b_end: datetime,
    skew: timedelta = DEDUPE_SKEW,
) -> bool:
    """Two listen intervals overlap within the accepted skew tolerance."""
    return a_start <= b_end + skew and b_start <= a_end + skew


__all__ = [
    "CANDIDATE_LOOKBACK",
    "DEDUPE_SKEW",
    "MAX_LISTEN_MS",
    "counts",
    "dedupe_window",
    "history_interval",
    "id_count",
    "identity",
    "intervals_overlap",
    "listen_duration_ms",
    "listen_interval",
    "normalize_text",
    "same_recording",
]
