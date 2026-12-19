"""Pure discovery rules: keys, decay, seeds, merge, scoring, explanations (DIS-01..05)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import timedelta

from musicbuddy.core.settings_store import DiscoverySettings
from musicbuddy.discovery.sources import SeedArtist, SimilarArtist
from musicbuddy.listening.rules import normalize_text

WeightedRow = tuple[str, str, str | None, str | None, float, int]
FavoriteRow = tuple[str, str | None, str | None]
Contribution = tuple[SeedArtist, str, float]


def artist_key(mbid: str | None, tidal_id: str | None, name: str) -> str:
    """Return the canonical artist identity key: MBID > TIDAL id > normalized name."""
    mbid_value = mbid.strip() if mbid else ""
    if mbid_value:
        return f"mbid:{mbid_value}"
    tidal_value = tidal_id.strip() if tidal_id else ""
    if tidal_value:
        return f"tidal:{tidal_value}"
    return f"name:{normalize_text(name)}"


def _clean_id(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip()
    return cleaned or None


def _key_identity(key: str) -> tuple[str | None, str | None, str | None]:
    if key.startswith("mbid:"):
        value = key[len("mbid:") :].strip()
        return value or None, None, None
    if key.startswith("tidal:"):
        value = key[len("tidal:") :].strip()
        return None, value or None, None
    if key.startswith("name:"):
        value = key[len("name:") :].strip()
        return None, None, value or None
    return None, None, None


def decay(age: timedelta, half_life_days: float) -> float:
    """Weight a play by its age: 0.5 ** (age_days / half_life_days)."""
    age_days = age.total_seconds() / 86400.0
    return float(0.5 ** (age_days / half_life_days))


@dataclass
class _SeedAccum:
    name: str
    mbid: str | None
    weight: float = 0.0
    plays: int = 0
    favorite: bool = False
    mbids: set[str] = field(default_factory=set)
    tidal_ids_seen: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)
    decayed_sum: float = 0.0

    @property
    def tidal_id(self) -> str | None:
        if len(self.tidal_ids_seen) == 1:
            return next(iter(self.tidal_ids_seen))
        return None

    @property
    def tidal_ids(self) -> set[str]:
        if len(self.tidal_ids_seen) == 1:
            return set(self.tidal_ids_seen)
        return set()

    def add_identity(
        self,
        mbid: str | None,
        tidal_id: str | None,
        name: str | None,
    ) -> None:
        clean_mbid = _clean_id(mbid)
        if clean_mbid:
            self.mbids.add(clean_mbid)
            if not self.mbid:
                self.mbid = clean_mbid
        clean_tidal = _clean_id(tidal_id)
        if clean_tidal:
            self.tidal_ids_seen.add(clean_tidal)
        if name and name.strip():
            if not (self.name or "").strip():
                self.name = name.strip()
            normalized = normalize_text(name)
            if normalized:
                self.names.add(normalized)
        normalized_current = normalize_text(self.name) if self.name else ""
        if normalized_current:
            self.names.add(normalized_current)

    def conflicts(
        self,
        mbid: str | None,
        tidal_id: str | None,
        tidal_ids_seen: set[str] | frozenset[str] | None = None,
    ) -> bool:
        clean_mbid = _clean_id(mbid)
        shared_mbid = bool(clean_mbid and clean_mbid in self.mbids)
        if clean_mbid and self.mbids and not shared_mbid:
            return True
        if shared_mbid:
            return False
        clean_tidal = _clean_id(tidal_id)
        tidal_ids = set(self.tidal_ids_seen)
        if tidal_ids_seen:
            tidal_ids.update(
                clean
                for value in tidal_ids_seen
                if (clean := _clean_id(value))
            )
        if clean_tidal:
            tidal_ids.add(clean_tidal)
        return len(tidal_ids) > 1

    def has_ids(self) -> bool:
        return bool(self.mbids or self.tidal_ids_seen)


def _find_seed_accum(
    entries: list[_SeedAccum],
    mbid: str | None,
    tidal_id: str | None,
    name: str,
    tidal_ids_seen: set[str] | frozenset[str] | None = None,
) -> _SeedAccum | None:
    clean_mbid = _clean_id(mbid)
    if clean_mbid:
        for entry in entries:
            if clean_mbid in entry.mbids:
                return entry
    clean_tidal = _clean_id(tidal_id)
    incoming_tidal: set[str] = {
        clean
        for value in (tidal_ids_seen or ())
        if (clean := _clean_id(value))
    }
    if clean_tidal:
        incoming_tidal.add(clean_tidal)
    if len(incoming_tidal) == 1:
        alias = next(iter(incoming_tidal))
        for entry in entries:
            if alias in entry.tidal_ids:
                return entry
    normalized = normalize_text(name)
    if not normalized:
        return None
    compatible = [
        entry
        for entry in entries
        if not entry.conflicts(clean_mbid, clean_tidal, incoming_tidal)
        and normalized in entry.names
    ]
    if not clean_mbid and not incoming_tidal:
        idless = [entry for entry in compatible if not entry.has_ids()]
        if idless:
            return idless[0]
        if len(compatible) == 1:
            return compatible[0]
        return None
    if len(compatible) == 1:
        return compatible[0]
    return None


def _new_seed_accum(
    mbid: str | None,
    tidal_id: str | None,
    name: str,
) -> _SeedAccum:
    entry = _SeedAccum(
        name=name.strip() if name else "",
        mbid=_clean_id(mbid),
    )
    entry.add_identity(mbid, tidal_id, name)
    return entry


def build_seeds(
    weighted: list[WeightedRow],
    favorites: list[FavoriteRow],
    cfg: DiscoverySettings,
) -> list[SeedArtist]:
    """Normalize decayed play sums to a top weight of 1.0 and reconcile favorites."""
    weighted_items: list[tuple[str | None, str | None, str, float, int]] = []
    for key, name, mbid, tidal_id, decayed_sum, plays in weighted:
        key_mbid, key_tidal, key_name = _key_identity(key)
        weighted_items.append(
            (
                _clean_id(mbid) or key_mbid,
                _clean_id(tidal_id) or key_tidal,
                name or key_name or "",
                decayed_sum,
                plays,
            )
        )
    favorite_items = [
        (_clean_id(fav_mbid), _clean_id(fav_tidal_id), fav_name)
        for fav_name, fav_mbid, fav_tidal_id in favorites
    ]

    entries: list[_SeedAccum] = []

    def add_weighted(
        mbid: str | None,
        tidal_id: str | None,
        name: str,
        decayed_sum: float,
        plays: int,
    ) -> None:
        entry = _find_seed_accum(entries, mbid, tidal_id, name)
        if entry is None:
            entry = _new_seed_accum(mbid, tidal_id, name)
            entries.append(entry)
        entry.add_identity(mbid, tidal_id, name)
        entry.decayed_sum += decayed_sum
        entry.plays += plays

    def add_favorite(
        mbid: str | None,
        tidal_id: str | None,
        name: str,
    ) -> None:
        entry = _find_seed_accum(entries, mbid, tidal_id, name)
        if entry is None:
            entry = _new_seed_accum(mbid, tidal_id, name)
            entries.append(entry)
        entry.add_identity(mbid, tidal_id, name)
        entry.favorite = True

    weighted_idless = [item for item in weighted_items if not item[0] and not item[1]]
    weighted_with_ids = [item for item in weighted_items if item[0] or item[1]]
    favorites_idless = [item for item in favorite_items if not item[0] and not item[1]]
    favorites_with_ids = [item for item in favorite_items if item[0] or item[1]]

    for mbid, tidal_id, name, decayed_sum, plays in weighted_with_ids:
        add_weighted(mbid, tidal_id, name, decayed_sum, plays)
    for mbid, tidal_id, name in favorites_with_ids:
        add_favorite(mbid, tidal_id, name)
    for mbid, tidal_id, name, decayed_sum, plays in weighted_idless:
        add_weighted(mbid, tidal_id, name, decayed_sum, plays)
    for mbid, tidal_id, name in favorites_idless:
        add_favorite(mbid, tidal_id, name)

    max_sum = max((entry.decayed_sum for entry in entries), default=0.0)
    for entry in entries:
        entry.weight = entry.decayed_sum / max_sum if max_sum > 0 else 0.0
        if entry.favorite:
            entry.weight = max(entry.weight, float(cfg.favorite_weight))

    seeds = [
        SeedArtist(
            key=artist_key(entry.mbid, entry.tidal_id, entry.name),
            name=entry.name,
            mbid=entry.mbid,
            tidal_id=entry.tidal_id,
            weight=entry.weight,
            plays=entry.plays,
            favorite=entry.favorite,
            tidal_ids_seen=frozenset(entry.tidal_ids_seen),
        )
        for entry in entries
    ]
    seeds.sort(key=lambda seed: seed.weight, reverse=True)
    return seeds[: cfg.max_seeds]


def blend_household(per_user: dict[int, list[SeedArtist]]) -> list[SeedArtist]:
    """Normalize each person's total weight to 1, sum, then rescale top to 1.0."""
    items: list[
        tuple[
            SeedArtist,
            float,
            str | None,
            str | None,
            str,
            frozenset[str],
        ]
    ] = []
    for user_id in sorted(per_user):
        seeds = per_user[user_id]
        total_weight = sum(max(0.0, seed.weight) for seed in seeds)
        if total_weight <= 0:
            continue
        for seed in seeds:
            key_mbid, key_tidal, key_name = _key_identity(seed.key)
            mbid = _clean_id(seed.mbid or key_mbid)
            fallback_tidal = _clean_id(seed.tidal_id or key_tidal)
            tidal_ids_seen = frozenset(
                clean
                for value in seed.tidal_ids_seen
                if (clean := _clean_id(value))
            )
            if not tidal_ids_seen and fallback_tidal:
                tidal_ids_seen = frozenset({fallback_tidal})
            tidal_id = (
                next(iter(tidal_ids_seen))
                if len(tidal_ids_seen) == 1
                else None
            )
            name = seed.name or key_name or ""
            items.append(
                (
                    seed,
                    max(0.0, seed.weight) / total_weight,
                    mbid,
                    tidal_id,
                    name,
                    tidal_ids_seen,
                )
            )

    ordered = [
        item for item in items if item[2] or item[5]
    ] + [
        item for item in items if not item[2] and not item[5]
    ]
    totals: list[_SeedAccum] = []
    for seed, contribution, mbid, tidal_id, name, tidal_ids_seen in ordered:
        entry = _find_seed_accum(
            totals,
            mbid,
            tidal_id,
            name,
            tidal_ids_seen=tidal_ids_seen,
        )
        if entry is None:
            entry = _new_seed_accum(mbid, tidal_id, name)
            totals.append(entry)
        entry.add_identity(mbid, tidal_id, name)
        entry.tidal_ids_seen.update(tidal_ids_seen)
        entry.weight += contribution
        entry.plays += seed.plays
        entry.favorite = entry.favorite or seed.favorite

    max_weight = max((entry.weight for entry in totals), default=0.0)
    blended = [
        SeedArtist(
            key=artist_key(entry.mbid, entry.tidal_id, entry.name),
            name=entry.name,
            mbid=entry.mbid,
            tidal_id=entry.tidal_id,
            weight=entry.weight / max_weight if max_weight > 0 else 0.0,
            plays=entry.plays,
            favorite=entry.favorite,
            tidal_ids_seen=frozenset(entry.tidal_ids_seen),
        )
        for entry in totals
    ]
    blended.sort(key=lambda seed: seed.weight, reverse=True)
    return blended


