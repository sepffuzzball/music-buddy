from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from musicbuddy.library.quality_rules import (
    TrackRef,
    group_duplicates,
    needs_upgrade,
    pick_keep,
    quality_rank,
    tidal_best_quality,
)


def q(
    *,
    lossless: bool,
    bit_depth: int | None = None,
    sample_rate: int | None = None,
    bitrate: int | None = None,
    fmt: str | None = None,
) -> dict[str, Any]:
    return {
        "format": fmt,
        "lossless": lossless,
        "bit_depth": bit_depth,
        "sample_rate": sample_rate,
        "bitrate": bitrate,
    }


def ref(
    track_id: int,
    *,
    album_id: int = 1,
    isrc: str | None = None,
    mbid: str | None = None,
    disc: int | None = 1,
    position: int | None = 1,
    quality: dict[str, Any] | None = None,
    album_track_count: int = 10,
    created_at: datetime | None = None,
    path: str | None = None,
    compilation: bool = False,
    album_kind: str | None = None,
    artist: str | None = None,
) -> TrackRef:
    return TrackRef(
        id=track_id,
        album_id=album_id,
        isrc=isrc,
        mbid=mbid,
        disc=disc,
        position=position,
        quality=quality or q(lossless=True, bit_depth=16, sample_rate=44100),
        album_track_count=album_track_count,
        created_at=created_at or datetime(2024, 1, 1, tzinfo=UTC),
        path=path or f"artist/album/{track_id}.flac",
        compilation=compilation,
        album_kind=album_kind,
        artist=artist,
    )


class TestQualityRank:
    def test_lossless_beats_any_lossy(self) -> None:
        lossless = q(lossless=True, bit_depth=16, sample_rate=44100)
        lossy = q(lossless=False, sample_rate=48000, bitrate=320000)
        assert quality_rank(lossless) > quality_rank(lossy)

    def test_bit_depth_then_sample_rate_ordering(self) -> None:
        low = q(lossless=True, bit_depth=16, sample_rate=44100)
        deeper = q(lossless=True, bit_depth=24, sample_rate=44100)
        wider = q(lossless=True, bit_depth=16, sample_rate=96000)
        hi_res = q(lossless=True, bit_depth=24, sample_rate=192000)
        assert quality_rank(hi_res) > quality_rank(deeper) > quality_rank(low)
        assert quality_rank(deeper) > quality_rank(wider) > quality_rank(low)

    def test_sample_rate_precedes_bitrate(self) -> None:
        faster = q(lossless=True, bit_depth=16, sample_rate=48000, bitrate=1)
        denser = q(lossless=True, bit_depth=16, sample_rate=44100, bitrate=999999)
        assert quality_rank(faster) > quality_rank(denser)

    def test_lossy_bitrate_breaks_ties(self) -> None:
        high = q(lossless=False, bitrate=320000)
        low = q(lossless=False, bitrate=96000)
        assert quality_rank(high) > quality_rank(low)

    def test_missing_fields_are_zero(self) -> None:
        assert quality_rank({}) == (0, 0, 0, 0)
        assert quality_rank({"lossless": True}) == (1, 0, 0, 0)

    def test_format_infers_lossless_without_flag(self) -> None:
        assert quality_rank({"format": "audio/flac", "bit_depth": 16}) == (1, 16, 0, 0)
        assert quality_rank({"format": "FLAC", "sample_rate": 44100}) == (1, 0, 44100, 0)
        assert quality_rank({"format": "audio/mpeg", "bitrate": 320000}) == (0, 0, 0, 320000)

    def test_explicit_lossless_flag_wins_over_format(self) -> None:
        assert quality_rank({"format": "audio/flac", "lossless": False}) == (0, 0, 0, 0)

    def test_numeric_values_accept_floats_and_strings(self) -> None:
        assert quality_rank(
            {"lossless": False, "bitrate": "192.7", "sample_rate": "44100"}
        ) == (0, 0, 44100, 192)
        assert quality_rank({"bitrate": 128.9, "bit_depth": "16"}) == (0, 16, 0, 128)
        assert quality_rank({"bitrate": "not-a-number", "sample_rate": None}) == (0, 0, 0, 0)
        assert quality_rank({"bitrate": object()}) == (0, 0, 0, 0)


