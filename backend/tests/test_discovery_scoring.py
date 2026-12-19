"""Pure discovery scoring, seeding, merging and explanation tests (QA-01, DIS-01..05)."""

from __future__ import annotations

import math
from datetime import timedelta

import pytest

from musicbuddy.core.settings_store import DiscoverySettings
from musicbuddy.discovery.fake import FakeEnricher, FakeFavorites, FakeSimilarSource
from musicbuddy.discovery.scoring import (
    Candidate,
    artist_key,
    blend_household,
    build_seeds,
    decay,
    excluded,
    explain,
    merge,
    score,
)
from musicbuddy.discovery.sources import (
    ArtistInfo,
    SeedArtist,
    SimilarArtist,
)


def make_seed(
    key: str = "mbid:seed-a",
    name: str = "Seed A",
    mbid: str | None = "seed-a",
    tidal_id: str | None = None,
    weight: float = 1.0,
    plays: int = 10,
    favorite: bool = False,
) -> SeedArtist:
    return SeedArtist(
        key=key,
        name=name,
        mbid=mbid,
        tidal_id=tidal_id,
        weight=weight,
        plays=plays,
        favorite=favorite,
    )


def make_candidate(
    contributions: list[tuple[SeedArtist, str, float]] | None = None,
    sources: set[str] | None = None,
    *,
    key: str = "mbid:cand",
    name: str = "Candidate",
) -> Candidate:
    contributions = contributions if contributions is not None else []
    return Candidate(
        key=key,
        name=name,
        mbid=key.removeprefix("mbid:") if key.startswith("mbid:") else None,
        tidal_id=None,
        contributions=contributions,
        sources=sources if sources is not None else {source for _, source, _ in contributions},
    )


def test_decay_half_life_math() -> None:
    assert decay(timedelta(0), 30) == pytest.approx(1.0)
    assert decay(timedelta(days=30), 30) == pytest.approx(0.5)
    assert decay(timedelta(days=60), 30) == pytest.approx(0.25)
    assert decay(timedelta(days=15), 30) == pytest.approx(0.5**0.5)
    assert decay(timedelta(days=7), 14) == pytest.approx(0.5**0.5)


def test_artist_key_precedence_and_normalization() -> None:
    assert artist_key("mbid-1", "tidal-1", "Artist") == "mbid:mbid-1"
    assert artist_key("  mbid-1 ", "tidal-1", "Artist") == "mbid:mbid-1"
    assert artist_key(None, "tidal-1", "Artist") == "tidal:tidal-1"
    assert artist_key("", "", "  The   Band! ") == "name:the band"
    assert artist_key(None, None, "Artist (feat. Guest)") == "name:artist"


def test_build_seeds_normalizes_top_and_merges_favorites() -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("mbid:a", "A", "a", None, 4.0, 40),
        ("mbid:b", "B", "b", None, 2.0, 20),
    ]
    favorites = [("C", "c", None), ("A", "a", None)]

    seeds = build_seeds(weighted, favorites, cfg)
    by_key = {seed.key: seed for seed in seeds}

    assert by_key["mbid:a"].weight == pytest.approx(1.0)
    assert by_key["mbid:a"].plays == 40
    assert by_key["mbid:a"].favorite is True
    assert by_key["mbid:b"].weight == pytest.approx(0.5)
    assert by_key["mbid:b"].favorite is False
    assert by_key["mbid:c"].weight == pytest.approx(cfg.favorite_weight)
    assert by_key["mbid:c"].plays == 0
    assert by_key["mbid:c"].favorite is True
    assert seeds[0].key == "mbid:a"


def test_build_seeds_favorite_keeps_larger_weight_and_respects_max() -> None:
    cfg = DiscoverySettings(favorite_weight=0.8, max_seeds=2)
    weighted = [
        ("mbid:a", "A", "a", None, 10.0, 10),
        ("mbid:b", "B", "b", None, 5.0, 5),
    ]
    favorites = [("B", "b", None)]

    seeds = build_seeds(weighted, favorites, cfg)
    assert len(seeds) == 2
    by_key = {seed.key: seed for seed in seeds}
    assert by_key["mbid:a"].weight == pytest.approx(1.0)
    assert by_key["mbid:b"].weight == pytest.approx(0.8)
    assert by_key["mbid:b"].favorite is True


