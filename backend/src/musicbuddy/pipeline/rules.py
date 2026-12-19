"""Version picking and safe library path templates (LIB-07, QA-01)."""

from __future__ import annotations

import re
import string
import unicodedata
from pathlib import Path
from typing import Any

QUALITY_RANK: dict[str, int] = {
    "HI_RES_LOSSLESS": 2,
    "LOSSLESS": 1,
    "HIGH": 0,
}

_ALLOWED_FIELDS = frozenset(
    {"albumartist", "album", "year", "disc", "discs", "track", "title"}
)
_TEXT_FIELDS = ("albumartist", "album", "title")
_MAX_COMPONENT_BYTES = 200
_FORMAT_SPEC_RE = re.compile(r"[0-9]*d?")
_YEAR_RE = re.compile(r"[0-9]{4}")
_TEXT_CONTROL_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _as_count(value: Any, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return default


def _as_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if hasattr(value, "isoformat"):
        text = str(value.isoformat()).strip()
        return text or None
    return None


def _normalize_version(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    version_id = raw.get("id")
    if version_id is None:
        return None
    if isinstance(version_id, str):
        version_id = version_id.strip()
        if not version_id:
            return None
    quality_raw = raw.get("quality")
    if not isinstance(quality_raw, str):
        return None
    quality = quality_raw.strip().upper()
    if quality not in QUALITY_RANK:
        return None
    normalized: dict[str, Any] = {
        "id": version_id,
        "explicit": _as_bool(raw.get("explicit", False)),
        "quality": quality,
        "immersive": _as_bool(raw.get("immersive", False)),
        "deluxe": _as_bool(raw.get("deluxe", False)),
        "track_count": _as_count(raw.get("track_count", 0)),
        "mb_match": _as_bool(raw.get("mb_match", False)),
        "date": _as_date(raw.get("date")),
    }
    if "isrcs" in raw and raw["isrcs"] is not None:
        isrcs_raw = raw["isrcs"]
        if isinstance(isrcs_raw, (list, tuple)):
            normalized["isrcs"] = [str(item) for item in isrcs_raw]
        elif isinstance(isrcs_raw, str):
            normalized["isrcs"] = [isrcs_raw]
    return normalized


def pick_version(
    versions: list[dict[str, Any]],
    standard_only: bool = False,
    allow_lossy: bool = False,
) -> dict[str, Any] | None:
    """Pick one release version per the M1 rules, returning None when none qualifies.

    Rules in order: explicit first, then highest quality (HIGH only with
    ``allow_lossy``), then most complete edition (or standard edition with
    ``standard_only``), skipping immersive formats, then MusicBrainz match and
    earliest date.
    """
    candidates: list[dict[str, Any]] = []
    for raw in versions:
        normalized = _normalize_version(raw)
        if normalized is None:
            continue
        if normalized["immersive"]:
            continue
        if normalized["quality"] == "HIGH" and not allow_lossy:
            continue
        candidates.append(normalized)
    if not candidates:
        return None

    def edition_key(version: dict[str, Any]) -> tuple[int, int]:
        if standard_only:
            return (0 if version["deluxe"] else 1, -version["track_count"])
        return (1 if version["deluxe"] else 0, version["track_count"])

    def primary_key(version: dict[str, Any]) -> tuple[int, int, int, int]:
        explicit, quality, edition, tracks = (
            1 if version["explicit"] else 0,
            QUALITY_RANK[version["quality"]],
            *edition_key(version),
        )
        return (explicit, quality, edition, tracks)

    best_primary = max(primary_key(version) for version in candidates)
    finalists = [v for v in candidates if primary_key(v) == best_primary]

    matching = [v for v in finalists if v["mb_match"]]
    if matching:
        finalists = matching
    return min(finalists, key=lambda v: (v["date"] is None, v["date"] or ""))


def _sanitize_component(value: Any) -> str:
    original = str(value)
    had_content = any(
        not char.isspace() and unicodedata.category(char) not in _TEXT_CONTROL_CATEGORIES
        for char in original
    )
    text = unicodedata.normalize("NFC", original)
    cleaned_chars: list[str] = []
    for char in text:
        if char in ("/", "\\"):
            cleaned_chars.append("_")
        elif unicodedata.category(char) in _TEXT_CONTROL_CATEGORIES:
            cleaned_chars.append(" ")
        else:
            cleaned_chars.append(char)
    text = "".join(cleaned_chars)
    text = re.sub(r"\s+", " ", text)
    text = text.strip(" .")
    if not text:
        return "_" if had_content else ""
    # Keep at most _MAX_COMPONENT_BYTES bytes, without splitting a codepoint.
    encoded = text.encode("utf-8")
    if len(encoded) > _MAX_COMPONENT_BYTES:
        text = encoded[:_MAX_COMPONENT_BYTES].decode("utf-8", errors="ignore").rstrip(" .")
    if text in ("", ".", ".."):
        return ""
    return text


def _require_text(metadata: dict[str, Any], field: str) -> str:
    raw = metadata.get(field)
    if raw is None:
        raise ValueError(f"Missing required path metadata field: {field}")
    cleaned = _sanitize_component(raw)
    if not cleaned:
        raise ValueError(f"Path metadata field is empty after sanitizing: {field}")
    return cleaned


def _positive_int(metadata: dict[str, Any], field: str, *, default: int | None) -> int:
    if field not in metadata or metadata[field] is None:
        if default is None:
            raise ValueError(f"Missing required path metadata field: {field}")
        return default
    raw = metadata[field]
    if isinstance(raw, bool):
        raise ValueError(f"Invalid {field}: {raw!r}")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise ValueError(f"Invalid {field}: {raw!r}")
    if value < 1:
        raise ValueError(f"Invalid {field}: {raw!r}")
    return value


def _year_string(metadata: dict[str, Any]) -> str:
    raw = metadata.get("year")
    if raw is None:
        return "0000"
    if isinstance(raw, bool):
        raise ValueError(f"Invalid year: {raw!r}")
    if isinstance(raw, int):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        raise ValueError(f"Invalid year: {raw!r}")
    if not _YEAR_RE.fullmatch(text):
        raise ValueError(f"Invalid year: {raw!r}")
    return text


def _format_template(template: str, values: dict[str, Any]) -> str:
    if not isinstance(template, str) or not template:
        raise ValueError("Path template must be a non-empty string")
    if "\x00" in template or "\\" in template:
        raise ValueError("Path template contains forbidden characters")
    if template.startswith("/") or template.endswith("/"):
        raise ValueError("Path template must be a relative file path")
    for segment in template.split("/"):
        if segment in ("", ".", ".."):
            raise ValueError("Path template contains an unsafe empty or dot segment")
        if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in segment):
            raise ValueError("Path template contains control characters")
    formatter = string.Formatter()
    rendered_segments: list[str] = []
    for segment in template.split("/"):
        pieces: list[str] = []
        try:
            parsed = list(formatter.parse(segment))
        except ValueError as exc:
            raise ValueError(f"Malformed path template: {template!r}") from exc
        for literal, field_name, format_spec, conversion in parsed:
            if literal:
                pieces.append(literal)
            if format_spec is None:
                format_spec = ""
            if field_name is None:
                if format_spec or conversion:
                    raise ValueError(f"Malformed path template: {template!r}")
                continue
            if field_name not in _ALLOWED_FIELDS:
                raise ValueError(f"Unknown path template field: {field_name!r}")
            if conversion not in (None, "s"):
                raise ValueError(f"Unsupported path template conversion: {conversion!r}")
            if not _FORMAT_SPEC_RE.fullmatch(format_spec):
                raise ValueError(f"Unsupported format spec: {format_spec!r}")
            try:
                pieces.append(format(values[field_name], format_spec))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid format for path template field: {field_name!r}") from exc
        rendered = "".join(pieces)
        if rendered in ("", ".", ".."):
            raise ValueError("Rendered path segment is empty or a dot segment")
        if "/" in rendered or "\\" in rendered or "\x00" in rendered:
            raise ValueError("Rendered path segment contains a separator")
        if rendered != rendered.strip(" ."):
            # Literal template text may start/end with dots only outside a field;
            # keep a safe final component in all cases.
            raise ValueError("Rendered path segment has unsafe leading or trailing dots")
        rendered_segments.append(rendered)
    return "/".join(rendered_segments)


def track_path(metadata: dict[str, Any], template: str | None = None) -> Path:
    """Render a safe relative library path for a track (LIB-07)."""
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a mapping")
    albumartist = _require_text(metadata, "albumartist")
    album = _require_text(metadata, "album")
    title = _require_text(metadata, "title")
    year = _year_string(metadata)
    discs = _positive_int(metadata, "discs", default=1)
    disc = _positive_int(metadata, "disc", default=1)
    if disc > discs:
        raise ValueError("disc number exceeds total discs")
    track = _positive_int(metadata, "track", default=None)

    if template is None:
        if discs > 1 or disc > 1:
            template = "{albumartist}/{album} ({year})/{disc}-{track:02} - {title}.flac"
        else:
            template = "{albumartist}/{album} ({year})/{track:02} - {title}.flac"

    values: dict[str, Any] = {
        "albumartist": albumartist,
        "album": album,
        "year": year,
        "disc": disc,
        "discs": discs,
        "track": track,
        "title": title,
    }
    rendered = _format_template(template, values)
    path = Path(rendered)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("Rendered path is not a safe relative path")
    if ".." in path.parts or "\\" in rendered or "\x00" in rendered:
        raise ValueError("Rendered path is not a safe relative path")
    return path
