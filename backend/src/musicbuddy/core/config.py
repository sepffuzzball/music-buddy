"""Application configuration loaded from environment variables."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
from typing import Literal, Self
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEMO_APP_KEY = base64.urlsafe_b64encode(hashlib.sha256(b"musicbuddy-demo-key").digest()).decode()


def parse_id_list(value: str) -> tuple[int, ...]:
    """Parse a comma-separated list of positive numeric Plex account IDs."""
    result: list[int] = []
    seen: set[int] = set()
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        if not item.isascii() or not item.isdigit():
            raise ValueError(f"Invalid Plex account ID: {item!r}")
        number = int(item)
        if number <= 0:
            raise ValueError(f"Plex account ID must be positive: {item!r}")
        if number not in seen:
            seen.add(number)
            result.append(number)
    return tuple(result)


def parse_proxy_list(value: str) -> tuple[str, ...]:
    """Parse a comma-separated list of valid IP addresses or CIDR networks."""
    result: list[str] = []
    seen: set[str] = set()
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            if "/" in item:
                canonical = str(ipaddress.ip_network(item, strict=False))
            else:
                canonical = str(ipaddress.ip_address(item))
        except ValueError as exc:
            raise ValueError(f"Invalid trusted proxy IP or CIDR: {item!r}") from exc
        if canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return tuple(result)


def normalize_origin(url: str) -> str:
    """Return scheme://netloc lower-cased for URL comparisons."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Invalid URL origin: {url!r}")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Settings(BaseSettings):
    """Runtime settings.

    All values come from environment variables (uppercase names) or explicit
    constructor arguments in tests.
    """

    model_config = SettingsConfigDict(
        case_sensitive=False, extra="ignore", hide_input_in_errors=True
    )

    database_url: str = ""
    app_key: str = ""
    public_base_url: str = "http://localhost:8080"
    bootstrap_username: str = ""
    bootstrap_password: str = ""
    plex_admin_ids: str = ""
    plex_member_ids: str = ""
    version: str = "0.0.0"
    log_format: Literal["json", "text"] = "json"
    metrics_token: str = ""
    static_dir: str = "../frontend/dist"
    demo_mode: bool = False
    trusted_proxy_ips: str = ""
    library_path: str = "/library"
    staging_path: str = "/staging"
    tidal_client_id: str = ""
    tidal_client_secret: str = ""
    tidal_country: str = "US"
    plex_url: str = ""
    plex_token: str = ""
    plex_section: str = ""
    plex_library_path: str = ""
    musicbrainz_url: str = "https://musicbrainz.org"
    lastfm_api_key: str = ""
    lastfm_api_secret: str = ""
    listenbrainz_url: str = "https://api.listenbrainz.org"
    listenbrainz_labs_url: str = "https://labs.api.listenbrainz.org"
    listenbrainz_similar_algorithm: str = (
        "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
    )
    listenbrainz_app_token: str = ""
    downloads_enabled: bool = False

    @field_validator(
        "bootstrap_username",
        "bootstrap_password",
        "trusted_proxy_ips",
        "lastfm_api_key",
        "lastfm_api_secret",
        "listenbrainz_labs_url",
        "listenbrainz_similar_algorithm",
        "listenbrainz_app_token",
        "metrics_token",
        mode="before",
    )
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        return "" if value is None else value

    @field_validator("log_format", mode="before")
    @classmethod
    def _normalize_log_format(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("public_base_url")
    @classmethod
    def _validate_public_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        normalize_origin(value)
        parts = urlsplit(value)
        if parts.scheme.lower() == "http" and not _is_loopback_host(parts.hostname):
            raise ValueError("PUBLIC_BASE_URL must use https unless it points to a loopback host")
        return value

    @field_validator("trusted_proxy_ips")
    @classmethod
    def _validate_trusted_proxy_ips(cls, value: str) -> str:
        return ",".join(parse_proxy_list(value))

    @model_validator(mode="after")
    def _validate_requirements(self) -> Self:
        if self.demo_mode:
            if not self.app_key:
                self.app_key = DEMO_APP_KEY
        else:
            if not self.database_url:
                raise ValueError("DATABASE_URL is required")
            if not (
                self.database_url.startswith("postgresql://")
                or self.database_url.startswith("postgres://")
                or self.database_url.startswith("postgresql+psycopg://")
            ):
                raise ValueError("DATABASE_URL must be a PostgreSQL URL (postgresql://)")
            if not self.app_key:
                raise ValueError("APP_KEY is required")
        try:
            Fernet(self.app_key.encode("ascii"))
        except (ValueError, TypeError) as exc:
            raise ValueError("APP_KEY must be a valid Fernet key") from exc
        # Validate allowlists eagerly so misconfiguration fails at startup.
        parse_id_list(self.plex_admin_ids)
        parse_id_list(self.plex_member_ids)
        return self

    @property
    def plex_admin_id_set(self) -> frozenset[int]:
        return frozenset(parse_id_list(self.plex_admin_ids))

    @property
    def plex_member_id_set(self) -> frozenset[int]:
        return frozenset(parse_id_list(self.plex_member_ids))

    @property
    def plex_eligible_ids(self) -> frozenset[int]:
        """Admin and member allowlists combined."""
        return self.plex_admin_id_set | self.plex_member_id_set

    @property
    def public_origin(self) -> str:
        return normalize_origin(self.public_base_url)

    @property
    def cookie_secure(self) -> bool:
        return self.public_base_url.lower().startswith("https://")

    @property
    def bootstrap_configured(self) -> bool:
        return bool(self.bootstrap_username and self.bootstrap_password)

    @property
    def trusted_proxy_ip_list(self) -> tuple[str, ...]:
        return parse_proxy_list(self.trusted_proxy_ips)


def load_settings() -> Settings:
    """Load settings from the current environment."""
    return Settings()