def test_build_seeds_favorite_by_name_key() -> None:
    cfg = DiscoverySettings()
    favorites = [("The Band!", None, None)]
    seeds = build_seeds([], favorites, cfg)
    assert len(seeds) == 1
    seed = seeds[0]
    assert seed.key == "name:the band"
    assert seed.name == "The Band!"
    assert seed.favorite is True
    assert seed.weight == pytest.approx(cfg.favorite_weight)
    assert seed.plays == 0


def test_blend_household_weights_people_equally_and_sums_plays() -> None:
    u1 = [make_seed("mbid:a", "A", "a", weight=1.0, plays=10)]
    u2 = [
        make_seed("mbid:b", "B", "b", weight=1.0, plays=5),
        make_seed("mbid:a", "A", "a", weight=0.5, plays=3),
    ]

    blended = blend_household({1: u1, 2: u2})
    by_key = {seed.key: seed for seed in blended}

    assert by_key["mbid:a"].weight == pytest.approx(1.0)
    assert by_key["mbid:a"].plays == 13
    assert by_key["mbid:b"].weight == pytest.approx(0.5)
    assert by_key["mbid:b"].plays == 5
    assert blended[0].key == "mbid:a"


def test_build_seeds_reconciles_favorite_and_listened_aliases() -> None:
    cfg = DiscoverySettings(favorite_weight=0.8)
    weighted = [
        ("mbid:a", "The Band", "a", "t-a", 1.0, 3),
        ("mbid:b", "Other", "b", None, 4.0, 10),
    ]
    favorites = [("The Band!", None, None)]

    seeds = build_seeds(weighted, favorites, cfg)
    by_key = {seed.key: seed for seed in seeds}

    assert set(by_key) == {"mbid:a", "mbid:b"}
    merged = by_key["mbid:a"]
    assert merged.weight == pytest.approx(0.8)
    assert merged.plays == 3
    assert merged.favorite is True
    assert merged.tidal_id == "t-a"
    assert by_key["mbid:b"].weight == pytest.approx(1.0)
    assert len(seeds) == 2


def test_build_seeds_favorite_matches_listened_by_tidal_id() -> None:
    cfg = DiscoverySettings()
    weighted = [("mbid:a", "The Band", "a", "t-a", 2.0, 7)]
    favorites = [("Different Spelling", "other-mbid", "t-a")]

    seeds = build_seeds(weighted, favorites, cfg)

    assert len(seeds) == 1
    assert seeds[0].key == "mbid:a"
    assert seeds[0].plays == 7
    assert seeds[0].favorite is True
    assert seeds[0].weight == pytest.approx(1.0)


def test_blend_household_unequal_seed_counts_and_mixed_identities() -> None:
    u1 = [make_seed("mbid:x", "The Band", "x", weight=1.0, plays=10)]
    u2 = [
        make_seed(
            "tidal:t-x",
            "The Band!",
            None,
            tidal_id="t-x",
            weight=0.6,
            plays=4,
            favorite=True,
        ),
        make_seed("mbid:c", "C", "c", weight=0.2, plays=2),
        make_seed("mbid:d", "D", "d", weight=0.2, plays=1),
    ]

    blended = blend_household({1: u1, 2: u2})
    by_key = {seed.key: seed for seed in blended}

    assert set(by_key) == {"mbid:x", "mbid:c", "mbid:d"}
    assert by_key["mbid:x"].weight == pytest.approx(1.0)
    assert by_key["mbid:x"].plays == 14
    assert by_key["mbid:x"].favorite is True
    assert by_key["mbid:c"].weight == pytest.approx(0.125)
    assert by_key["mbid:d"].weight == pytest.approx(0.125)