@dataclass(init=False)
class Candidate:
    """A merged discovery candidate with its per-seed, per-source contributions."""

    key: str
    name: str
    mbid: str | None
    contributions: list[Contribution]
    sources: set[str]
    mbids: set[str]
    tidal_ids_seen: set[str]
    names: set[str]

    def __init__(
        self,
        key: str,
        name: str,
        mbid: str | None,
        tidal_id: str | None = None,
        contributions: list[Contribution] | None = None,
        sources: set[str] | None = None,
        mbids: set[str] | None = None,
        tidal_ids_seen: set[str] | None = None,
        names: set[str] | None = None,
        *,
        tidal_ids: set[str] | None = None,
    ) -> None:
        self.key = key
        self.name = name
        self.mbid = mbid
        self.contributions = list(contributions) if contributions is not None else []
        self.sources = set(sources) if sources is not None else set()
        self.mbids = {
            clean for value in (mbids or set()) if (clean := _clean_id(value))
        }
        self.tidal_ids_seen = {
            clean
            for value in (tidal_ids_seen or set())
            if (clean := _clean_id(value))
        }
        if tidal_ids:
            self.tidal_ids_seen.update(
                clean for value in tidal_ids if (clean := _clean_id(value))
            )
        self.names = set(names) if names is not None else set()
        add_candidate_identity(self, mbid, tidal_id, name)

    @property
    def tidal_id(self) -> str | None:
        if len(self.tidal_ids_seen) == 1:
            return next(iter(self.tidal_ids_seen))
        return None

    @tidal_id.setter
    def tidal_id(self, value: str | None) -> None:
        clean = _clean_id(value)
        if clean:
            self.tidal_ids_seen.add(clean)

    @property
    def tidal_ids(self) -> set[str]:
        if len(self.tidal_ids_seen) == 1:
            return set(self.tidal_ids_seen)
        return set()


