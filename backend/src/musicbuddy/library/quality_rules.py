"""Pure quality-upgrade and duplicate-grouping rules (LIB-04, LIB-05).

This module has no database, filesystem or provider dependencies so the
decision rules can be tested exhaustively in isolation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

LOSSLESS_FORMATS = frozenset(
    {
        "flac",
        "audio/flac",
        "audio/x-flac",
        "wav",
        "audio/wav",
        "audio/x-wav",
        "aiff",
        "audio/aiff",
        "audio/x-aiff",
        "alac",
        "audio/alac",
        "ape",
        "audio/ape",
        "wv",
        "audio/wavpack",
        "pcm",
    }
)

# TIDAL only reports a coarse quality tag for an album. We map each tag to a
# conservative representative quality:
#   HI_RES_LOSSLESS -> lossless, 24-bit / 192 kHz (the advertised maximum;
#                      TIDAL may serve a lower hi-res resolution)
#   LOSSLESS        -> lossless, 16-bit / 44.1 kHz
#   HIGH            -> lossy, 320 kbit/s
#   LOW             -> lossy, 96 kbit/s
# Lossless entries leave bitrate at 0 because TIDAL does not advertise a
# compressed bitrate; lossy entries leave sample rate at 0 so we never claim a
# lossy stream has a higher sample rate than it might really have. Unknown or
# missing tags return None so callers never queue an upgrade on a guess.
_TIDAL_QUALITIES: dict[str, dict[str, Any]] = {
    "HI_RES_LOSSLESS": {
        "format": "audio/flac",
        "lossless": True,
        "bit_depth": 24,
        "sample_rate": 192_000,
        "bitrate": 0,
    },
    "LOSSLESS": {
        "format": "audio/flac",
        "lossless": True,
        "bit_depth": 16,
        "sample_rate": 44_100,
        "bitrate": 0,
    },
    "HIGH": {
        "format": "audio/mp4",
        "lossless": False,
        "bit_depth": 0,
        "sample_rate": 0,
        "bitrate": 320_000,
    },
    "LOW": {
        "format": "audio/mp4",
        "lossless": False,
        "bit_depth": 0,
        "sample_rate": 0,
        "bitrate": 96_000,
    },
}

_TIDAL_RANK = {"LOW": 0, "HIGH": 1, "LOSSLESS": 2, "HI_RES_LOSSLESS": 3}


@dataclass(frozen=True)
class TrackRef:
    """The minimal track information needed by the pure duplicate rules."""

    id: int
    album_id: int
    isrc: str | None = None
    mbid: str | None = None
    disc: int | None = None
    position: int | None = None
    quality: Mapping[str, Any] = field(default_factory=dict)
    album_track_count: int = 0
    created_at: datetime | None = None
    path: str = ""
    title: str = ""
    compilation: bool = False
    album_kind: str | None = None
    artist: str | None = None


class DuplicateGroup(list[TrackRef]):
    """A list of duplicate tracks that also records whether they are ambiguous.

    It remains a ``list`` of ``TrackRef`` objects for callers that only care
    about the members, while the ``ambiguous`` flag tells resolution whether a
    human should check the group before keeping a copy.
    """

    def __init__(
        self,
        tracks: Iterable[TrackRef] = (),
        *,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(tracks)
        self.ambiguous = bool(ambiguous)

    @property
    def tracks(self) -> list[TrackRef]:
        return list(self)


def _int_value(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(float(value.strip())))
        except ValueError:
            return 0
    return 0


def _is_lossless(q: Mapping[str, Any]) -> bool:
    explicit = q.get("lossless")
    if isinstance(explicit, bool):
        return explicit
    fmt = q.get("format")
    if isinstance(fmt, str) and fmt.strip().lower() in LOSSLESS_FORMATS:
        return True
    return False


def quality_rank(q: Mapping[str, Any]) -> tuple[int, int, int, int]:
    """Rank a local or advertised quality; larger tuples are better.

    Ordering: lossless beats lossy, then bit depth, then sample rate, then
    bitrate. Missing or non-numeric fields count as zero.
    """
    lossless = 1 if _is_lossless(q) else 0
    bit_depth = _int_value(q.get("bit_depth"))
    sample_rate = _int_value(q.get("sample_rate"))
    bitrate = _int_value(q.get("bitrate"))
    return (lossless, bit_depth, sample_rate, bitrate)


def _normalize_tidal_token(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    if not text:
        return None
    if "HI_RES" in text or "HIRES" in text or "HI-RES" in text:
        return "HI_RES_LOSSLESS"
    if "LOSSLESS" in text or "FLAC" in text or "ALAC" in text:
        return "LOSSLESS"
    if text in {"HIGH", "AAC", "MP3", "MP4A"} or "HIGH" in text:
        return "HIGH"
    if text in {"LOW", "96"} or "LOW" in text:
        return "LOW"
    return None


def tidal_best_quality(album_meta: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Map TIDAL album quality metadata to a representative local quality dict.

    Accepts the album summary/detail shape: ``audio_quality`` or ``quality``
    fields and ``media_metadata_tags`` tags. The highest recognized token wins.
    Returns ``None`` when no recognized tag is present.
    """
    if not isinstance(album_meta, Mapping):
        return None
    tokens: list[str] = []
    for key in ("audio_quality", "quality", "audioQuality"):
        token = _normalize_tidal_token(album_meta.get(key))
        if token is not None:
            tokens.append(token)
    tags = album_meta.get("media_metadata_tags")
    if isinstance(tags, (list, tuple)):
        for tag in tags:
            token = _normalize_tidal_token(tag)
            if token is not None:
                tokens.append(token)
    if not tokens:
        return None
    best = max(tokens, key=lambda item: _TIDAL_RANK[item])
    return dict(_TIDAL_QUALITIES[best])