def test_build_seeds_keeps_same_name_conflicting_mbids_separate() -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("mbid:a", "Same Name", "a", None, 4.0, 4),
        ("mbid:b", "Same Name", "b", None, 2.0, 2),
    ]

    seeds = build_seeds(weighted, [], cfg)
    by_key = {seed.key: seed for seed in seeds}

    assert set(by_key) == {"mbid:a", "mbid:b"}
    assert by_key["mbid:a"].weight == pytest.approx(1.0)
    assert by_key["mbid:a"].plays == 4
    assert by_key["mbid:b"].weight == pytest.approx(0.5)
    assert by_key["mbid:b"].plays == 2


def test_build_seeds_keeps_same_name_conflicting_tidal_ids_separate() -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("name:same name", "Same Name", None, "t-1", 4.0, 4),
        ("name:same name", "Same Name", None, "t-2", 2.0, 2),
    ]

    seeds = build_seeds(weighted, [], cfg)

    assert {seed.key for seed in seeds} == {"tidal:t-1", "tidal:t-2"}
    by_key = {seed.key: seed for seed in seeds}
    assert by_key["tidal:t-1"].plays == 4
    assert by_key["tidal:t-2"].plays == 2


def test_blend_household_keeps_same_name_conflicting_mbids_separate() -> None:
    u1 = [make_seed("mbid:a", "Same Name", "a", weight=1.0, plays=5)]
    u2 = [
        make_seed("mbid:b", "Same Name", "b", weight=0.6, plays=2),
        make_seed("mbid:c", "Other", "c", weight=0.2, plays=1),
    ]

    blended = blend_household({1: u1, 2: u2})
    by_key = {seed.key: seed for seed in blended}

    assert set(by_key) == {"mbid:a", "mbid:b", "mbid:c"}
    assert by_key["mbid:a"].weight == pytest.approx(1.0)
    assert by_key["mbid:a"].plays == 5
    assert by_key["mbid:b"].weight == pytest.approx(0.75)
    assert by_key["mbid:b"].plays == 2
    assert by_key["mbid:c"].weight == pytest.approx(0.25)


def test_merge_merges_by_mbid_and_tracks_sources() -> None:
    seed_a = make_seed("mbid:seed-a", "Seed A", "seed-a")
    seed_b = make_seed("mbid:seed-b", "Seed B", "seed-b", weight=0.8, plays=5)

    shared_with_mbid = SimilarArtist("Shared", "mbid-shared", "tidal-shared", 0.8, "listenbrainz")
    shared_without_mbid = SimilarArtist("Shared", None, "tidal-shared", 0.6, "lastfm")
    shared_other_seed = SimilarArtist("Shared", "mbid-shared", None, 0.7, "tidal")

    result = merge(
        [
            (seed_a, [shared_with_mbid, shared_without_mbid]),
            (seed_b, [shared_other_seed]),
        ]
    )

    assert list(result) == ["mbid:mbid-shared"]
    candidate = result["mbid:mbid-shared"]
    assert candidate.key == "mbid:mbid-shared"
    assert candidate.name == "Shared"
    assert candidate.mbid == "mbid-shared"
    assert candidate.tidal_id == "tidal-shared"
    assert len(candidate.contributions) == 3
    assert candidate.sources == {"listenbrainz", "lastfm", "tidal"}


def test_merge_upgrades_name_candidate_to_mbid() -> None:
    seed = make_seed()
    name_only = SimilarArtist("The Other!", None, None, 0.5, "lastfm")
    has_mbid = SimilarArtist("the other", "mbid-other", None, 0.4, "listenbrainz")

    result = merge([(seed, [name_only]), (seed, [has_mbid])])

    assert list(result) == ["mbid:mbid-other"]
    candidate = result["mbid:mbid-other"]
    assert candidate.mbid == "mbid-other"
    assert len(candidate.contributions) == 2
    assert candidate.sources == {"lastfm", "listenbrainz"}


def test_merge_by_tidal_id_then_normalized_name() -> None:
    seed = make_seed()
    t1 = SimilarArtist("Tidal Same", None, "t-1", 0.5, "lastfm")
    t2 = SimilarArtist("Tidal Same", None, "t-1", 0.4, "tidal")
    n1 = SimilarArtist("Name Only", None, None, 0.4, "lastfm")
    n2 = SimilarArtist("name-only", None, None, 0.3, "tidal")

    result = merge([(seed, [t1, t2, n1, n2])])

    assert set(result) == {"tidal:t-1", "name:name only"}
    assert len(result["tidal:t-1"].contributions) == 2
    assert result["tidal:t-1"].tidal_id == "t-1"
    assert len(result["name:name only"].contributions) == 2
    assert result["name:name only"].name == "Name Only"