class TestTidalBestQuality:
    def test_maps_hi_res_lossless_tags(self) -> None:
        meta = tidal_best_quality({"quality": "HI_RES_LOSSLESS"})
        assert meta is not None
        assert meta["lossless"] is True
        assert meta["bit_depth"] == 24
        assert meta["sample_rate"] == 192000

    def test_maps_audio_quality_field(self) -> None:
        meta = tidal_best_quality({"audio_quality": "LOSSLESS"})
        assert meta is not None
        assert meta["lossless"] is True
        assert meta["bit_depth"] == 16
        assert meta["sample_rate"] == 44100

    def test_maps_lossy_tags(self) -> None:
        high = tidal_best_quality({"quality": "HIGH"})
        low = tidal_best_quality({"quality": "LOW"})
        assert high is not None and low is not None
        assert high["lossless"] is False
        assert high["bitrate"] == 320000
        assert low["lossless"] is False
        assert low["bitrate"] == 96000
        assert quality_rank(high) > quality_rank(low)

    def test_reads_media_metadata_tags(self) -> None:
        meta = tidal_best_quality(
            {"quality": "HIGH", "media_metadata_tags": ["LOSSLESS", "DOLBY_ATMOS"]}
        )
        assert meta is not None
        assert meta["lossless"] is True
        assert meta["bit_depth"] == 16

    def test_picks_highest_recognized_token(self) -> None:
        meta = tidal_best_quality(
            {"audio_quality": "HIGH", "media_metadata_tags": ["HI_RES_LOSSLESS"]}
        )
        assert meta is not None
        assert meta["bit_depth"] == 24
        assert meta["sample_rate"] == 192000

    def test_alias_tokens_and_case(self) -> None:
        hi_res = tidal_best_quality({"quality": " hires "})
        flac = tidal_best_quality({"quality": "flac"})
        assert hi_res is not None and hi_res["bit_depth"] == 24
        assert flac is not None and flac["lossless"] is True

    def test_unknown_or_empty_returns_none(self) -> None:
        assert tidal_best_quality({}) is None
        assert tidal_best_quality(None) is None
        assert tidal_best_quality({"quality": "UNKNOWN"}) is None
        assert tidal_best_quality({"quality": "   "}) is None
        assert tidal_best_quality({"media_metadata_tags": ["DOLBY_ATMOS"]}) is None


class TestNeedsUpgrade:
    def test_strictly_better_available_is_upgrade(self) -> None:
        local = q(lossless=True, bit_depth=16, sample_rate=44100)
        available = q(lossless=True, bit_depth=24, sample_rate=192000)
        assert needs_upgrade(local, available) is True

    def test_lossy_to_lossless_is_upgrade(self) -> None:
        local = q(lossless=False, bitrate=320000)
        assert needs_upgrade(local, tidal_best_quality({"quality": "LOSSLESS"})) is True

    def test_equal_quality_is_not_upgrade(self) -> None:
        local = q(lossless=True, bit_depth=16, sample_rate=44100)
        available = tidal_best_quality({"quality": "LOSSLESS"})
        assert needs_upgrade(local, available) is False

    def test_better_local_is_not_upgrade(self) -> None:
        local = q(lossless=True, bit_depth=24, sample_rate=192000)
        available = tidal_best_quality({"quality": "LOSSLESS"})
        assert needs_upgrade(local, available) is False

    def test_missing_values_are_not_upgrade(self) -> None:
        assert needs_upgrade(q(lossless=True), None) is False
        assert needs_upgrade(None, q(lossless=True)) is False
        assert needs_upgrade({}, {}) is False

    def test_unknown_available_not_upgrade(self) -> None:
        local = q(lossless=False, bitrate=96000)
        assert needs_upgrade(local, tidal_best_quality({})) is False


