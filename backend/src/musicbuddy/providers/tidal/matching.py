"""Artist-only catalog name matching for safe worker auto-linking (LIB-09)."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

ARTIST_SEARCH_LIMIT = 300

MatchReason = Literal["matched", "no_match", "ambiguous", "incomplete", "conflict"]


@dataclass(frozen=True)
class ArtistNameMatch:
    tidal_id: str | None
    reason: MatchReason


@dataclass(frozen=True)
class ArtistSearchPage:
    rows: tuple[Any, ...]
    top_hits: tuple[Any, ...]
    truncated: bool


def artist_name_key(name: str) -> str:
    """Normalize a name for exact comparison without dropping distinguishing text."""
    normalized = unicodedata.normalize("NFC", name).casefold()
    return " ".join(normalized.split())


def artist_search_query(name: str) -> str:
    """Return a whitespace-collapsed query for the artist-only catalog search."""
    return " ".join(name.split())


def _field(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    try:
        return getattr(item, name, None)
    except Exception:
        return None


def _row_name(item: Any, *, allow_title: bool) -> str | None:
    raw_name = _field(item, "name")
    if allow_title and not raw_name:
        raw_name = _field(item, "title")
    if not isinstance(raw_name, str):
        return None
    return raw_name


def _row_mbid(item: Any) -> str:
    raw_mbid = _field(item, "mbid") or _field(item, "artist_mbid")
    if raw_mbid is None:
        return ""
    return str(raw_mbid).strip()


def _mbid_key(value: str | None) -> str:
    return (value or "").strip().casefold()


def _valid_artist_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value <= 0:
            return None
        text = str(value)
    elif isinstance(value, str):
        if not value or not value.isascii() or not value.isdigit() or value[0] == "0":
            return None
        text = value
    else:
        return None
    if len(text) > 32:
        return None
    return text


def _legacy_artist_id(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _unwrap_items(items: Sequence[Any]) -> list[Any]:
    if items and isinstance(items[0], Mapping) and "item" in items[0]:
        return [
            item.get("item") if isinstance(item, Mapping) else item
            for item in items
        ]
    return list(items)


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return None


def _metadata_truncated(meta: Mapping[str, Any], row_count: int) -> bool:
    if "offset" in meta and _parse_int(meta["offset"]) != 0:
        return True
    if "totalNumberOfItems" in meta:
        total = _parse_int(meta["totalNumberOfItems"])
        if total is None or total > row_count:
            return True
    if meta.get("truncated") is True:
        return True
    return bool(meta.get("next"))


def _raw_top_hits(result: Mapping[str, Any]) -> list[Any] | None:
    if "topHit" not in result:
        return []
    raw = result["topHit"]
    if not raw:
        return []
    if not isinstance(raw, Mapping):
        return None
    top_type = raw.get("type")
    if not isinstance(top_type, str):
        return None
    if top_type.strip().upper() not in ("ARTIST", "ARTISTS"):
        return []
    value = raw.get("value")
    if value is None:
        return []
    if isinstance(value, Mapping):
        if "items" in value:
            raw_items = value["items"]
            if not isinstance(raw_items, (list, tuple)):
                return None
            return _unwrap_items(raw_items)
        if "item" in value and "name" not in value and "id" not in value:
            inner = value["item"]
            return [] if inner is None else [inner]
        return [value]
    if isinstance(value, (list, tuple)):
        return _unwrap_items(value)
    return None


def _mapped_top_hits(result: Mapping[str, Any]) -> list[Any] | None:
    if "top_hit" not in result:
        return []
    raw = result["top_hit"]
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return _unwrap_items(raw)
    if isinstance(raw, Mapping):
        if "item" in raw and "name" not in raw and "id" not in raw:
            inner = raw["item"]
            return [] if inner is None else [inner]
        return [raw]
    if isinstance(raw, (str, bytes, int, float, bool)):
        return None
    return [raw]


def artist_page(result: Any) -> ArtistSearchPage | None:
    """Normalize raw or already mapped TIDAL search results into one page."""
    if result is None:
        return ArtistSearchPage((), (), False)
    if isinstance(result, (list, tuple)):
        return ArtistSearchPage(tuple(_unwrap_items(result)), (), False)
    if not isinstance(result, Mapping):
        return None
    if "artists" not in result:
        return None
    raw_artists = result["artists"]
    collection: Mapping[str, Any] | None = None
    if isinstance(raw_artists, (list, tuple)):
        rows = tuple(_unwrap_items(raw_artists))
    elif isinstance(raw_artists, Mapping):
        raw_items = raw_artists.get("items")
        if not isinstance(raw_items, (list, tuple)):
            return None
        rows = tuple(_unwrap_items(raw_items))
        collection = raw_artists
    else:
        return None
    truncated = _metadata_truncated(result, len(rows))
    if collection is not None and _metadata_truncated(collection, len(rows)):
        truncated = True
    raw_tops = _raw_top_hits(result)
    mapped_tops = _mapped_top_hits(result)
    if raw_tops is None or mapped_tops is None:
        return None
    return ArtistSearchPage(rows, tuple(raw_tops + mapped_tops), truncated)


def match_artist_rows(
    rows: Sequence[Any],
    name: str,
    mbid: str | None = None,
    *,
    top_hits: Sequence[Any] = (),
    require_top: bool = False,
    strict_ids: bool = True,
    truncated: bool = False,
) -> ArtistNameMatch:
    """Match all exact-name rows and trust only one distinct valid artist id."""
    wanted_key = artist_name_key(name)
    if not wanted_key:
        return ArtistNameMatch(None, "no_match")
    if truncated or len(rows) >= ARTIST_SEARCH_LIMIT:
        return ArtistNameMatch(None, "incomplete")
    allow_title = not strict_ids
    ids: set[str] = set()
    candidate_mbids: list[str] = []
    for item in rows:
        raw_name = _row_name(item, allow_title=allow_title)
        if raw_name is None or not raw_name.strip():
            return ArtistNameMatch(None, "incomplete")
        if artist_name_key(raw_name) != wanted_key:
            continue
        raw_id = _field(item, "id")
        artist_id = (
            _valid_artist_id(raw_id) if strict_ids else _legacy_artist_id(raw_id)
        )
        if artist_id is None:
            return ArtistNameMatch(None, "incomplete")
        ids.add(artist_id)
        candidate_mbids.append(_row_mbid(item))
    if not ids:
        return ArtistNameMatch(None, "no_match")
    for item in top_hits:
        raw_name = _row_name(item, allow_title=allow_title)
        if raw_name is None or not raw_name.strip():
            return ArtistNameMatch(None, "incomplete")
        if artist_name_key(raw_name) != wanted_key:
            continue
        raw_id = _field(item, "id")
        artist_id = (
            _valid_artist_id(raw_id) if strict_ids else _legacy_artist_id(raw_id)
        )
        if artist_id is None:
            return ArtistNameMatch(None, "incomplete")
        ids.add(artist_id)
        candidate_mbids.append(_row_mbid(item))
    if len(ids) > 1:
        return ArtistNameMatch(None, "ambiguous")
    if require_top:
        first_name = _row_name(rows[0], allow_title=allow_title)
        if first_name is None or artist_name_key(first_name) != wanted_key:
            return ArtistNameMatch(None, "no_match")
    artist_id = next(iter(ids))
    local_mbid = _mbid_key(mbid)
    if local_mbid:
        for candidate_mbid in candidate_mbids:
            candidate_key = _mbid_key(candidate_mbid)
            if candidate_key and candidate_key != local_mbid:
                return ArtistNameMatch(None, "conflict")
    return ArtistNameMatch(artist_id, "matched")