def test_merge_keeps_different_mbids_separate() -> None:
    seed = make_seed()
    one = SimilarArtist("Same Name", "mbid-one", None, 0.5, "lastfm")
    two = SimilarArtist("Same Name", "mbid-two", None, 0.5, "lastfm")

    result = merge([(seed, [one, two])])

    assert set(result) == {"mbid:mbid-one", "mbid:mbid-two"}


def test_merge_keeps_same_name_conflicting_ids_separate() -> None:
    seed = make_seed()
    mbid_one = SimilarArtist("Same Name", "mbid-one", None, 0.5, "lastfm")
    mbid_two = SimilarArtist("Same Name", "mbid-two", None, 0.5, "lastfm")
    tidal_one = SimilarArtist("Same Tidal", None, "t-1", 0.5, "lastfm")
    tidal_two = SimilarArtist("Same Tidal", None, "t-2", 0.5, "lastfm")

    result = merge([(seed, [mbid_one, mbid_two, tidal_one, tidal_two])])

    assert set(result) == {
        "mbid:mbid-one",
        "mbid:mbid-two",
        "tidal:t-1",
        "tidal:t-2",
    }


def test_merge_excludes_seeds_by_key_and_normalized_name() -> None:
    seed = make_seed("mbid:seed-a", "Seed A", "seed-a")
    self_by_key = SimilarArtist("Seed A", "seed-a", None, 0.9, "listenbrainz")
    self_by_name = SimilarArtist("seed a!", None, None, 0.9, "lastfm")
    other = SimilarArtist("Other", "mbid-other", None, 0.5, "lastfm")

    result = merge([(seed, [self_by_key, self_by_name, other])])

    assert list(result) == ["mbid:mbid-other"]


def test_score_formula_and_agreement_boost() -> None:
    cfg = DiscoverySettings(
        source_weights={"listenbrainz": 1.0, "lastfm": 1.0, "tidal": 1.0},
        agreement_boost=0.5,
    )
    seed = make_seed(weight=0.8)
    single = make_candidate([(seed, "listenbrainz", 0.5)])
    score_one, raw_one = score(single, cfg, None)
    assert raw_one == pytest.approx(0.8 * 0.5)
    expected_one = round(100 * (1 - math.exp(-raw_one)))
    assert score_one == expected_one

    double = make_candidate(
        [(seed, "listenbrainz", 0.5), (seed, "lastfm", 0.5)],
        sources={"listenbrainz", "lastfm"},
    )
    score_two, raw_two = score(double, cfg, None)
    assert raw_two == pytest.approx(0.8 * 0.5 * 2 * (1 + 0.5 * (2 - 1)))
    assert score_two > score_one

    no_boost_cfg = DiscoverySettings(
        source_weights={"listenbrainz": 1.0, "lastfm": 1.0, "tidal": 1.0},
        agreement_boost=0.0,
    )
    _, raw_no_boost = score(double, no_boost_cfg, None)
    assert raw_no_boost == pytest.approx(0.8 * 0.5 * 2)
    assert raw_two > raw_no_boost


def test_score_monotonicity_and_source_weight() -> None:
    cfg = DiscoverySettings()
    seed = make_seed(weight=1.0)
    low = make_candidate([(seed, "listenbrainz", 0.2)])
    high = make_candidate([(seed, "listenbrainz", 0.9)])
    score_low, raw_low = score(low, cfg, None)
    score_high, raw_high = score(high, cfg, None)
    assert raw_high > raw_low
    assert score_high > score_low

    lower_source = make_candidate([(seed, "tidal", 0.5)])
    higher_source = make_candidate([(seed, "listenbrainz", 0.5)])
    assert score(higher_source, cfg, None)[1] > score(lower_source, cfg, None)[1]