def add_candidate_identity(
    candidate: Candidate,
    mbid: str | None,
    tidal_id: str | None,
    name: str | None,
) -> None:
    clean_mbid = _clean_id(mbid)
    if clean_mbid:
        candidate.mbids.add(clean_mbid)
        if not candidate.mbid:
            candidate.mbid = clean_mbid
    clean_tidal = _clean_id(tidal_id)
    if clean_tidal:
        candidate.tidal_ids_seen.add(clean_tidal)
    if name and name.strip():
        if not (candidate.name or "").strip():
            candidate.name = name.strip()
        normalized = normalize_text(name)
        if normalized:
            candidate.names.add(normalized)
    normalized_current = normalize_text(candidate.name) if candidate.name else ""
    if normalized_current:
        candidate.names.add(normalized_current)
    candidate.key = artist_key(candidate.mbid, candidate.tidal_id, candidate.name)


def _candidate_id_sets(candidate: Candidate) -> tuple[set[str], set[str]]:
    mbids = {value.strip() for value in candidate.mbids if value and value.strip()}
    if candidate.mbid and candidate.mbid.strip():
        mbids.add(candidate.mbid.strip())
    tidal_ids = {
        value.strip()
        for value in candidate.tidal_ids_seen
        if value and value.strip()
    }
    if candidate.tidal_id and candidate.tidal_id.strip():
        tidal_ids.add(candidate.tidal_id.strip())
    return mbids, tidal_ids


