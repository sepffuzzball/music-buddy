"""Database-backed discovery seed and exclusion queries (DIS-01, DIS-04)."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, exists, or_, select, text
from sqlalchemy.orm import Session

from musicbuddy.core.settings_store import DiscoverySettings
from musicbuddy.db.discovery import DiscoveryFeedback
from musicbuddy.db.music import Album, Artist, Track
from musicbuddy.listening.rules import normalize_text

WeightedRow = tuple[str, str, str | None, str | None, float, int]


def _normalized_sql(expr: str) -> str:
    return (
        "btrim(regexp_replace(regexp_replace(lower("
        + expr
        + "), '[^[:alnum:][:space:]]|_', ' ', 'g'), '[[:space:]]+', ' ', 'g'))"
    )


def weighted_plays(
    db: Session,
    user_id: int | None,
    now: datetime,
    cfg: DiscoverySettings,
) -> list[WeightedRow]:
    """Aggregate decayed play weights over the discovery window in SQL."""
    cutoff = now - timedelta(days=cfg.window_days)
    effective_mbid = (
        "coalesce(nullif(btrim(artists.mbid), ''), "
        "nullif(btrim(l.artist_mbids->>0), ''))"
    )
    effective_name = "coalesce(nullif(btrim(artists.name), ''), l.artist_name)"
    normalized_name = _normalized_sql(effective_name)

    conditions = ["l.listened_at >= :cutoff", "l.listened_at <= :now"]
    params: dict[str, object] = {
        "cutoff": cutoff,
        "now": now,
        "half_life": float(cfg.half_life_days),
    }
    if user_id is not None:
        conditions.append("l.user_id = :user_id")
        params["user_id"] = user_id

    sql = f"""
        SELECT
            {effective_mbid} AS mbid,
            max({effective_name}) AS name,
            max(artists.tidal_id) AS tidal_id,
            {normalized_name} AS norm_name,
            SUM(
                power(
                    0.5,
                    extract(epoch from (:now - l.listened_at))
                    / (:half_life * 86400.0)
                )
            ) AS decayed_sum,
            count(*) AS plays
        FROM listens AS l
        LEFT JOIN artists ON artists.id = l.artist_id
        WHERE {" AND ".join(conditions)}
        GROUP BY {effective_mbid}, {normalized_name}
        ORDER BY decayed_sum DESC
    """
    rows = db.execute(text(sql), params).mappings().all()

    merged: dict[str, WeightedRow] = {}
    for row in rows:
        mbid = row["mbid"]
        tidal_id = row["tidal_id"]
        name = str(row["name"])
        key = f"mbid:{mbid}" if mbid else f"name:{normalize_text(name)}"
        decayed_sum = float(row["decayed_sum"])
        plays = int(row["plays"])
        existing = merged.get(key)
        if existing is None:
            merged[key] = (key, name, mbid, tidal_id, decayed_sum, plays)
        else:
            merged[key] = (
                key,
                existing[1] or name,
                existing[2] or mbid,
                existing[3] or tidal_id,
                existing[4] + decayed_sum,
                existing[5] + plays,
            )
    return sorted(merged.values(), key=lambda item: (-item[4], item[0]))


def _add_identity(
    keys: set[str],
    names: set[str],
    mbid: str | None,
    tidal_id: str | None,
    name: str,
    *,
    extra_mbids: tuple[str, ...] | list[str] = (),
    extra_tidal_ids: tuple[str, ...] | list[str] = (),
) -> None:
    for value in [mbid, *extra_mbids]:
        cleaned = value.strip() if value else ""
        if cleaned:
            keys.add(f"mbid:{cleaned}")
    for value in [tidal_id, *extra_tidal_ids]:
        cleaned = value.strip() if value else ""
        if cleaned:
            keys.add(f"tidal:{cleaned}")
    normalized = normalize_text(name)
    if normalized:
        keys.add(f"name:{normalized}")
        names.add(normalized)


def _key_identity(key: str) -> tuple[str | None, str | None]:
    if key.startswith("mbid:"):
        value = key[len("mbid:") :].strip()
        return value or None, None
    if key.startswith("tidal:"):
        value = key[len("tidal:") :].strip()
        return None, value or None
    return None, None


def exclusion_sets(
    db: Session,
    user_id: int | None,
    now: datetime,
) -> tuple[set[str], set[str]]:
    """Return (keys, normalized names) excluded for a person or the household."""
    keys: set[str] = set()
    names: set[str] = set()

    has_album = exists(select(Album.id).where(Album.artist_id == Artist.id))
    has_track = exists(
        select(Track.id)
        .join(Album, Track.album_id == Album.id)
        .where(Album.artist_id == Artist.id)
    )
    library_artists = db.scalars(
        select(Artist).where(or_(Artist.monitored.is_(True), has_album, has_track))
    ).all()
    for artist in library_artists:
        extra_mbids: list[str] = []
        extra_tidal_ids: list[str] = []
        extra = artist.extra if isinstance(artist.extra, dict) else {}
        for field, target in (
            ("mbids", extra_mbids),
            ("artist_mbids", extra_mbids),
            ("secondary_mbids", extra_mbids),
            ("tidal_ids", extra_tidal_ids),
            ("secondary_tidal_ids", extra_tidal_ids),
        ):
            raw = extra.get(field)
            if isinstance(raw, list):
                target.extend(str(item) for item in raw if isinstance(item, str))
        _add_identity(
            keys,
            names,
            artist.mbid,
            artist.tidal_id,
            artist.name,
            extra_mbids=extra_mbids,
            extra_tidal_ids=extra_tidal_ids,
        )

    if user_id is not None:
        feedback_rows = db.scalars(
            select(DiscoveryFeedback).where(
                DiscoveryFeedback.user_id == user_id,
                or_(
                    DiscoveryFeedback.kind == "dismissed",
                    and_(
                        DiscoveryFeedback.kind == "snoozed",
                        or_(
                            DiscoveryFeedback.until.is_(None),
                            DiscoveryFeedback.until > now,
                        ),
                    ),
                ),
            )
        ).all()
        for feedback in feedback_rows:
            keys.add(feedback.artist_key)
            parsed_mbid, parsed_tidal_id = _key_identity(feedback.artist_key)
            extra_mbids = [parsed_mbid] if parsed_mbid else []
            _add_identity(
                keys,
                names,
                feedback.artist_mbid or parsed_mbid,
                parsed_tidal_id,
                feedback.name,
                extra_mbids=extra_mbids,
            )

    return keys, names


__all__ = ["WeightedRow", "exclusion_sets", "weighted_plays"]
