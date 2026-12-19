from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from musicbuddy.pipeline import rules


def version(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "v1",
        "explicit": True,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "track_count": 10,
        "mb_match": False,
        "date": "2020-01-01",
    }
    base.update(overrides)
    return base


def test_pick_version_none_when_no_candidates() -> None:
    assert rules.pick_version([]) is None


def test_pick_version_explicit_beats_clean_even_with_lower_quality() -> None:
    clean_hires = version(id="clean", explicit=False, quality="HI_RES_LOSSLESS")
    explicit_lossless = version(id="explicit", explicit=True, quality="LOSSLESS")
    picked = rules.pick_version([clean_hires, explicit_lossless])
    assert picked is not None
    assert picked["id"] == "explicit"


def test_pick_version_clean_used_when_no_explicit_exists() -> None:
    picked = rules.pick_version([version(id="clean", explicit=False)])
    assert picked is not None
    assert picked["id"] == "clean"
    assert picked["explicit"] is False


def test_pick_version_quality_order_and_lossy_fail_closed() -> None:
    hires = version(id="hires", quality="HI_RES_LOSSLESS")
    lossless = version(id="lossless", quality="LOSSLESS")
    high = version(id="high", quality="HIGH")

    assert rules.pick_version([high, lossless, hires])["id"] == "hires"
    assert rules.pick_version([high, lossless])["id"] == "lossless"
    assert rules.pick_version([high]) is None
    picked = rules.pick_version([high], allow_lossy=True)
    assert picked is not None
    assert picked["id"] == "high"
    assert picked["quality"] == "HIGH"
    # Lossless always wins over lossy, even when lossy fallback is enabled.
    assert rules.pick_version([high, lossless], allow_lossy=True)["id"] == "lossless"


def test_pick_version_skips_unknown_quality_fail_closed() -> None:
    unknown = version(id="unknown", quality="MASTER")
    assert rules.pick_version([unknown]) is None
    assert rules.pick_version([unknown], allow_lossy=True) is None


def test_pick_version_prefers_deluxe_with_more_tracks_by_default() -> None:
    standard = version(id="standard", deluxe=False, track_count=10)
    deluxe = version(id="deluxe", deluxe=True, track_count=15)
    picked = rules.pick_version([standard, deluxe])
    assert picked is not None
    assert picked["id"] == "deluxe"


def test_pick_version_standard_only_prefers_non_deluxe() -> None:
    standard = version(id="standard", deluxe=False, track_count=10)
    deluxe = version(id="deluxe", deluxe=True, track_count=15)
    picked = rules.pick_version([standard, deluxe], standard_only=True)
    assert picked is not None
    assert picked["id"] == "standard"


def test_pick_version_standard_only_falls_back_to_deluxe_if_only_option() -> None:
    deluxe = version(id="deluxe", deluxe=True, track_count=15)
    picked = rules.pick_version([deluxe], standard_only=True)
    assert picked is not None
    assert picked["id"] == "deluxe"


def test_pick_version_skips_immersive_even_if_explicit_hires() -> None:
    atmos = version(
        id="atmos",
        explicit=True,
        quality="HI_RES_LOSSLESS",
        immersive=True,
        track_count=20,
    )
    stereo = version(id="stereo", explicit=True, quality="LOSSLESS")
    picked = rules.pick_version([atmos, stereo])
    assert picked is not None
    assert picked["id"] == "stereo"


def test_pick_version_fails_closed_when_only_immersive() -> None:
    atmos = version(id="atmos", immersive=True, quality="HI_RES_LOSSLESS")
    assert rules.pick_version([atmos]) is None


def test_pick_version_tie_breaks_on_mb_match_then_earliest_date() -> None:
    early_other = version(id="early-other", mb_match=False, date="2001-01-01")
    late_match = version(id="late-match", mb_match=True, date="2010-01-01")
    early_match = version(id="early-match", mb_match=True, date="2005-06-01")
    picked = rules.pick_version([early_other, late_match, early_match])
    assert picked is not None
    assert picked["id"] == "early-match"

    # Without any MB match, the earliest release date wins.
    no_match_early = version(id="a", mb_match=False, date="2001-01-01")
    no_match_late = version(id="b", mb_match=False, date="2010-01-01")
    assert rules.pick_version([no_match_late, no_match_early])["id"] == "a"

    # Missing date sorts after a known date.
    undated = version(id="undated", mb_match=False, date=None)
    dated = version(id="dated", mb_match=False, date="2099-01-01")
    assert rules.pick_version([undated, dated])["id"] == "dated"


def test_pick_version_returns_normalized_fields_and_optional_isrcs() -> None:
    raw = version(
        id="v1",
        explicit=1,
        immersive=0,
        deluxe=0,
        track_count="12",
        mb_match=1,
        isrcs=["USABC1234567", "USABC7654321"],
        extra="ignored",
    )
    original = dict(raw)
    picked = rules.pick_version([raw])
    assert picked == {
        "id": "v1",
        "explicit": True,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "track_count": 12,
        "mb_match": True,
        "date": "2020-01-01",
        "isrcs": ["USABC1234567", "USABC7654321"],
    }
    assert raw == original

    without_isrcs = rules.pick_version([version(id="no-isrc")])
    assert without_isrcs is not None
    assert "isrcs" not in without_isrcs


def test_pick_version_skips_malformed_entries() -> None:
    assert rules.pick_version([{"explicit": True, "quality": "LOSSLESS"}]) is None
    assert rules.pick_version([{"id": "", "quality": "LOSSLESS"}]) is None
    assert rules.pick_version(["not-a-dict", None]) is None
    good = version(id="good")
    assert rules.pick_version([{"id": "bad", "quality": None}, good])["id"] == "good"


