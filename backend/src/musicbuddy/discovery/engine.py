"""Discovery feed refresh and read-time visibility (DIS-01..05, DIS-08, DIS-09)."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import DiscoverySettings
from musicbuddy.db.discovery import Recommendation
from musicbuddy.db.models import User
from musicbuddy.discovery.scoring import (
    Candidate,
    absorb_candidate,
    add_candidate_identity,
    blend_household,
    build_seeds,
    candidate_aliases_compatible,
    candidate_has_ids,
    candidate_match_indices,
    excluded,
    explain,
    merge,
    score,
)
from musicbuddy.discovery.seeds import exclusion_sets, weighted_plays
from musicbuddy.discovery.sources import (
    ArtistInfo,
    DiscoveryProviders,
    SeedArtist,
    SimilarArtist,
    call_with_on_page,
)
from musicbuddy.jobs.control import JobStopped
from musicbuddy.listening.rules import normalize_text

logger = logging.getLogger(__name__)

MAX_REASONS = 5


class RefreshResult(list[Recommendation]):
    """Recommendations for one scope plus non-fatal refresh warnings."""

    warnings: list[str]
    published: bool

    def __init__(
        self,
        items: list[Recommendation] | None = None,
        warnings: list[str] | None = None,
        *,
        published: bool = True,
    ) -> None:
        super().__init__(items or [])
        self.warnings = list(warnings or [])
        self.published = published


@dataclass
class RefreshPlan:
    """A prepared refresh that has not yet written its feed rows."""

    user_id: int | None
    rows: list[Recommendation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    published: bool = True


@dataclass
class _ScopeSeeds:
    """Seed identity inputs and availability metadata for one refresh scope."""

    seeds: list[SeedArtist] = field(default_factory=list)
    favorites_unavailable: bool = False
    has_listen_seeds: bool = False


def _error_label(exc: BaseException) -> str:
    label = type(exc).__name__
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return f"{label} status={status_code}"
    return label


def _advisory_lock_key(*parts: object) -> int:
    value = ":".join(str(part) for part in parts)
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _lock_feed(db: Session, user_id: int | None) -> None:
    key = _advisory_lock_key("discovery_feed", user_id or 0)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _favorite_rows(
    providers: DiscoveryProviders,
    user_id: int,
    heartbeat: Callable[[], None] | None = None,
) -> tuple[list[tuple[str, str | None, str | None]], bool]:
    if providers.favorites is None:
        return [], False
    if heartbeat is not None:
        heartbeat()
    rows: list[tuple[str, str | None, str | None]]
    unavailable = False
    try:
        rows = list(
            call_with_on_page(
                providers.favorites.favorites,
                user_id,
                on_page=heartbeat,
            )
        )
    except JobStopped:
        raise
    except Exception as exc:
        logger.warning(
            "discovery favorites failed for user %s (%s)",
            user_id,
            _error_label(exc),
        )
        rows = []
        unavailable = True
    if heartbeat is not None:
        heartbeat()
    return rows, unavailable


def _user_seeds(
    db: Session,
    providers: DiscoveryProviders,
    cfg: DiscoverySettings,
    now: datetime,
    user_id: int,
    heartbeat: Callable[[], None] | None,
) -> _ScopeSeeds:
    weighted = weighted_plays(db, user_id, now, cfg)
    favorites, favorites_unavailable = _favorite_rows(
        providers, user_id, heartbeat
    )
    seeds = build_seeds(weighted, favorites, cfg)
    return _ScopeSeeds(
        seeds=seeds,
        favorites_unavailable=favorites_unavailable,
        has_listen_seeds=bool(weighted),
    )


def _seeds_for_scope(
    db: Session,
    providers: DiscoveryProviders,
    cfg: DiscoverySettings,
    now: datetime,
    user_id: int | None,
    heartbeat: Callable[[], None] | None = None,
) -> _ScopeSeeds:
    if user_id is not None:
        scope = _user_seeds(db, providers, cfg, now, user_id, heartbeat)
        if heartbeat is not None:
            heartbeat()
        return scope
    active_ids = db.scalars(
        select(User.id).where(User.disabled.is_(False)).order_by(User.id)
    ).all()
    per_user: dict[int, list[SeedArtist]] = {}
    favorites_unavailable = False
    has_listen_seeds = False
    for uid in active_ids:
        scope = _user_seeds(
            db, providers, cfg, now, int(uid), heartbeat
        )
        per_user[int(uid)] = scope.seeds
        favorites_unavailable = (
            favorites_unavailable or scope.favorites_unavailable
        )
        has_listen_seeds = has_listen_seeds or scope.has_listen_seeds
        if heartbeat is not None:
            heartbeat()
    return _ScopeSeeds(
        seeds=blend_household(per_user)[: cfg.max_seeds],
        favorites_unavailable=favorites_unavailable,
        has_listen_seeds=has_listen_seeds,
    )


def _collect_similars(
    seeds: list[SeedArtist],
    providers: DiscoveryProviders,
    warnings: list[str],
    heartbeat: Callable[[], None] | None = None,
) -> tuple[list[tuple[SeedArtist, list[SimilarArtist]]], list[bool]]:
    results: list[tuple[SeedArtist, list[SimilarArtist]]] = []
    blocked: set[int] = set()
    available = [False for _ in providers.similar]
    for seed in seeds:
        seed_mbid = seed.mbid.strip() if seed.mbid else ""
        for index, source in enumerate(providers.similar):
            if index in blocked:
                continue
            if getattr(source, "requires_mbid", False) and not seed_mbid:
                continue
            try:
                found = source.similar(seed)
            except ProviderBlocked as exc:
                blocked.add(index)
                source_name = str(getattr(source, "name", "") or f"source-{index}")
                message = (
                    f"{source_name} provider blocked until {exc.until.isoformat()}"
                )
                if message not in warnings:
                    warnings.append(message)
                logger.warning("%s", message)
            except JobStopped:
                raise
            except Exception as exc:
                logger.warning(
                    "similar source %s failed for seed %s (%s)",
                    getattr(source, "name", index),
                    seed.key,
                    _error_label(exc),
                )
            else:
                available[index] = True
                if found:
                    results.append((seed, list(found)))
            if heartbeat is not None:
                heartbeat()
        if heartbeat is not None:
            heartbeat()
    return results, available


def _sources_outage(
    providers: DiscoveryProviders,
    seeds: list[SeedArtist],
    available: list[bool],
    *,
    favorites_unavailable: bool = False,
    has_listen_seeds: bool = False,
) -> bool:
    if not providers.similar:
        return True
    if favorites_unavailable and not has_listen_seeds:
        return True
    if not seeds:
        return False
    return not any(available)


def _enrich(
    candidate: Candidate,
    providers: DiscoveryProviders,
    warnings: list[str],
) -> tuple[ArtistInfo | None, int | None]:
    if providers.enricher is None:
        return None, None
    try:
        info = providers.enricher.enrich(
            candidate.name, candidate.mbid, candidate.tidal_id
        )
    except JobStopped:
        raise
    except ProviderBlocked as exc:
        message = f"enricher provider blocked until {exc.until.isoformat()}"
        if message not in warnings:
            warnings.append(message)
        return None, None
    except Exception as exc:
        logger.warning(
            "enrichment failed for artist %s (%s)",
            candidate.name,
            _error_label(exc),
        )
        return None, None
    if info is None:
        return None, None
    add_candidate_identity(candidate, info.mbid, info.tidal_id, info.name)
    return info, info.listeners


def _coalesce_enriched(
    items: list[tuple[Candidate, ArtistInfo | None, int | None]],
) -> list[tuple[Candidate, ArtistInfo | None, int | None]]:
    ordered = [
        item for item in items if candidate_has_ids(item[0])
    ] + [
        item for item in items if not candidate_has_ids(item[0])
    ]
    coalesced: list[tuple[Candidate, ArtistInfo | None, int | None]] = []
    for candidate, info, listeners in ordered:
        matches = candidate_match_indices(
            [base for base, _base_info, _base_listeners in coalesced],
            candidate,
        )
        if not matches:
            coalesced.append((candidate, info, listeners))
            continue
        first = matches[0]
        base, base_info, base_listeners = coalesced[first]
        if not candidate_aliases_compatible(base, candidate):
            coalesced.append((candidate, info, listeners))
            continue
        absorb_candidate(base, candidate)
        if base_info is None and info is not None:
            base_info = info
        if base_listeners is None and listeners is not None:
            base_listeners = listeners
        for index in sorted(matches[1:], reverse=True):
            other, other_info, other_listeners = coalesced.pop(index)
            if candidate_aliases_compatible(base, other):
                absorb_candidate(base, other)
                if base_info is None and other_info is not None:
                    base_info = other_info
                if base_listeners is None and other_listeners is not None:
                    base_listeners = other_listeners
            else:
                coalesced.insert(index, (other, other_info, other_listeners))
        coalesced[first] = (base, base_info, base_listeners)
    return coalesced


def _seed_exclusion_sets(
    seeds: list[SeedArtist],
) -> tuple[set[str], set[str]]:
    keys: set[str] = set()
    names: set[str] = set()
    for seed in seeds:
        if seed.key:
            keys.add(seed.key)
        mbid = seed.mbid.strip() if seed.mbid else ""
        if mbid:
            keys.add(f"mbid:{mbid}")
        tidal_id = seed.tidal_id.strip() if seed.tidal_id else ""
        if tidal_id:
            keys.add(f"tidal:{tidal_id}")
        normalized = normalize_text(seed.name)
        if normalized:
            keys.add(f"name:{normalized}")
            names.add(normalized)
        if seed.key.startswith("mbid:"):
            value = seed.key[len("mbid:") :].strip()
            if value:
                keys.add(f"mbid:{value}")
        elif seed.key.startswith("tidal:"):
            value = seed.key[len("tidal:") :].strip()
            if value:
                keys.add(f"tidal:{value}")
        elif seed.key.startswith("name:"):
            value = seed.key[len("name:") :].strip()
            if value:
                keys.add(f"name:{value}")
                names.add(value)
    return keys, names


def _existing_rows(db: Session, user_id: int | None) -> list[Recommendation]:
    statement = select(Recommendation)
    if user_id is None:
        statement = statement.where(Recommendation.user_id.is_(None))
    else:
        statement = statement.where(Recommendation.user_id == user_id)
    statement = statement.order_by(
        Recommendation.score.desc(),
        Recommendation.raw_score.desc(),
        Recommendation.id.asc(),
    )
    return list(db.scalars(statement).all())


def _reasons(candidate: Candidate) -> list[dict[str, Any]]:
    ordered = sorted(
        candidate.contributions,
        key=lambda item: (item[0].weight * item[2], item[0].plays),
        reverse=True,
    )
    return [
        {
            "seed_key": seed.key,
            "seed_name": seed.name,
            "source": source,
            "similarity": round(float(similarity), 6),
        }
        for seed, source, similarity in ordered[:MAX_REASONS]
    ]


def _candidate_aliases(candidate: Candidate) -> list[str]:
    aliases: set[str] = set()
    if candidate.key:
        aliases.add(candidate.key)
    for mbid in candidate.mbids:
        cleaned = mbid.strip() if mbid else ""
        if cleaned:
            aliases.add(f"mbid:{cleaned}")
    if candidate.mbid:
        cleaned = candidate.mbid.strip()
        if cleaned:
            aliases.add(f"mbid:{cleaned}")
    for tidal_id in candidate.tidal_ids:
        cleaned = tidal_id.strip() if tidal_id else ""
        if cleaned:
            aliases.add(f"tidal:{cleaned}")
    if candidate.tidal_id:
        cleaned = candidate.tidal_id.strip()
        if cleaned:
            aliases.add(f"tidal:{cleaned}")
    for name in candidate.names:
        cleaned = name.strip() if name else ""
        if cleaned:
            aliases.add(f"name:{cleaned}")
    if candidate.name:
        normalized = normalize_text(candidate.name)
        if normalized:
            aliases.add(f"name:{normalized}")
    return sorted(aliases)


def prepare_refresh(
    db: Session,
    providers: DiscoveryProviders,
    cfg: DiscoverySettings,
    now: datetime,
    user_id: int | None,
    *,
    heartbeat: Callable[[], None] | None = None,
) -> RefreshPlan:
    """Gather provider data and prepare feed rows without writing them."""
    warnings: list[str] = []

    def beat() -> None:
        if heartbeat is not None:
            heartbeat()

    seed_scope = _seeds_for_scope(
        db, providers, cfg, now, user_id, heartbeat=heartbeat
    )
    seeds = seed_scope.seeds
    collected, available = _collect_similars(
        seeds, providers, warnings, heartbeat=heartbeat
    )
    if _sources_outage(
        providers,
        seeds,
        available,
        favorites_unavailable=seed_scope.favorites_unavailable,
        has_listen_seeds=seed_scope.has_listen_seeds,
    ):
        if "sources_unavailable" not in warnings:
            warnings.append("sources_unavailable")
        beat()
        return RefreshPlan(
            user_id=user_id,
            rows=_existing_rows(db, user_id),
            warnings=warnings,
            published=False,
        )

    merged = merge(collected, seeds=seeds)
    keys, names = exclusion_sets(db, user_id, now)
    seed_keys, seed_names = _seed_exclusion_sets(seeds)
    candidates = [
        candidate
        for candidate in merged.values()
        if not excluded(candidate, keys, names)
        and not excluded(candidate, seed_keys, seed_names)
    ]

    def preliminary(item: Candidate) -> tuple[float, int, str]:
        bounded, raw = score(item, cfg, None)
        return (-raw, -bounded, item.key)

    ranked_preliminary = sorted(candidates, key=preliminary)[
        : max(cfg.feed_size * 2, cfg.feed_size)
    ]

    enriched: list[tuple[Candidate, ArtistInfo | None, int | None]] = []
    for candidate in ranked_preliminary:
        beat()
        info, listeners = _enrich(candidate, providers, warnings)
        beat()
        enriched.append((candidate, info, listeners))

    coalesced = _coalesce_enriched(enriched)
    scored: list[tuple[int, float, Candidate, ArtistInfo | None]] = []
    for candidate, info, listeners in coalesced:
        if excluded(candidate, keys, names):
            continue
        if excluded(candidate, seed_keys, seed_names):
            continue
        bounded, raw = score(candidate, cfg, listeners)
        scored.append((bounded, raw, candidate, info))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2].key))

    kept: list[tuple[int, float, Candidate, ArtistInfo | None]] = []
    seen_keys: set[str] = set()
    for item in scored:
        if item[2].key in seen_keys:
            continue
        seen_keys.add(item[2].key)
        kept.append(item)
        if len(kept) >= cfg.feed_size:
            break

    household = user_id is None
    rows: list[Recommendation] = []
    for bounded, raw, candidate, info in kept:
        rows.append(
            Recommendation(
                user_id=user_id,
                artist_key=candidate.key,
                name=candidate.name[:512],
                artist_mbid=candidate.mbid,
                tidal_id=candidate.tidal_id,
                aliases=_candidate_aliases(candidate),
                image=info.image if info is not None else None,
                genres=list(info.genres) if info is not None else [],
                top_tracks=list(info.top_tracks) if info is not None else [],
                tidal_url=info.tidal_url if info is not None else None,
                score=bounded,
                raw_score=raw,
                sources=sorted(candidate.sources),
                reasons=_reasons(candidate),
                explanation=explain(candidate, household=household)[:500],
                computed_at=now,
            )
        )

    beat()
    return RefreshPlan(
        user_id=user_id,
        rows=rows,
        warnings=warnings,
        published=True,
    )


def publish_refresh(db: Session, plan: RefreshPlan) -> None:
    """Replace a scope's feed rows with a fresh plan under the per-scope lock."""
    if not plan.published:
        return
    _lock_feed(db, plan.user_id)
    if plan.user_id is None:
        db.execute(delete(Recommendation).where(Recommendation.user_id.is_(None)))
    else:
        db.execute(
            delete(Recommendation).where(Recommendation.user_id == plan.user_id)
        )
    db.add_all(plan.rows)
    db.flush()


