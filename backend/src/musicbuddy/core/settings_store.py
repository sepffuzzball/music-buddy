"""Database-backed application settings (API-02)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from musicbuddy.core.security import decrypt_secret, encrypt_secret, utcnow
from musicbuddy.db.music import AppSetting

logger = logging.getLogger(__name__)

SECRET_KEYS: set[str] = {"apprise_urls"}
APPRISE_LEGACY_LOCK_KEY = 727276

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_CRON_FIELD_RE = re.compile(r"^[0-9A-Za-z*/,\-?]+$")
_LEGACY_URL_RE = re.compile(r"^[a-z][a-z0-9+.-]*://")
_CONFIG_ERROR_LOGGED = False

DEFAULT_SCHEDULES: dict[str, str] = {
    "plex_poll": "*/10 * * * *",
    "plex_accounts_sync": "15 3 * * *",
    "plex_library_map": "45 3 * * *",
    "release_check": "0 */6 * * *",
    "discovery": "0 3 * * *",
    "discography_sync": "0 2 * * *",
    "metadata_verify": "0 4 * * *",
    "quality_scan": "0 5 * * 0",
    "link_health": "0 * * * *",
    "recycle_purge": "30 4 * * *",
    "listen_match": "*/30 * * * *",
}


def _validate_hhmm(value: str | None) -> str | None:
    if value is None:
        return None
    if not _HHMM_RE.match(value):
        raise ValueError(f"Time must be HH:MM (24-hour): {value!r}")
    return value


def _validate_cron(value: str) -> str:
    fields = value.split()
    if len(fields) != 5 or any(not _CRON_FIELD_RE.match(field) for field in fields):
        raise ValueError(f"Cron expression must have 5 fields: {value!r}")
    return value


class DiscoverySettings(BaseModel):
    """Discovery feed settings with documented defaults (DIS-01..09).

    Defaults: source weights ListenBrainz 1.0, Last.fm 0.8, TIDAL 0.6; a
    30-day half-life over a 90-day window; up to 25 seeds; favorites weighted
    0.5; 0.25 agreement boost; 0.3 popularity damping around a 100000-listener
    pivot; 30-day snooze; auto-add after 5 plays; 7-day similar cache; feed 50.
    """

    model_config = ConfigDict(extra="forbid")

    source_weights: dict[str, float] = Field(
        default_factory=lambda: {"listenbrainz": 1.0, "lastfm": 0.8, "tidal": 0.6},
        description="Per-source similarity weights for ListenBrainz, Last.fm and TIDAL.",
    )
    half_life_days: float = Field(
        default=30, gt=0, description="Play-weight decay half-life in days."
    )
    window_days: int = Field(
        default=90, ge=1, description="Seed listening window in days."
    )
    max_seeds: int = Field(
        default=25, ge=1, description="Maximum number of seeds per person."
    )
    favorite_weight: float = Field(
        default=0.5, ge=0, le=1, description="Seed weight for TIDAL favorites."
    )
    agreement_boost: float = Field(
        default=0.25, ge=0, description="Multiplier per extra agreeing source."
    )
    popularity_damping: float = Field(
        default=0.3, ge=0, description="Damping strength for popular artists."
    )
    popularity_pivot: int = Field(
        default=100000, ge=1, description="Listener count where damping begins."
    )
    snooze_days: int = Field(
        default=30, ge=0, description="Default snooze duration in days."
    )
    promote_plays: int = Field(
        default=5, ge=0, description="Plays before an auto-add is promoted."
    )
    cache_days: int = Field(
        default=7, ge=0, description="Days to cache similar-artist responses."
    )
    feed_size: int = Field(
        default=50, ge=1, description="Maximum recommendations shown in the feed."
    )

    @field_validator("source_weights")
    @classmethod
    def _validate_source_weights(cls, value: dict[str, float]) -> dict[str, float]:
        expected = {"listenbrainz", "lastfm", "tidal"}
        if set(value) != expected:
            raise ValueError(
                "source_weights must contain exactly listenbrainz, lastfm and tidal"
            )
        for source, weight in value.items():
            if weight < 0:
                raise ValueError(f"Source weight must be non-negative: {source}")
        return value


_ArtworkSource = Literal["tidal", "coverartarchive"]
_AutofixField = Literal["ids", "explicit", "artwork", "titles", "track_numbers"]


def _default_artwork_sources() -> list[_ArtworkSource]:
    return ["tidal", "coverartarchive"]


def _default_autofix_fields() -> list[_AutofixField]:
    return ["ids", "explicit", "artwork"]


class MetadataAuthoritySettings(BaseModel):
    """Provider authority per metadata field type."""

    model_config = ConfigDict(extra="forbid")

    ids: Literal["musicbrainz"] = "musicbrainz"
    structure: Literal["musicbrainz"] = "musicbrainz"
    availability: Literal["tidal"] = "tidal"
    quality: Literal["tidal"] = "tidal"
    explicit: Literal["tidal"] = "tidal"
    artwork: list[_ArtworkSource] = Field(default_factory=_default_artwork_sources)

    @field_validator("artwork")
    @classmethod
    def _validate_artwork(
        cls, value: list[_ArtworkSource]
    ) -> list[_ArtworkSource]:
        if not value:
            raise ValueError("artwork authority must contain at least one source")
        if len(set(value)) != len(value):
            raise ValueError("artwork authority sources must be unique")
        return value


class MetadataSettings(BaseModel):
    """Metadata verification settings (META-01..03)."""

    model_config = ConfigDict(extra="forbid")

    authority: MetadataAuthoritySettings = Field(default_factory=MetadataAuthoritySettings)
    autofix: list[_AutofixField] = Field(default_factory=_default_autofix_fields)
    nights: int = Field(default=7, ge=1)

    @field_validator("autofix")
    @classmethod
    def _validate_autofix(cls, value: list[_AutofixField]) -> list[_AutofixField]:
        if len(set(value)) != len(value):
            raise ValueError("autofix fields must be unique")
        return value


class LibrarySettings(BaseModel):
    """Library maintenance settings."""

    model_config = ConfigDict(extra="forbid")

    duplicates_policy: Literal["review", "keep_best"] = "review"
    upgrades_enabled: bool = True


class AppSettings(BaseModel):
    """Validated application settings stored as key/value rows."""

    musicbrainz_rps: float = Field(default=1.0, gt=0)
    tidal_rps: float = Field(default=2.0, gt=0)
    tidal_burst: int = Field(default=5, ge=1)
    lastfm_rps: float = Field(default=1.0, gt=0)
    download_concurrency: int = Field(default=1, ge=1, le=2)
    track_pause_s: tuple[float, float] = (2.0, 8.0)
    album_pause_s: tuple[float, float] = (30.0, 90.0)
    bandwidth_mb_s: float = Field(default=20.0, gt=0)
    daily_tracks: int = Field(default=500, ge=0)
    daily_gb: float = Field(default=25.0, ge=0)
    disk_min_free_pct: float = Field(default=10.0, ge=0, le=100)
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None
    timezone: str = "UTC"
    schedules: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_SCHEDULES))
    apprise_urls: list[str] = Field(default_factory=list)
    singles_policy: Literal["replace", "keep_both"] = "replace"
    standard_only: bool = False
    allow_lossy: bool = False
    auto_download: bool = True
    recycle_days: int = Field(default=14, ge=0)
    review_threshold: float = Field(default=0.9, ge=0.5, le=1.0)
    discovery: DiscoverySettings = Field(default_factory=DiscoverySettings)
    metadata: MetadataSettings = Field(default_factory=MetadataSettings)
    library: LibrarySettings = Field(default_factory=LibrarySettings)

    @field_validator("track_pause_s", "album_pause_s")
    @classmethod
    def _validate_pause(cls, value: tuple[float, float]) -> tuple[float, float]:
        low, high = value
        if low < 0 or high < 0:
            raise ValueError("Pause values must be non-negative")
        if high < low:
            raise ValueError("Pause maximum must be greater than or equal to minimum")
        return value

    @field_validator("quiet_hours_start", "quiet_hours_end")
    @classmethod
    def _validate_quiet_hours(cls, value: str | None) -> str | None:
        return _validate_hhmm(value)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown IANA timezone: {value!r}") from exc
        return value

    @field_validator("schedules")
    @classmethod
    def _validate_schedules(cls, value: dict[str, str]) -> dict[str, str]:
        return {key: _validate_cron(cron) for key, cron in value.items()}

    @field_validator("apprise_urls")
    @classmethod
    def _validate_apprise_urls(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            text = item.strip()
            if not text:
                raise ValueError("Apprise URL must not be empty")
            try:
                parts = urlsplit(text)
            except ValueError as exc:
                raise ValueError(f"Invalid Apprise URL: {item!r}") from exc
            if not parts.scheme or not (parts.netloc or parts.path):
                raise ValueError(f"Invalid Apprise URL: {item!r}")
            cleaned.append(text)
        return cleaned


def _encrypt_urls(urls: list[str], app_key: str) -> str:
    return encrypt_secret(json.dumps(urls), app_key)


def _log_config_error_once() -> None:
    global _CONFIG_ERROR_LOGGED
    if _CONFIG_ERROR_LOGGED:
        return
    _CONFIG_ERROR_LOGGED = True
    logger.error("APP_KEY cannot decrypt stored settings")


def _decrypt_urls(raw: Any, app_key: str | None) -> list[str]:
    if not app_key or raw is None:
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, str)]
    if not isinstance(raw, str):
        _log_config_error_once()
        return []
    try:
        parsed = json.loads(decrypt_secret(raw, app_key))
    except Exception:
        _log_config_error_once()
        return []
    if not isinstance(parsed, list):
        _log_config_error_once()
        return []
    return [item for item in parsed if isinstance(item, str)]


def resolve_apprise_urls(db: Session, app_key: str | None) -> list[str]:
    """Return decrypted Apprise URLs, raising ValueError on configuration errors."""
    row = db.get(AppSetting, "apprise_urls")
    if row is None:
        return []
    raw = row.value
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, str)]
    if not isinstance(raw, str):
        raise ValueError("Invalid Apprise URL configuration")
    if not app_key:
        raise ValueError("app_key is required to decrypt Apprise URLs")
    try:
        parsed = json.loads(decrypt_secret(raw, app_key))
    except Exception as exc:
        raise ValueError("Unable to decrypt Apprise URLs") from exc
    if not isinstance(parsed, list):
        raise ValueError("Invalid Apprise URL configuration")
    return [item for item in parsed if isinstance(item, str)]


def apprise_urls(db: Session, app_key: str | None) -> list[str]:
    """Return decrypted Apprise URLs, or an empty list without a key."""
    if not app_key:
        return []
    try:
        return resolve_apprise_urls(db, app_key)
    except ValueError:
        return []


def _legacy_urls(raw: Any) -> list[str] | None:
    if not isinstance(raw, list):
        return None
    urls: list[str] = []
    for item in raw:
        if not isinstance(item, str) or _LEGACY_URL_RE.match(item) is None:
            return None
        urls.append(item)
    return urls


def _encrypt_legacy_in_transaction(db: Session, app_key: str) -> bool:
    db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": APPRISE_LEGACY_LOCK_KEY},
    )
    row = db.execute(
        select(AppSetting)
        .where(AppSetting.key == "apprise_urls")
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        return False
    raw = row.value
    if isinstance(raw, str):
        try:
            decrypt_secret(raw, app_key)
        except Exception as exc:
            _log_config_error_once()
            raise ValueError("APP_KEY cannot decrypt stored settings") from exc
        return False
    urls = _legacy_urls(raw)
    if urls is None:
        _log_config_error_once()
        raise ValueError("APP_KEY cannot decrypt stored settings")
    row.value = _encrypt_urls(urls, app_key)
    row.updated_at = utcnow()
    return True


def encrypt_legacy(db: Session, app_key: str) -> bool:
    """Rewrite a legacy plaintext apprise_urls row to its encrypted form."""
    if not app_key:
        return False
    if db.in_transaction():
        return _encrypt_legacy_in_transaction(db, app_key)
    with db.begin():
        return _encrypt_legacy_in_transaction(db, app_key)


def load(db: Session, app_key: str | None = None) -> AppSettings:
    """Load stored settings, merged over the defaults."""
    rows = db.scalars(select(AppSetting)).all()
    known = AppSettings.model_fields
    values: dict[str, Any] = {
        row.key: row.value for row in rows if row.key in known and row.key != "apprise_urls"
    }
    for row in rows:
        if row.key == "apprise_urls":
            values["apprise_urls"] = _decrypt_urls(row.value, app_key)
    return AppSettings.model_validate(values)


def update(
    db: Session,
    patch: dict[str, Any],
    app_key: str | None = None,
) -> AppSettings:
    """Validate and persist changed keys, rejecting unknown keys."""
    unknown = sorted(set(patch) - set(AppSettings.model_fields))
    if unknown:
        raise ValueError(f"Unknown settings keys: {', '.join(unknown)}")
    current = load(db, app_key)
    merged = current.model_dump(mode="json")
    merged.update(patch)
    updated = AppSettings.model_validate(merged)
    before = current.model_dump(mode="json")
    after = updated.model_dump(mode="json")
    for key in patch:
        if after[key] == before[key]:
            continue
        value: Any = after[key]
        if key in SECRET_KEYS:
            if not app_key:
                raise ValueError("app_key is required to store secret settings")
            value = _encrypt_urls(list(value), app_key)
        row = db.get(AppSetting, key)
        if row is None:
            db.add(AppSetting(key=key, value=value))
        else:
            row.value = value
            row.updated_at = utcnow()
    db.commit()
    return updated


def public_view(settings: AppSettings) -> dict[str, Any]:
    """Return settings as a dict with secret values masked."""
    data = settings.model_dump(mode="json")
    masked: list[str] = []
    for url in settings.apprise_urls:
        try:
            scheme = urlsplit(url).scheme
        except Exception:
            scheme = ""
        masked.append(f"{scheme}://***" if scheme else "***")
    data["apprise_urls"] = masked
    return data


__all__ = [
    "AppSettings",
    "DiscoverySettings",
    "LibrarySettings",
    "MetadataAuthoritySettings",
    "MetadataSettings",
    "SECRET_KEYS",
    "apprise_urls",
    "encrypt_legacy",
    "load",
    "public_view",
    "resolve_apprise_urls",
    "update",
]