def test_score_popularity_damping() -> None:
    cfg = DiscoverySettings(
        source_weights={"listenbrainz": 1.0, "lastfm": 1.0, "tidal": 1.0},
        popularity_damping=0.3,
        popularity_pivot=100_000,
    )
    seed = make_seed(weight=1.0)
    candidate = make_candidate([(seed, "listenbrainz", 1.0)])

    _, raw_unknown = score(candidate, cfg, None)
    _, raw_below_pivot = score(candidate, cfg, 10_000)
    assert raw_unknown == pytest.approx(1.0)
    assert raw_below_pivot == pytest.approx(1.0)

    _, raw_popular = score(candidate, cfg, 1_000_000)
    expected = 1.0 / (1 + 0.3 * math.log10(10))
    assert raw_popular == pytest.approx(expected)
    assert raw_popular < raw_unknown


def test_score_is_bounded_zero_to_hundred() -> None:
    cfg = DiscoverySettings(agreement_boost=0.25)
    seed = make_seed(weight=1.0)
    zero = make_candidate([(seed, "listenbrainz", 0.0)])
    assert score(zero, cfg, None) == (0, 0.0)

    huge = make_candidate(
        [(seed, "listenbrainz", 1.0), (seed, "lastfm", 1.0), (seed, "tidal", 1.0)],
        sources={"listenbrainz", "lastfm", "tidal"},
    )
    score_value, raw_value = score(huge, cfg, None)
    assert raw_value > 0
    assert 0 <= score_value <= 100


def test_explain_one_and_two_seeds() -> None:
    seed_a = make_seed("mbid:a", "Artist A", "a", plays=42)
    seed_b = make_seed("mbid:b", "Artist B", "b", plays=7)

    one = make_candidate([(seed_a, "listenbrainz", 0.8)])
    assert explain(one) == "Because you played Artist A (42 plays)"

    two = make_candidate(
        [(seed_a, "listenbrainz", 0.8), (seed_b, "lastfm", 0.5)],
        sources={"listenbrainz", "lastfm"},
    )
    assert explain(two) == "Because you played Artist A (42 plays) and Artist B"


def test_explain_orders_two_seeds_by_contribution() -> None:
    seed_a = make_seed("mbid:a", "Artist A", "a", plays=42)
    seed_b = make_seed("mbid:b", "Artist B", "b", plays=7)
    candidate = make_candidate(
        [(seed_a, "listenbrainz", 0.2), (seed_b, "lastfm", 0.9)],
        sources={"listenbrainz", "lastfm"},
    )
    assert explain(candidate) == "Because you played Artist B (7 plays) and Artist A"


def test_explain_favorite_and_household() -> None:
    favorite = make_seed(
        "mbid:fav", "Favorite Artist", "fav", weight=0.5, plays=0, favorite=True
    )
    favorite_candidate = make_candidate([(favorite, "listenbrainz", 0.7)])
    assert explain(favorite_candidate) == "Because Favorite Artist is in your TIDAL favorites"

    household_a = make_seed("mbid:a", "Artist A", "a", plays=120)
    household_b = make_seed("mbid:b", "Artist B", "b", plays=15)
    household_candidate = make_candidate(
        [(household_a, "listenbrainz", 0.9), (household_b, "lastfm", 0.4)],
        sources={"listenbrainz", "lastfm"},
    )
    assert (
        explain(household_candidate, household=True)
        == "Because the household played Artist A (120 plays) and Artist B"
    )


def test_excluded_matches_keys_and_normalized_names() -> None:
    candidate = Candidate(
        key="mbid:cand",
        name="The Band!",
        mbid="cand",
        tidal_id=None,
        contributions=[],
        sources=set(),
    )
    assert excluded(candidate, {"mbid:cand"}, set()) is True
    assert excluded(candidate, set(), {"the band"}) is True
    assert excluded(candidate, {"mbid:other"}, {"other band"}) is False