def _tidal_aliases(tidal_ids_seen: set[str]) -> set[str]:
    if len(tidal_ids_seen) == 1:
        return set(tidal_ids_seen)
    return set()


def _candidate_names(candidate: Candidate) -> set[str]:
    names = {name for name in candidate.names if name}
    if candidate.name:
        normalized = normalize_text(candidate.name)
        if normalized:
            names.add(normalized)
    return names


def candidate_has_ids(candidate: Candidate) -> bool:
    """Return True when the candidate carries an MBID or TIDAL identity."""
    mbids, tidal_ids = _candidate_id_sets(candidate)
    return bool(mbids or tidal_ids)


def candidate_aliases_compatible(a: Candidate, b: Candidate) -> bool:
    """Return True when merging aliases is allowed for two candidates.

    An exact MBID match always merges. Merges without a shared MBID are
    blocked by different non-null MBIDs and by observed TIDAL ids whose union
    has more than one element.
    """
    a_mbids, a_tidal = _candidate_id_sets(a)
    b_mbids, b_tidal = _candidate_id_sets(b)
    if a_mbids & b_mbids:
        return True
    if a_mbids and b_mbids:
        return False
    return len(a_tidal | b_tidal) <= 1


def candidates_match(a: Candidate, b: Candidate) -> bool:
    """Return True when two candidates share an alias without conflicting ids."""
    if not candidate_aliases_compatible(a, b):
        return False
    a_mbids, a_tidal_seen = _candidate_id_sets(a)
    b_mbids, b_tidal_seen = _candidate_id_sets(b)
    if a_mbids & b_mbids:
        return True
    a_tidal = _tidal_aliases(a_tidal_seen)
    b_tidal = _tidal_aliases(b_tidal_seen)
    if a_tidal & b_tidal:
        return True
    if a_mbids and b_mbids:
        return False
    if a_tidal_seen and b_tidal_seen:
        return False
    return bool(_candidate_names(a) & _candidate_names(b))


