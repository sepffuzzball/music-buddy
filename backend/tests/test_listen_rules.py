"""Tests for pure listen counting, identity and dedupe rules (SCR-03, SCR-04, QA-01)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from musicbuddy.listening import rules
from musicbuddy.listening.record import ListenInput


def make_listen(**overrides: Any) -> ListenInput:
    base: dict[str, Any] = {
        "user_id": 1,
        "server_account_id": None,
        "source": "listenbrainz",
        "client": "music_assistant",
        "listened_at": datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
        "artist_name": "Artist",
        "track_name": "Track",
    }
    base.update(overrides)
    return ListenInput(**base)


@pytest.mark.parametrize(
    ("duration_ms", "played_ms", "expected"),
    [
        (200_000, None, True),
        (None, None, True),
        (200_000, 99_999, False),
        (200_000, 100_000, True),
        (200_000, 120_000, True),
        (180_000, 90_000, True),
        (180_000, 89_999, False),
        (600_000, 239_999, False),
        (600_000, 240_000, True),
        (600_000, 300_000, True),
        (None, 240_000, True),
        (None, 239_999, False),
        (0, 240_000, True),
        (200_000, 0, False),
    ],
)
def test_counts_threshold(
    duration_ms: int | None, played_ms: int | None, expected: bool
) -> None:
    assert rules.counts(duration_ms, played_ms) is expected


def test_identity_priority() -> None:
    assert rules.identity(
        make_listen(
            recording_mbid="mbid-1",
            isrc="isrc-1",
            plex_rating_key="123",
            artist_name="A",
            track_name="T",
        )
    ) == ("mbid", "mbid-1")
    assert rules.identity(
        make_listen(
            isrc="isrc-1",
            plex_rating_key="123",
            artist_name="A",
            track_name="T",
        )
    ) == ("isrc", "isrc-1")
    assert rules.identity(
        make_listen(
            plex_rating_key="123",
            artist_name="A",
            track_name="T",
        )
    ) == ("plex", "123")
    assert rules.identity(make_listen(artist_name="A", track_name="T")) == (
        "name",
        "a|t",
    )


def test_identity_normalization() -> None:
    left = rules.identity(
        make_listen(
            artist_name="  The   Artist  ",
            track_name="Song Title (feat. Guest) [Remix!]",
        )
    )
    right = rules.identity(
        make_listen(
            artist_name="the artist",
            track_name="song title remix",
        )
    )
    assert left == right
    assert left[0] == "name"


def test_identity_feat_suffix_variants() -> None:
    plain = rules.identity(make_listen(artist_name="Artist", track_name="Song"))
    for track in (
        "Song feat. Guest",
        "Song featuring Guest",
        "Song (ft. Guest)",
        "Song [Feat. Guest]",
    ):
        assert rules.identity(make_listen(artist_name="Artist", track_name=track)) == plain


def test_id_count_and_same_recording() -> None:
    full = make_listen(
        recording_mbid="mbid-1",
        isrc="isrc-1",
        tidal_id="tidal-1",
        plex_rating_key="42",
        release_mbid="rel-1",
        artist_mbids=["artist-mbid-1"],
    )
    assert rules.id_count(full) == 6
    assert rules.id_count(make_listen()) == 0
    assert rules.id_count(make_listen(artist_mbids=[])) == 0
    assert rules.id_count(make_listen(artist_mbids=["a"])) == 1

    a = make_listen(isrc="isrc-1", artist_name="A", track_name="One")
    b = make_listen(isrc="ISRC-1", artist_name="Different", track_name="Two")
    assert rules.same_recording(a, b) is True

    c = make_listen(recording_mbid="mbid-1", artist_name="A", track_name="One")
    d = make_listen(recording_mbid="mbid-1", artist_name="B", track_name="Two")
    assert rules.same_recording(c, d) is True

    e = make_listen(artist_name="The Artist", track_name="Song (feat. X)")
    f = make_listen(artist_name="the artist", track_name="song")
    assert rules.same_recording(e, f) is True

    g = make_listen(recording_mbid="mbid-1", artist_name="A", track_name="One")
    h = make_listen(recording_mbid="mbid-2", artist_name="A", track_name="One")
    # No shared identifier falls back to normalized artist|track equality.
    assert rules.same_recording(g, h) is True

    i = make_listen(recording_mbid="mbid-1", artist_name="A", track_name="One")
    j = make_listen(recording_mbid="mbid-2", artist_name="B", track_name="Two")
    assert rules.same_recording(i, j) is False


def test_dedupe_window() -> None:
    assert rules.dedupe_window(200_000) == timedelta(milliseconds=200_000)
    assert rules.dedupe_window(None) == timedelta(minutes=10)
    assert rules.dedupe_window(0) == timedelta(minutes=10)


def test_listen_input_validation() -> None:
    with pytest.raises(ValueError):
        make_listen(artist_name="x" * 513)
    with pytest.raises(ValueError):
        make_listen(track_name="x" * 513)
    with pytest.raises(ValueError):
        make_listen(listened_at=datetime(2026, 12, 18, 12, 0))
    with pytest.raises(ValueError):
        make_listen(started_at=datetime(2026, 12, 18, 12, 0))
    assert make_listen(event_key="x" * 500).event_key == "x" * 500


def test_listen_intervals_and_skew_overlap() -> None:
    start = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    assert rules.listen_interval(start, 200_000, None) == (
        start,
        start + timedelta(seconds=200),
    )
    assert rules.listen_interval(start, None, 150_000) == (
        start,
        start + timedelta(seconds=150),
    )
    assert rules.listen_interval(start, None, None) == (start, start)

    viewed_at = start + timedelta(seconds=400)
    assert rules.history_interval(viewed_at, 200_000, None) == (
        viewed_at - timedelta(seconds=200),
        viewed_at,
    )

    a_start, a_end = start, start + timedelta(seconds=200)
    # Intervals longer than two hours are clamped for dedupe matching.
    assert rules.MAX_LISTEN_MS == 7_200_000
    assert rules.listen_interval(start, 10_000_000, None) == (
        start,
        start + timedelta(hours=2),
    )
    assert rules.history_interval(viewed_at, 10_000_000, None) == (
        viewed_at - timedelta(hours=2),
        viewed_at,
    )
    # Gap up to the 120 s skew tolerance still overlaps.
    assert rules.intervals_overlap(
        a_start, a_end, start + timedelta(seconds=320), start + timedelta(seconds=500)
    )
    assert not rules.intervals_overlap(
        a_start, a_end, start + timedelta(seconds=321), start + timedelta(seconds=500)
    )
    assert rules.intervals_overlap(
        a_start, a_end, start - timedelta(seconds=120), start - timedelta(seconds=10)
    )