class TestGroupDuplicates:
    def test_groups_by_isrc_case_insensitively(self) -> None:
        a = ref(1, album_id=1, isrc="usabc2400001", position=1)
        b = ref(2, album_id=2, isrc=" USABC2400001 ", position=1)
        groups = group_duplicates([a, b])
        assert groups == [[a, b]]

    def test_groups_by_recording_mbid(self) -> None:
        mbid = "11111111-1111-4111-8111-111111111111"
        a = ref(1, album_id=1, mbid=mbid.upper(), position=1)
        b = ref(2, album_id=2, mbid=mbid, position=1)
        groups = group_duplicates([a, b])
        assert groups == [[a, b]]

    def test_union_find_connects_isrc_and_mbid_transitively(self) -> None:
        mbid_bc = "22222222-2222-4222-8222-222222222222"
        a = ref(1, album_id=1, isrc="ISRC-A", position=1)
        b = ref(2, album_id=2, isrc="ISRC-A", mbid=mbid_bc, position=1)
        c = ref(3, album_id=3, mbid=mbid_bc, position=1)
        d = ref(4, album_id=4, isrc="ISRC-D", position=1)
        groups = group_duplicates([c, d, b, a])
        assert groups == [[a, b, c]]
        assert [track.id for track in groups[0]] == [1, 2, 3]

    def test_singletons_and_unidentified_tracks_excluded(self) -> None:
        a = ref(1, album_id=1, isrc=None, mbid=None)
        b = ref(2, album_id=2, isrc="ISRC-B")
        c = ref(3, album_id=3, isrc="ISRC-C")
        assert group_duplicates([a, b, c]) == []

    def test_never_groups_two_tracks_same_album_disc_position(self) -> None:
        a = ref(1, album_id=1, disc=1, position=3, isrc="ISRC-X")
        b = ref(2, album_id=1, disc=1, position=3, isrc="ISRC-X")
        assert group_duplicates([a, b]) == []

    def test_same_album_different_position_still_groups(self) -> None:
        a = ref(1, album_id=1, disc=1, position=3, isrc="ISRC-X")
        b = ref(2, album_id=1, disc=1, position=4, isrc="ISRC-X")
        assert group_duplicates([a, b]) == [[a, b]]

    def test_different_album_same_disc_position_groups(self) -> None:
        a = ref(1, album_id=1, disc=1, position=3, isrc="ISRC-X")
        b = ref(2, album_id=2, disc=1, position=3, isrc="ISRC-X")
        assert group_duplicates([a, b]) == [[a, b]]

    def test_same_album_guard_blocks_transitive_merge(self) -> None:
        a = ref(1, album_id=1, disc=1, position=1, isrc="ISRC-X")
        b = ref(2, album_id=1, disc=1, position=1, mbid="MBID-B")
        c = ref(3, album_id=2, disc=1, position=1, isrc="ISRC-X", mbid="MBID-B")
        groups = group_duplicates([a, b, c])
        for group in groups:
            slots = {(track.album_id, track.disc, track.position) for track in group}
            assert len(slots) == len(group)
        assert groups == [[a, c]]

    def test_multiple_independent_groups_sorted(self) -> None:
        a1 = ref(10, album_id=1, isrc="ISRC-A", position=1)
        a2 = ref(11, album_id=2, isrc="ISRC-A", position=1)
        b1 = ref(20, album_id=3, isrc="ISRC-B", position=1)
        b2 = ref(21, album_id=4, isrc="ISRC-B", position=1)
        groups = group_duplicates([b1, a2, b2, a1])
        assert groups == [[a1, a2], [b1, b2]]

    def test_union_merges_components_regardless_of_root_order(self) -> None:
        first = ref(1, album_id=1, isrc="ISRC-A", position=1)
        second = ref(2, album_id=2, isrc="ISRC-B", mbid="MBID-B", position=1)
        bridge = ref(3, album_id=3, isrc="ISRC-A", mbid="MBID-B", position=1)
        groups = group_duplicates([first, second, bridge])
        assert groups == [[first, second, bridge]]

    def test_isrc_never_joins_tracks_with_different_mbids(self) -> None:
        a = ref(1, album_id=1, isrc="ISRC-I", mbid="MBID-1", position=1)
        b = ref(2, album_id=2, isrc="ISRC-I", mbid="MBID-2", position=1)
        assert group_duplicates([a, b]) == []

    def test_isrc_never_joins_mbid_groups_transitively(self) -> None:
        # Pairwise the middle track (no MBID) could bridge the two groups,
        # but the group-level MBID sets M1 and M2 differ, so they stay apart.
        a = ref(1, album_id=1, isrc="ISRC-I", mbid="MBID-1", position=1)
        b = ref(2, album_id=2, isrc="ISRC-I", position=1)
        c = ref(3, album_id=3, isrc="ISRC-I", mbid="MBID-2", position=1)
        groups = group_duplicates([a, b, c])
        assert groups == [[a, b]]

    def test_mixed_mbids_can_still_group_same_mbid_copies(self) -> None:
        m1 = "MBID-1"
        a = ref(1, album_id=1, isrc="ISRC-I", mbid=m1, position=1)
        b = ref(2, album_id=2, isrc="ISRC-I", position=1)
        c = ref(3, album_id=3, isrc="ISRC-J", mbid=m1, position=1)
        groups = group_duplicates([a, b, c])
        assert groups == [[a, b, c]]