def refresh(
    db: Session,
    providers: DiscoveryProviders,
    cfg: DiscoverySettings,
    now: datetime,
    user_id: int | None,
    *,
    heartbeat: Callable[[], None] | None = None,
) -> list[Recommendation]:
    """Recompute one person's feed or the household blend and replace its rows."""
    plan = prepare_refresh(
        db, providers, cfg, now, user_id, heartbeat=heartbeat
    )
    publish_refresh(db, plan)
    return RefreshResult(
        plan.rows,
        plan.warnings,
        published=plan.published,
    )


def _row_aliases(row: Recommendation) -> set[str]:
    aliases: set[str] = set()
    raw_aliases = row.aliases if isinstance(row.aliases, list) else []
    for alias in raw_aliases:
        if isinstance(alias, str) and alias.strip():
            aliases.add(alias.strip())
    if row.artist_key:
        aliases.add(row.artist_key.strip())
    if row.artist_mbid:
        mbid = row.artist_mbid.strip()
        if mbid:
            aliases.add(f"mbid:{mbid}")
    if row.tidal_id:
        tidal_id = row.tidal_id.strip()
        if tidal_id:
            aliases.add(f"tidal:{tidal_id}")
    normalized = normalize_text(row.name)
    if normalized:
        aliases.add(f"name:{normalized}")
    return aliases


