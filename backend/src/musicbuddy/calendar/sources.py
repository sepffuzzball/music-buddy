"""Release calendar sources: MusicBrainz, TIDAL and ListenBrainz (CAL-01)."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.orm import Session

from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Artist
from musicbuddy.providers.listenbrainz import FreshReleasesProvider
from musicbuddy.providers.musicbrainz import MusicBrainzProvider
from musicbuddy.providers.tidal import SourceProvider

_KIND_ALIASES = {
    "album": "album",
    "albums": "album",
    "ep": "ep",
    "eps": "ep",
    "extended play": "ep",
    "extended-play": "ep",
    "single": "single",
    "singles": "single",
    "live": "live",
    "compilation": "compilation",
    "remix": "remix",
    "other": "other",
}
_PARTIAL_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_title(value: Any) -> str:
    return _WHITESPACE_RE.sub(" ", str(value or "").strip().casefold())


def normalize_kind(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return "album"
    if raw in _KIND_ALIASES:
        return _KIND_ALIASES[raw]
    if raw in ("extended play", "extended-play", "ep"):
        return "ep"
    if "single" in raw:
        return "single"
    if raw == "ep" or " ep" in f" {raw}" or raw.startswith("ep "):
        return "ep"
    if "live" in raw:
        return "live"
    if "compilation" in raw:
        return "compilation"
    if "remix" in raw:
        return "remix"
    if "album" in raw:
        return "album"
    return "other"


def _musicbrainz_kind(primary: Any, secondary: Any) -> str:
    lowered: set[str] = set()
    if isinstance(secondary, (list, tuple)):
        lowered = {str(item).strip().lower() for item in secondary}
    for candidate in ("live", "compilation", "remix"):
        if candidate in lowered:
            return candidate
    return normalize_kind(primary or "album")


def parse_release_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = _PARTIAL_DATE_RE.match(text)
    if match is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.date()
    year = int(match.group(1))
    month = int(match.group(2) or 1)
    day = int(match.group(3) or 1)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def monitored_since(artist: Artist) -> date:
    extra = artist.extra if isinstance(artist.extra, dict) else {}
    raw = extra.get("monitored_at")
    parsed = parse_release_date(raw)
    if parsed is not None:
        return parsed
    created = artist.created_at
    if isinstance(created, datetime):
        if created.tzinfo is None:
            return created.date()
        return created.astimezone(UTC).date()
    if isinstance(created, date):
        return created
    return utcnow().date()


def release_allowed(artist: Artist, kind: str, release_date: date | None) -> bool:
    normalized_kind = normalize_kind(kind)
    policy = str(artist.policy or "all").strip().lower()
    if policy == "albums":
        return normalized_kind == "album"
    if policy == "albums_eps":
        return normalized_kind in ("album", "ep")
    release_types = {
        normalize_kind(item)
        for item in (artist.release_types or [])
        if str(item or "").strip()
    }
    if policy == "future":
        if release_date is None:
            return False
        return release_date >= monitored_since(artist) and normalized_kind in release_types
    return normalized_kind in release_types


def _candidate(
    *,
    source: str,
    title: Any,
    kind: Any,
    release_date: Any,
    mbid: Any = None,
    tidal_id: Any = None,
    cover: Any = None,
) -> dict[str, Any] | None:
    normalized_title = str(title or "").strip()
    if not normalized_title:
        return None
    mbid_text = str(mbid).strip() if mbid is not None else ""
    tidal_text = str(tidal_id).strip() if tidal_id is not None else ""
    cover_text = str(cover).strip() if cover is not None else ""
    return {
        "source": source,
        "mbid": mbid_text or None,
        "tidal_id": tidal_text or None,
        "title": normalized_title,
        "kind": normalize_kind(kind),
        "release_date": parse_release_date(release_date),
        "cover": cover_text or None,
    }


def _merge_key_title_date(item: dict[str, Any]) -> tuple[str, date | None]:
    return normalize_title(item.get("title")), item.get("release_date")


def merge_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for candidate in candidates:
        match: dict[str, Any] | None = None
        mbid = candidate.get("mbid")
        tidal_id = candidate.get("tidal_id")
        if mbid:
            match = next((item for item in merged if item.get("mbid") == mbid), None)
        if match is None and tidal_id:
            match = next(
                (item for item in merged if item.get("tidal_id") == tidal_id), None
            )
        if match is None:
            key = _merge_key_title_date(candidate)
            if key[0]:
                match = next(
                    (
                        item
                        for item in merged
                        if _merge_key_title_date(item) == key
                    ),
                    None,
                )
        if match is None:
            merged.append(dict(candidate))
            continue
        if not match.get("mbid") and mbid:
            match["mbid"] = mbid
        if not match.get("tidal_id") and tidal_id:
            match["tidal_id"] = tidal_id
        if not match.get("cover") and candidate.get("cover"):
            match["cover"] = candidate["cover"]
        if match.get("release_date") is None and candidate.get("release_date") is not None:
            match["release_date"] = candidate["release_date"]
        if match.get("kind") in (None, "", "other") and candidate.get("kind"):
            match["kind"] = candidate["kind"]
    return merged


def _musicbrainz_candidates(
    artist: Artist,
    provider: MusicBrainzProvider | None,
    today: date,
) -> list[dict[str, Any]]:
    if provider is None or not artist.mbid:
        return []
    try:
        groups = provider.release_groups(artist.mbid)
    except ProviderBlocked:
        raise
    except Exception:
        return []
    rows: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        release_date = parse_release_date(
            group.get("first-release-date") or group.get("release_date")
        )
        if release_date is None or release_date < today:
            continue
        candidate = _candidate(
            source="musicbrainz",
            title=group.get("title"),
            kind=_musicbrainz_kind(
                group.get("primary-type"), group.get("secondary-types")
            ),
            release_date=release_date,
            mbid=group.get("id") or group.get("mbid"),
        )
        if candidate is not None:
            rows.append(candidate)
    return rows


def _tidal_candidates(
    artist: Artist,
    provider: SourceProvider | None,
) -> list[dict[str, Any]]:
    if provider is None or not artist.tidal_id:
        return []
    try:
        summaries = provider.discography(artist.tidal_id)
    except ProviderBlocked:
        raise
    except Exception:
        return []
    rows: list[dict[str, Any]] = []
    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        candidate = _candidate(
            source="tidal",
            title=summary.get("title") or summary.get("name"),
            kind=summary.get("kind") or summary.get("type"),
            release_date=summary.get("date") or summary.get("release_date"),
            mbid=summary.get("mbid"),
            tidal_id=summary.get("id"),
            cover=summary.get("cover"),
        )
        if candidate is not None:
            rows.append(candidate)
    return rows


def _row_artist_mbids(row: dict[str, Any]) -> set[str]:
    raw = row.get("artist_mbids") or row.get("artist_mbid") or row.get("artist_mbid_list")
    values: list[Any]
    if isinstance(raw, (list, tuple)):
        values = list(raw)
    elif raw is None:
        values = []
    else:
        values = [raw]
    result: set[str] = set()
    for item in values:
        if isinstance(item, dict):
            item = item.get("mbid") or item.get("id")
        text = str(item or "").strip().lower()
        if text:
            result.add(text)
    return result


def fetch_fresh_releases(
    provider: FreshReleasesProvider | None,
) -> list[dict[str, Any]] | None:
    """Fetch all fresh releases once for a scan, or None when unavailable."""
    if provider is None:
        return None
    try:
        return provider.fresh_releases()
    except ProviderBlocked:
        raise
    except TypeError:
        # Compatibility with providers exposing only the single-artist method.
        return None
    except Exception:
        return []


def _listenbrainz_candidates(
    artist: Artist,
    provider: FreshReleasesProvider | None,
    fresh: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if provider is None or not artist.mbid:
        return []
    wanted = artist.mbid.strip().lower()
    if fresh is None:
        try:
            fetched = provider.fresh_releases(artist.mbid)
        except ProviderBlocked:
            raise
        except Exception:
            return []
        # A single-artist provider may omit artist identifiers on its rows.
        matches = [
            row
            for row in fetched
            if isinstance(row, dict)
            and (not _row_artist_mbids(row) or wanted in _row_artist_mbids(row))
        ]
    else:
        matches = [
            row
            for row in fresh
            if isinstance(row, dict) and wanted in _row_artist_mbids(row)
        ]
    rows: list[dict[str, Any]] = []
    for release in matches:
        candidate = _candidate(
            source="listenbrainz",
            title=release.get("title") or release.get("release_name"),
            kind=release.get("kind") or release.get("primary_type"),
            release_date=release.get("release_date") or release.get("date"),
            mbid=release.get("mbid")
            or release.get("release_group_mbid")
            or release.get("release_mbid"),
            tidal_id=release.get("tidal_id"),
        )
        if candidate is not None:
            rows.append(candidate)
    return rows


def collect_releases(
    db: Session,
    artist: Artist,
    settings: Settings,
    *,
    tidal_source: SourceProvider | None = None,
    musicbrainz_provider: MusicBrainzProvider | None = None,
    listenbrainz_provider: FreshReleasesProvider | None = None,
    listenbrainz_releases: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Collect, merge and policy-filter upcoming releases for one artist."""
    del db, settings
    current = now or utcnow()
    today = current.astimezone(UTC).date() if current.tzinfo else current.date()
    candidates: list[dict[str, Any]] = []
    candidates.extend(_musicbrainz_candidates(artist, musicbrainz_provider, today))
    candidates.extend(_tidal_candidates(artist, tidal_source))
    candidates.extend(
        _listenbrainz_candidates(
            artist,
            listenbrainz_provider,
            fresh=listenbrainz_releases,
        )
    )
    merged = merge_candidates(candidates)
    return [
        item
        for item in merged
        if release_allowed(
            artist,
            str(item.get("kind") or ""),
            item.get("release_date"),
        )
    ]


__all__ = [
    "collect_releases",
    "fetch_fresh_releases",
    "merge_candidates",
    "monitored_since",
    "normalize_kind",
    "normalize_title",
    "parse_release_date",
    "release_allowed",
]