class TestGroupAmbiguity:
    def test_same_mbid_is_not_ambiguous(self) -> None:
        mbid = "MBID-SAME"
        a = ref(1, album_id=1, isrc="ISRC-A", mbid=mbid)
        b = ref(2, album_id=2, isrc="ISRC-A", mbid=mbid)
        groups = group_duplicates([a, b])
        assert len(groups) == 1
        assert groups[0].ambiguous is False

    def test_isrc_only_with_missing_mbids_is_ambiguous(self) -> None:
        a = ref(1, album_id=1, isrc="ISRC-A")
        b = ref(2, album_id=2, isrc="ISRC-A")
        groups = group_duplicates([a, b])
        assert len(groups) == 1
        assert groups[0].ambiguous is True

    def test_mixed_present_and_missing_mbids_is_ambiguous(self) -> None:
        a = ref(1, album_id=1, isrc="ISRC-A", mbid="MBID-1")
        b = ref(2, album_id=2, isrc="ISRC-A")
        groups = group_duplicates([a, b])
        assert len(groups) == 1
        assert groups[0].ambiguous is True

    def test_compilation_album_is_ambiguous(self) -> None:
        mbid = "MBID-1"
        a = ref(
            1,
            album_id=1,
            isrc="ISRC-A",
            mbid=mbid,
            album_kind="compilation",
        )
        b = ref(2, album_id=2, isrc="ISRC-A", mbid=mbid)
        groups = group_duplicates([a, b])
        assert len(groups) == 1
        assert groups[0].ambiguous is True

    def test_various_artists_album_is_ambiguous(self) -> None:
        mbid = "MBID-1"
        a = ref(
            1,
            album_id=1,
            isrc="ISRC-A",
            mbid=mbid,
            artist="Various Artists",
        )
        b = ref(2, album_id=2, isrc="ISRC-A", mbid=mbid)
        groups = group_duplicates([a, b])
        assert len(groups) == 1
        assert groups[0].ambiguous is True

    def test_explicit_compilation_flag_is_ambiguous(self) -> None:
        mbid = "MBID-1"
        a = ref(1, album_id=1, isrc="ISRC-A", mbid=mbid, compilation=True)
        b = ref(2, album_id=2, isrc="ISRC-A", mbid=mbid)
        groups = group_duplicates([a, b])
        assert len(groups) == 1
        assert groups[0].ambiguous is True


class TestPickKeep:
    def test_prefers_best_quality(self) -> None:
        lossy = ref(1, quality=q(lossless=False, bitrate=320000))
        lossless = ref(2, quality=q(lossless=True, bit_depth=16, sample_rate=44100))
        hi_res = ref(3, quality=q(lossless=True, bit_depth=24, sample_rate=192000))
        assert pick_keep([lossy, lossless, hi_res]) == hi_res

    def test_tie_prefers_album_with_more_tracks(self) -> None:
        single = ref(1, album_id=1, album_track_count=1, position=1)
        album = ref(2, album_id=2, album_track_count=12, position=1)
        assert pick_keep([single, album]) == album

    def test_tie_prefers_oldest_added(self) -> None:
        base = datetime(2024, 1, 1, tzinfo=UTC)
        newer = ref(2, album_id=2, created_at=base + timedelta(days=5))
        older = ref(1, album_id=1, created_at=base)
        assert pick_keep([newer, older]) == older

    def test_none_created_at_loses_tie(self) -> None:
        base = datetime(2024, 1, 1, tzinfo=UTC)
        missing = TrackRef(
            id=1,
            album_id=1,
            quality=q(lossless=True, bit_depth=16, sample_rate=44100),
            album_track_count=10,
            created_at=None,
        )
        dated = ref(2, album_id=2, created_at=base)
        assert pick_keep([missing, dated]) == dated

    def test_final_tie_uses_lowest_id(self) -> None:
        same = datetime(2024, 1, 1, tzinfo=UTC)
        a = ref(5, album_id=1, created_at=same)
        b = ref(3, album_id=2, created_at=same)
        assert pick_keep([a, b]) == b

    def test_naive_created_at_is_treated_as_utc(self) -> None:
        naive_older = ref(5, album_id=1, created_at=datetime(2023, 1, 1))
        aware_newer = ref(3, album_id=2, created_at=datetime(2024, 1, 1, tzinfo=UTC))
        assert pick_keep([naive_older, aware_newer]) == naive_older

    def test_empty_group_raises(self) -> None:
        with pytest.raises(ValueError):
            pick_keep([])