def test_fake_sources_are_deterministic() -> None:
    seed = make_seed("mbid:seed-a", "Seed A", "seed-a")
    similar = [
        SimilarArtist("One", "mbid-one", None, 0.8, "listenbrainz"),
        SimilarArtist("Two", "mbid-two", None, 0.5, "listenbrainz"),
    ]
    source = FakeSimilarSource("listenbrainz", {"mbid:seed-a": similar})
    assert source.name == "listenbrainz"
    assert source.similar(seed, limit=1) == [similar[0]]
    assert source.similar(seed) == similar
    assert source.similar(seed) == similar
    assert source.similar(make_seed("mbid:missing", "Missing", "missing")) == []

    info = ArtistInfo(
        name="Seed A",
        mbid="seed-a",
        tidal_id="tidal-a",
        image="https://img.test/a.jpg",
        genres=["rock"],
        top_tracks=[{"title": "Song", "tidal_id": "t1", "url": "https://tidal.test/t1"}],
        listeners=1000,
        tidal_url="https://tidal.test/artist/a",
    )
    enricher = FakeEnricher({"seed-a": info})
    assert enricher.enrich("Seed A", "seed-a", None) == info
    assert enricher.enrich("Unknown", None, None) is None

    favorites = FakeFavorites({7: [("Fav", "mbid-fav", None)]})
    assert favorites.favorites(7) == [("Fav", "mbid-fav", None)]
    assert favorites.favorites(8) == []


def test_build_seeds_keeps_idless_same_name_separate_with_conflicting_ids() -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("name:low", "Low", None, None, 1.0, 1),
        ("mbid:a", "Low", "a", None, 3.0, 3),
        ("mbid:b", "Low", "b", None, 2.0, 2),
    ]

    seeds = build_seeds(weighted, [], cfg)
    by_key = {seed.key: seed for seed in seeds}

    assert set(by_key) == {"mbid:a", "mbid:b", "name:low"}
    assert by_key["mbid:a"].weight == pytest.approx(1.0)
    assert by_key["mbid:a"].plays == 3
    assert by_key["mbid:b"].weight == pytest.approx(2 / 3)
    assert by_key["mbid:b"].plays == 2
    assert by_key["name:low"].weight == pytest.approx(1 / 3)
    assert by_key["name:low"].plays == 1


def test_build_seeds_keeps_idless_same_name_separate_with_conflicting_tidal_ids() -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("name:low", "Low", None, None, 1.0, 1),
        ("name:low", "Low", None, "t-a", 3.0, 3),
        ("name:low", "Low", None, "t-b", 2.0, 2),
    ]

    seeds = build_seeds(weighted, [], cfg)
    by_key = {seed.key: seed for seed in seeds}

    assert set(by_key) == {"tidal:t-a", "tidal:t-b", "name:low"}
    assert by_key["tidal:t-a"].plays == 3
    assert by_key["tidal:t-b"].plays == 2
    assert by_key["name:low"].plays == 1


def test_merge_keeps_idless_same_name_separate_with_conflicting_mbids() -> None:
    seed = make_seed()
    idless = SimilarArtist("Low", None, None, 0.3, "lastfm")
    mbid_a = SimilarArtist("Low", "mbid-a", None, 0.5, "lastfm")
    mbid_b = SimilarArtist("Low", "mbid-b", None, 0.5, "listenbrainz")

    result = merge([(seed, [idless, mbid_a, mbid_b])])

    assert set(result) == {"mbid:mbid-a", "mbid:mbid-b", "name:low"}
    assert result["mbid:mbid-a"].mbid == "mbid-a"
    assert result["mbid:mbid-b"].mbid == "mbid-b"
    assert result["name:low"].mbid is None


def test_merge_exact_mbid_merges_conflicting_tidal_ids() -> None:
    seed = make_seed()
    t1 = SimilarArtist("Same", "same-mbid", "t-1", 0.5, "lastfm")
    t2 = SimilarArtist("Same", "same-mbid", "t-2", 0.7, "listenbrainz")

    result = merge([(seed, [t1]), (seed, [t2])])

    assert list(result) == ["mbid:same-mbid"]
    candidate = result["mbid:same-mbid"]
    assert candidate.mbid == "same-mbid"
    assert candidate.tidal_id is None
    assert candidate.tidal_ids == set()
    assert len(candidate.contributions) == 2
    assert candidate.sources == {"lastfm", "listenbrainz"}