def _alias_matches(
    aliases: set[str],
    keys: set[str],
    names: set[str],
) -> bool:
    for alias in aliases:
        if alias in keys:
            return True
        if alias.startswith("name:"):
            value = alias[len("name:") :].strip()
            if value and (value in names or f"name:{value}" in keys):
                return True
    return False


def visible(
    db: Session,
    viewer_id: int,
    rows: list[Recommendation],
    now: datetime | None = None,
) -> list[Recommendation]:
    """Filter out rows whose aliases match feedback, owned or monitored artists."""
    current = now if now is not None else utcnow()
    cache: dict[int, tuple[set[str], set[str]]] = {}

    def sets_for(user_id: int) -> tuple[set[str], set[str]]:
        if user_id not in cache:
            cache[user_id] = exclusion_sets(db, user_id, current)
        return cache[user_id]

    shown: list[Recommendation] = []
    for row in rows:
        aliases = _row_aliases(row)
        user_ids = [int(viewer_id)]
        if row.user_id is not None and int(row.user_id) != int(viewer_id):
            user_ids.append(int(row.user_id))
        hidden = False
        for user_id in user_ids:
            keys, names = sets_for(user_id)
            if _alias_matches(aliases, keys, names):
                hidden = True
                break
        if not hidden:
            shown.append(row)
    return shown


__all__ = [
    "RefreshPlan",
    "RefreshResult",
    "prepare_refresh",
    "publish_refresh",
    "refresh",
    "visible",
]