def candidate_match_indices(
    existing: list[Candidate],
    incoming: Candidate,
) -> list[int]:
    """Return existing candidate indices that ``incoming`` may absorb into."""
    compatible = [
        index
        for index, candidate in enumerate(existing)
        if candidate_aliases_compatible(candidate, incoming)
    ]
    if not compatible:
        return []
    in_mbids, in_tidal_seen = _candidate_id_sets(incoming)
    in_tidal_aliases = _tidal_aliases(in_tidal_seen)
    exact = []
    for index in compatible:
        base_mbids, base_tidal_seen = _candidate_id_sets(existing[index])
        base_tidal_aliases = _tidal_aliases(base_tidal_seen)
        if (in_mbids & base_mbids) or (in_tidal_aliases & base_tidal_aliases):
            exact.append(index)
    if exact:
        return exact
    incoming_names = _candidate_names(incoming)
    if not incoming_names:
        return []
    name_matches = [
        index
        for index in compatible
        if incoming_names & _candidate_names(existing[index])
    ]
    if not in_mbids and not in_tidal_seen:
        idless = [
            index
            for index in name_matches
            if not candidate_has_ids(existing[index])
        ]
        if idless:
            return [idless[0]]
        if len(name_matches) == 1:
            return name_matches
        return []
    if len(name_matches) == 1:
        return name_matches
    return []


def absorb_candidate(target: Candidate, other: Candidate) -> Candidate:
    """Merge another candidate's contributions, sources and aliases into target."""
    if target is other or not candidate_aliases_compatible(target, other):
        return target
    target_mbids, target_tidal_seen = _candidate_id_sets(target)
    other_mbids, other_tidal_seen = _candidate_id_sets(other)

    target.contributions.extend(other.contributions)
    target.sources |= other.sources
    target.mbids |= target_mbids | other_mbids
    target.tidal_ids_seen |= target_tidal_seen | other_tidal_seen
    target.names |= other.names
    if other.mbid and not target.mbid:
        target.mbid = other.mbid
    if not (target.name or "").strip() and other.name:
        target.name = other.name
    add_candidate_identity(target, other.mbid, other.tidal_id, other.name)
    return target


def remerge(candidates: list[Candidate]) -> list[Candidate]:
    """Coalesce candidates whose alias sets collide and dedupe by final key."""
    ordered = [
        candidate for candidate in candidates if candidate_has_ids(candidate)
    ] + [
        candidate for candidate in candidates if not candidate_has_ids(candidate)
    ]
    merged: list[Candidate] = []
    for candidate in ordered:
        matches = candidate_match_indices(merged, candidate)
        if not matches:
            merged.append(candidate)
            continue
        first = matches[0]
        base = merged[first]
        if not candidate_aliases_compatible(base, candidate):
            merged.append(candidate)
            continue
        absorb_candidate(base, candidate)
        for index in sorted(matches[1:], reverse=True):
            other = merged[index]
            if candidate_aliases_compatible(base, other):
                absorb_candidate(base, other)
                merged.pop(index)

    by_key: dict[str, Candidate] = {}
    for candidate in merged:
        add_candidate_identity(candidate, candidate.mbid, candidate.tidal_id, candidate.name)
        existing = by_key.get(candidate.key)
        if existing is None:
            by_key[candidate.key] = candidate
        elif candidate_aliases_compatible(existing, candidate):
            absorb_candidate(existing, candidate)
    return list(by_key.values())


def _seed_identities(
    seeds: list[SeedArtist],
) -> tuple[set[str], set[str], set[str], set[str]]:
    mbids: set[str] = set()
    tidal_ids: set[str] = set()
    names: set[str] = set()
    keys: set[str] = set()
    for seed in seeds:
        key_mbid, key_tidal, key_name = _key_identity(seed.key)
        mbid = _clean_id(seed.mbid) or key_mbid
        tidal_id = _clean_id(seed.tidal_id) or key_tidal
        name = seed.name or key_name or ""
        if mbid:
            mbids.add(mbid)
            keys.add(f"mbid:{mbid}")
        if tidal_id:
            tidal_ids.add(tidal_id)
            keys.add(f"tidal:{tidal_id}")
        normalized = normalize_text(name)
        if normalized:
            names.add(normalized)
            keys.add(f"name:{normalized}")
        keys.add(seed.key)
    return mbids, tidal_ids, names, keys


def _is_seed(
    candidate: Candidate,
    seed_mbids: set[str],
    seed_tidal_ids: set[str],
    seed_names: set[str],
    seed_keys: set[str],
) -> bool:
    if candidate.key in seed_keys:
        return True
    if candidate.mbids & seed_mbids:
        return True
    if candidate.tidal_ids & seed_tidal_ids:
        return True
    if candidate.names & seed_names:
        return True
    normalized = normalize_text(candidate.name) if candidate.name else ""
    return bool(normalized) and normalized in seed_names