def test_build_seeds_exact_mbid_drops_conflicting_tidal_ids() -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("mbid:x", "Same", "x", "t-1", 3.0, 3),
        ("mbid:x", "Same", "x", "t-2", 1.0, 1),
    ]

    seeds = build_seeds(weighted, [], cfg)

    assert len(seeds) == 1
    seed = seeds[0]
    assert seed.key == "mbid:x"
    assert seed.mbid == "x"
    assert seed.tidal_id is None
    assert seed.plays == 4
    assert seed.weight == pytest.approx(1.0)


def test_blend_household_exact_mbid_drops_conflicting_tidal_ids() -> None:
    u1 = [
        make_seed(
            "mbid:x", "Same", "x", tidal_id="t-1", weight=1.0, plays=3
        )
    ]
    u2 = [
        make_seed(
            "mbid:x", "Same", "x", tidal_id="t-2", weight=0.5, plays=2
        )
    ]

    blended = blend_household({1: u1, 2: u2})

    assert len(blended) == 1
    assert blended[0].key == "mbid:x"
    assert blended[0].mbid == "x"
    assert blended[0].tidal_id is None
    assert blended[0].plays == 5


@pytest.mark.parametrize(
    "tidal_ids",
    [
        ("t-a", "t-b", "t-a"),
        ("t-a", "t-a", "t-b"),
    ],
)
def test_merge_exact_mbid_observed_tidal_set_disputed(
    tidal_ids: tuple[str, str, str],
) -> None:
    seeds = [
        make_seed(f"mbid:seed-{index}", f"Seed {index}", f"seed-{index}")
        for index in range(1, 4)
    ]
    sources = ("listenbrainz", "lastfm", "tidal")
    entries = [
        (
            seed,
            [
                SimilarArtist(
                    "Same",
                    "same-mbid",
                    tidal_ids[index],
                    0.5 + index * 0.1,
                    sources[index],
                )
            ],
        )
        for index, seed in enumerate(seeds)
    ]

    result = merge(entries)

    assert list(result) == ["mbid:same-mbid"]
    candidate = result["mbid:same-mbid"]
    assert candidate.mbid == "same-mbid"
    assert candidate.tidal_id is None
    assert candidate.tidal_ids_seen == {"t-a", "t-b"}
    assert candidate.tidal_ids == set()
    assert len(candidate.contributions) == 3
    assert candidate.sources == {"listenbrainz", "lastfm", "tidal"}


def test_merge_exact_mbid_observed_tidal_set_single_id_exposes_alias() -> None:
    seed_one = make_seed("mbid:seed-1", "Seed 1", "seed-1")
    seed_two = make_seed("mbid:seed-2", "Seed 2", "seed-2")
    seed_three = make_seed("mbid:seed-3", "Seed 3", "seed-3")
    entries = [
        (
            seed_one,
            [SimilarArtist("Same", "same-mbid", "t-a", 0.5, "listenbrainz")],
        ),
        (
            seed_two,
            [SimilarArtist("Same", "same-mbid", "t-a", 0.6, "lastfm")],
        ),
        (
            seed_three,
            [SimilarArtist("Same", "same-mbid", "t-a", 0.7, "tidal")],
        ),
    ]

    result = merge(entries)

    assert list(result) == ["mbid:same-mbid"]
    candidate = result["mbid:same-mbid"]
    assert candidate.tidal_id == "t-a"
    assert candidate.tidal_ids_seen == {"t-a"}
    assert candidate.tidal_ids == {"t-a"}
    assert len(candidate.contributions) == 3


@pytest.mark.parametrize(
    "tidal_ids",
    [
        ("t-a", "t-b", "t-a"),
        ("t-a", "t-a", "t-b"),
    ],
)
def test_build_seeds_exact_mbid_observed_tidal_set_disputed(
    tidal_ids: tuple[str, str, str],
) -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("mbid:x", "Same", "x", tidal_ids[0], 3.0, 3),
        ("mbid:x", "Same", "x", tidal_ids[1], 1.0, 1),
        ("mbid:x", "Same", "x", tidal_ids[2], 2.0, 2),
    ]

    seeds = build_seeds(weighted, [], cfg)

    assert len(seeds) == 1
    seed = seeds[0]
    assert seed.key == "mbid:x"
    assert seed.mbid == "x"
    assert seed.tidal_id is None
    assert seed.plays == 6
    assert seed.weight == pytest.approx(1.0)