def base_metadata(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "albumartist": "Artist",
        "album": "Album",
        "year": 2020,
        "disc": 1,
        "discs": 1,
        "track": 1,
        "title": "Title",
    }
    data.update(overrides)
    return data


def test_track_path_default_single_disc_has_no_disc_prefix() -> None:
    path = rules.track_path(base_metadata(track=3, title="Song"))
    assert path == Path("Artist/Album (2020)/03 - Song.flac")
    assert not path.is_absolute()


def test_track_path_default_multi_disc_has_disc_prefix() -> None:
    path = rules.track_path(base_metadata(disc=2, discs=2, track=4, title="Song"))
    assert path == Path("Artist/Album (2020)/2-04 - Song.flac")
    single = rules.track_path(base_metadata(disc=1, discs=2, track=4, title="Song"))
    assert single == Path("Artist/Album (2020)/1-04 - Song.flac")


def test_track_path_custom_template() -> None:
    template = "{albumartist}/{album}/{disc}-{track:02} - {title}.flac"
    path = rules.track_path(base_metadata(title="X"), template=template)
    assert path == Path("Artist/Album/1-01 - X.flac")

    template2 = "Music/{albumartist}/{album} [{year}]/{track:02} {title}.flac"
    path2 = rules.track_path(base_metadata(track=12, title="Y"), template=template2)
    assert path2 == Path("Music/Artist/Album [2020]/12 Y.flac")


def test_track_path_defaults_track_and_disc() -> None:
    metadata = base_metadata()
    metadata.pop("disc")
    metadata.pop("discs")
    path = rules.track_path(metadata)
    assert path == Path("Artist/Album (2020)/01 - Title.flac")
    assert rules.track_path(metadata, template="{disc}-{track:02}.flac") == Path("1-01.flac")


def test_track_path_sanitizes_hostile_metadata() -> None:
    metadata = base_metadata(
        albumartist="../../evil",
        album="A/B\\C\x00\x07",
        title="../..//etc/passwd\n",
    )
    path = rules.track_path(metadata)
    assert not path.is_absolute()
    assert all(part not in ("", ".", "..") for part in path.parts)
    assert "\\" not in str(path)
    assert "\x00" not in str(path)
    assert "\n" not in str(path)
    # A hostile artist must not escape a caller-supplied root.
    assert path.parts[0] not in ("..", "etc", "evil")
    assert (Path("/safe/root") / path).resolve().is_relative_to(Path("/safe/root").resolve())


def test_track_path_dot_only_metadata_does_not_collide_with_parent() -> None:
    path = rules.track_path(base_metadata(albumartist="..", album=".", title="..."))
    assert all(part not in ("", ".", "..") for part in path.parts)
    assert path.name.endswith(".flac")
    assert path.name != ".flac"


def test_track_path_truncates_long_components() -> None:
    path = rules.track_path(
        base_metadata(title="x" * 1000, albumartist="a" * 1000, album="b" * 1000)
    )
    for part in path.parts:
        assert len(part.encode("utf-8")) <= 255
    assert path.name.endswith(".flac")


def test_track_path_keeps_unicode() -> None:
    path = rules.track_path(base_metadata(albumartist="Bjork", title="Joga"))
    assert "Bjork" in path.parts


def test_track_path_missing_year_uses_safe_placeholder() -> None:
    metadata = base_metadata()
    metadata.pop("year")
    path = rules.track_path(metadata)
    assert path.parent.name.startswith("Album (")
    assert ".." not in path.parts


@pytest.mark.parametrize(
    "template",
    [
        "",
        "/{albumartist}/{title}.flac",
        "../{title}.flac",
        "{albumartist}/../{title}.flac",
        "{albumartist}/./{title}.flac",
        "{albumartist}//{title}.flac",
        "{albumartist}\\{title}.flac",
        "{albumartist}/{bogus}.flac",
        "{albumartist}/{title.flac",
        "{albumartist}/{title.__class__}.flac",
        "{albumartist}/{0}.flac",
        "{title}/",
        ".",
        "..",
        "{albumartist}/\x00/{title}.flac",
    ],
)
def test_track_path_rejects_hostile_templates(template: str) -> None:
    with pytest.raises(ValueError):
        rules.track_path(base_metadata(), template=template)


@pytest.mark.parametrize("field", ["albumartist", "album", "title"])
@pytest.mark.parametrize("value", [None, "", "   \x00 "])
def test_track_path_requires_non_empty_fields(field: str, value: Any) -> None:
    metadata = base_metadata()
    metadata[field] = value
    with pytest.raises(ValueError):
        rules.track_path(metadata)
    missing = base_metadata()
    missing.pop(field)
    with pytest.raises(ValueError):
        rules.track_path(missing)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("track", 0),
        ("track", -1),
        ("track", "abc"),
        ("track", True),
        ("disc", 0),
        ("discs", 0),
        ("disc", 3),
        ("year", "not-a-year"),
    ],
)
def test_track_path_rejects_invalid_numbers(field: str, value: Any) -> None:
    with pytest.raises(ValueError):
        rules.track_path(base_metadata(**{field: value}))


def test_track_path_never_returns_absolute_or_parent_segments() -> None:
    metadata = base_metadata(albumartist="..", album="..", title="..", year=2020)
    for template in (None, "{albumartist}/{album}/{title}.flac"):
        path = rules.track_path(metadata, template=template)
        assert not path.is_absolute()
        assert ".." not in path.parts