def merge(
    results: list[tuple[SeedArtist, list[SimilarArtist]]],
    seeds: list[SeedArtist] | None = None,
) -> dict[str, Candidate]:
    """Merge similar-artist results and drop seed artists by any identity."""
    all_seeds = list(seeds) if seeds is not None else [seed for seed, _ in results]
    seed_mbids, seed_tidal_ids, seed_names, seed_keys = _seed_identities(all_seeds)

    candidates: list[Candidate] = []
    for seed, similars in results:
        for similar in similars:
            mbid = _clean_id(similar.mbid)
            tidal_id = _clean_id(similar.tidal_id)
            candidates.append(
                Candidate(
                    key=artist_key(mbid, tidal_id, similar.name),
                    name=similar.name,
                    mbid=mbid,
                    tidal_id=tidal_id,
                    contributions=[
                        (seed, similar.source, similar.similarity)
                    ],
                    sources={similar.source},
                )
            )

    merged: dict[str, Candidate] = {}
    for candidate in remerge(candidates):
        if _is_seed(
            candidate, seed_mbids, seed_tidal_ids, seed_names, seed_keys
        ):
            continue
        existing = merged.get(candidate.key)
        if existing is None:
            merged[candidate.key] = candidate
        elif candidate_aliases_compatible(existing, candidate):
            absorb_candidate(existing, candidate)
    return merged


def score(
    c: Candidate,
    cfg: DiscoverySettings,
    listeners: int | None,
) -> tuple[int, float]:
    """Return (0-100 score, raw discounted score) for a candidate."""
    raw = 0.0
    for seed, source, similarity in c.contributions:
        raw += seed.weight * similarity * cfg.source_weights.get(source, 0.0)

    agreement = 1.0 + cfg.agreement_boost * max(0, len(c.sources) - 1)
    damping = 1.0
    if listeners is not None and listeners > 0:
        damping = 1.0 / (
            1.0
            + cfg.popularity_damping
            * max(0.0, math.log10(listeners / cfg.popularity_pivot))
        )

    raw_final = raw * agreement * damping
    bounded = int(round(100 * (1 - math.exp(-raw_final))))
    return max(0, min(100, bounded)), raw_final


def explain(c: Candidate, household: bool = False) -> str:
    """Explain a pick from its top two contributing seeds (DIS-05)."""
    totals: dict[str, float] = {}
    seeds: dict[str, SeedArtist] = {}
    order: list[str] = []
    for seed, _source, similarity in c.contributions:
        if seed.key not in totals:
            totals[seed.key] = 0.0
            seeds[seed.key] = seed
            order.append(seed.key)
        totals[seed.key] += seed.weight * similarity
    if not order:
        return ""

    ranked = sorted(order, key=lambda key: (-totals[key], -seeds[key].plays))
    top = seeds[ranked[0]]
    second = seeds[ranked[1]] if len(ranked) > 1 else None

    if top.favorite and top.plays == 0:
        base = f"Because {top.name} is in your TIDAL favorites"
        if second is None:
            return base
        if second.favorite and second.plays == 0:
            return f"{base} and {second.name} is in your TIDAL favorites"
        return f"{base} and you played {second.name}"

    prefix = "Because the household played " if household else "Because you played "
    first = f"{top.name} ({top.plays} plays)"
    if second is None:
        return f"{prefix}{first}"
    return f"{prefix}{first} and {second.name}"


def excluded(c: Candidate, keys: set[str], names: set[str]) -> bool:
    """Return True when any candidate alias is in the exclusion key or name sets."""
    if c.key in keys:
        return True
    for mbid in c.mbids:
        if f"mbid:{mbid}" in keys:
            return True
    for tidal_id in c.tidal_ids:
        if f"tidal:{tidal_id}" in keys:
            return True
    candidate_names = set(c.names)
    normalized = normalize_text(c.name) if c.name else ""
    if normalized:
        candidate_names.add(normalized)
    for name in candidate_names:
        if name in names or f"name:{name}" in keys:
            return True
    return False


__all__ = [
    "Candidate",
    "Contribution",
    "FavoriteRow",
    "WeightedRow",
    "absorb_candidate",
    "add_candidate_identity",
    "artist_key",
    "blend_household",
    "build_seeds",
    "candidate_aliases_compatible",
    "candidate_has_ids",
    "candidate_match_indices",
    "candidates_match",
    "decay",
    "excluded",
    "explain",
    "merge",
    "remerge",
    "score",
]