def test_build_seeds_exact_mbid_single_observed_tidal_id_keeps_alias() -> None:
    cfg = DiscoverySettings()
    weighted = [
        ("mbid:x", "Same", "x", "t-a", 1.0, 2),
        ("mbid:x", "Same", "x", "t-a", 1.0, 2),
        ("mbid:x", "Same", "x", "t-a", 1.0, 2),
    ]

    seeds = build_seeds(weighted, [], cfg)

    assert len(seeds) == 1
    seed = seeds[0]
    assert seed.key == "mbid:x"
    assert seed.mbid == "x"
    assert seed.tidal_id == "t-a"
    assert seed.plays == 6


@pytest.mark.parametrize(
    "tidal_ids",
    [
        ("t-a", "t-b", "t-a"),
        ("t-a", "t-a", "t-b"),
    ],
)
def test_blend_household_exact_mbid_observed_tidal_set_disputed(
    tidal_ids: tuple[str, str, str],
) -> None:
    seeds = [
        make_seed(
            "mbid:x",
            "Same",
            "x",
            tidal_id=tidal_ids[index],
            weight=1.0,
            plays=plays,
        )
        for index, plays in enumerate((3, 1, 2))
    ]

    blended = blend_household(
        {1: [seeds[0]], 2: [seeds[1]], 3: [seeds[2]]}
    )

    assert len(blended) == 1
    seed = blended[0]
    assert seed.key == "mbid:x"
    assert seed.mbid == "x"
    assert seed.tidal_id is None
    assert seed.plays == 6
    assert seed.weight == pytest.approx(1.0)


def test_blend_household_exact_mbid_single_observed_tidal_id_keeps_alias() -> None:
    seeds = [
        make_seed(
            "mbid:x",
            "Same",
            "x",
            tidal_id="t-a",
            weight=1.0,
            plays=plays,
        )
        for plays in (3, 1, 2)
    ]

    blended = blend_household(
        {1: [seeds[0]], 2: [seeds[1]], 3: [seeds[2]]}
    )

    assert len(blended) == 1
    seed = blended[0]
    assert seed.key == "mbid:x"
    assert seed.mbid == "x"
    assert seed.tidal_id == "t-a"
    assert seed.plays == 6
    assert seed.weight == pytest.approx(1.0)


def test_blend_household_preserves_observed_tidal_ids_from_built_seeds() -> None:
    cfg = DiscoverySettings()
    member_one = build_seeds(
        [
            ("mbid:x", "Same", "x", "t-a", 3.0, 3),
            ("mbid:x", "Same", "x", "t-b", 1.0, 1),
        ],
        [],
        cfg,
    )
    member_two = build_seeds(
        [("mbid:x", "Same", "x", "t-a", 2.0, 2)],
        [],
        cfg,
    )

    assert len(member_one) == 1
    assert member_one[0].tidal_id is None
    assert member_one[0].tidal_ids_seen == frozenset({"t-a", "t-b"})
    assert len(member_two) == 1
    assert member_two[0].tidal_id == "t-a"
    assert member_two[0].tidal_ids_seen == frozenset({"t-a"})

    blended = blend_household({1: member_one, 2: member_two})

    assert len(blended) == 1
    seed = blended[0]
    assert seed.key == "mbid:x"
    assert seed.mbid == "x"
    assert seed.tidal_id is None
    assert seed.tidal_ids_seen == frozenset({"t-a", "t-b"})
    assert seed.plays == 6
    assert seed.weight == pytest.approx(1.0)

    result = merge(
        [
            (
                seed,
                [SimilarArtist("Other", "other-mbid", "t-a", 0.5, "lastfm")],
            )
        ],
        seeds=[seed],
    )
    assert set(result) == {"mbid:other-mbid"}