def needs_upgrade(
    local: Mapping[str, Any] | None,
    available: Mapping[str, Any] | None,
) -> bool:
    """Return True only when the available quality is strictly better."""
    if not isinstance(local, Mapping) or not isinstance(available, Mapping):
        return False
    return quality_rank(available) > quality_rank(local)


def _normalize_isrc(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip().upper()
    return text or None


def _normalize_mbid(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip().lower()
    return text or None


def _same_slot(a: TrackRef, b: TrackRef) -> bool:
    """Two tracks occupy the same album/disc/position slot."""
    return a.album_id == b.album_id and a.disc == b.disc and a.position == b.position


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "compilation"}
    return False


def is_compilation(
    *,
    kind: str | None = None,
    extra: Mapping[str, Any] | None = None,
    artist: str | None = None,
) -> bool:
    """Return True when an album is a compilation or a various-artists release."""
    kind_value = (kind or "").strip().lower()
    if kind_value in {"compilation", "various artists", "various-artists"}:
        return True
    if isinstance(extra, Mapping):
        if _truthy(extra.get("compilation")):
            return True
        if _truthy(extra.get("various_artists")):
            return True
        if str(extra.get("kind") or "").strip().lower() in {
            "compilation",
            "various artists",
            "various-artists",
        }:
            return True
    name = (artist or "").strip().casefold()
    return name in {"various artists", "various"}


def _track_is_compilation(track: TrackRef) -> bool:
    if track.compilation:
        return True
    return is_compilation(kind=track.album_kind, artist=track.artist)


def group_is_ambiguous(tracks: Iterable[TrackRef]) -> bool:
    """Whether a duplicate group should be reviewed instead of auto-resolved.

    A group is ambiguous when a member comes from a compilation / various
    artists album, or when a missing or mixed recording MBID leaves the ISRC
    as the only link between copies.
    """
    items = list(tracks)
    if len(items) < 2:
        return False
    if any(_track_is_compilation(track) for track in items):
        return True
    mbids = [_normalize_mbid(track.mbid) for track in items]
    if any(mbid is None for mbid in mbids):
        return True
    return len(set(mbids)) > 1


def group_duplicates(tracks: list[TrackRef]) -> list[DuplicateGroup]:
    """Group duplicate recordings by ISRC and recording MBID (union-find).

    ISRC and MBID links are combined transitively. Two tracks that share the
    same album, disc and position are never placed in one group, even when a
    shared identifier would otherwise link them. ISRC links also never join
    groups that carry different non-null recording MBIDs. Only groups of two
    or more tracks are returned.
    """
    ordered = sorted(enumerate(tracks), key=lambda item: (item[1].id, item[0]))
    items = [track for _, track in ordered]
    parent = list(range(len(items)))
    members: dict[int, list[int]] = {index: [index] for index in range(len(items))}
    mbids: dict[int, set[str]] = {}
    for index, track in enumerate(items):
        mbid = _normalize_mbid(track.mbid)
        mbids[index] = {mbid} if mbid is not None else set()

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def can_merge(left: int, right: int) -> bool:
        merged_mbids = mbids[left] | mbids[right]
        if len(merged_mbids) > 1:
            return False
        for a in members[left]:
            for b in members[right]:
                if _same_slot(items[a], items[b]):
                    return False
        return True

    def union(left: int, right: int) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left == root_right or not can_merge(root_left, root_right):
            return
        if root_left > root_right:
            root_left, root_right = root_right, root_left
        parent[root_right] = root_left
        members[root_left].extend(members[root_right])
        mbids[root_left] = mbids[root_left] | mbids[root_right]
        del members[root_right]
        del mbids[root_right]

    buckets: dict[tuple[str, str], list[int]] = {}
    for index, track in enumerate(items):
        isrc = _normalize_isrc(track.isrc)
        if isrc is not None:
            buckets.setdefault(("isrc", isrc), []).append(index)
        mbid = _normalize_mbid(track.mbid)
        if mbid is not None:
            buckets.setdefault(("mbid", mbid), []).append(index)

    for key in sorted(buckets):
        bucket = buckets[key]
        for i in range(len(bucket)):
            for j in range(i + 1, len(bucket)):
                union(bucket[i], bucket[j])

    groups: list[DuplicateGroup] = []
    for _root, indexes in members.items():
        if len(indexes) < 2:
            continue
        group = sorted((items[index] for index in indexes), key=lambda item: item.id)
        groups.append(DuplicateGroup(group, ambiguous=group_is_ambiguous(group)))
    groups.sort(key=lambda group: group[0].id)
    return groups


def _added_at(track: TrackRef) -> datetime:
    moment = track.created_at
    if moment is None:
        return datetime.max.replace(tzinfo=UTC)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def pick_keep(group: list[TrackRef]) -> TrackRef:
    """Choose the track to keep from a duplicate group.

    Best quality wins, then the album with the most tracks (prefers a full
    album over a single), then the oldest added track, then the lowest id.
    """
    if not group:
        raise ValueError("pick_keep requires a non-empty group")
    best_rank = max(quality_rank(track.quality) for track in group)
    candidates = [track for track in group if quality_rank(track.quality) == best_rank]
    best_count = max(int(track.album_track_count or 0) for track in candidates)
    candidates = [
        track for track in candidates if int(track.album_track_count or 0) == best_count
    ]
    return min(candidates, key=lambda track: (_added_at(track), track.id))


__all__ = [
    "LOSSLESS_FORMATS",
    "DuplicateGroup",
    "TrackRef",
    "group_duplicates",
    "group_is_ambiguous",
    "is_compilation",
    "needs_upgrade",
    "pick_keep",
    "quality_rank",
    "tidal_best_quality",
]
