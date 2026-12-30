"""TIDAL source provider, token storage helpers and admin PKCE flow."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx
from requests import PreparedRequest, Response
from requests.adapters import BaseAdapter, HTTPAdapter
from sqlalchemy import select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from tidalapi.album import Album
from tidalapi.artist import Artist
from tidalapi.exceptions import ObjectNotFound, TooManyRequests
from tidalapi.media import Quality, VideoQuality
from tidalapi.session import Config
from tidalapi.session import Session as TidalSession

from musicbuddy.core import limiter, settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.fetch import FetchRejected, fetch_bytes, stream_to_file
from musicbuddy.core.limiter import Throttle
from musicbuddy.core.security import decrypt_secret, encrypt_secret, utcnow
from musicbuddy.db.music import Link
from musicbuddy.providers.tidal.matching import (
    ARTIST_SEARCH_LIMIT,
    ArtistNameMatch,
    artist_page,
    artist_search_query,
    match_artist_rows,
)

DOWNLOAD_LINK_KEY = "tidal:download"
PERSONAL_LINK_PREFIX = "tidal:personal:"
PENDING_LINK_PREFIX = "tidal:pending:"

TIDAL_AUTH_URL = "https://login.tidal.com/authorize"
TIDAL_TOKEN_URL = "https://auth.tidal.com/v1/oauth2/token"
TIDAL_PKCE_REDIRECT_URI = "https://tidal.com/android/login/auth"
TIDAL_REDIRECT_ORIGIN = "https://tidal.com"
TIDAL_OAUTH_SCOPES = "user.read collection.read"

# tidalapi stream manifests on the session API point at TIDAL's audio CDN
# hosts (for example sp-pr-fa.audio.tidal.com, sp-ad-cf.audio.tidal.com) and
# tidalapi itself builds media URLs on resources.tidal.com.
TIDAL_CDN_HOSTS = ("audio.tidal.com", "resources.tidal.com")
TIDAL_TRACK_MAX_BYTES = 2 * 1024 * 1024 * 1024
TIDAL_TOKEN_LOCK_KEY = 727276
TIDAL_SOURCE_LOCK_TIMEOUT_SECONDS = 5.0


class _WebDeadline:
    """A cumulative wall-clock deadline for one bounded web request."""

    def __init__(self, seconds: float) -> None:
        self._seconds = max(float(seconds), 0.0)
        self._started = time.monotonic()
        self.wall = utcnow() + timedelta(seconds=self._seconds)

    def remaining(self) -> float:
        return max(0.0, self._seconds - (time.monotonic() - self._started))

    def blocked(self) -> limiter.ProviderBlocked:
        return limiter.ProviderBlocked(limiter.TIDAL_PROVIDER, self.wall)
_ALBUM_TRACK_PAGE_SIZE = 100
_DISCOGRAPHY_PAGE_SIZE = 100

_LOSSLESS_QUALITIES = {"LOSSLESS", "HI_RES_LOSSLESS", "FLAC", "ALAC"}
_LOSSLESS_CODECS = {"FLAC", "ALAC"}
_IMMERSIVE_TAGS = {"DOLBY_ATMOS", "ATMOS", "SONY_360RA", "360RA", "AC4", "360"}
_DELUXE_TOKENS = (
    "deluxe",
    "expanded",
    "edition",
    "bonus",
    "anniversary",
)
_QUALITY_RANK = {
    "HIGH": 0,
    "LOSSLESS": 1,
    "HI_RES_LOSSLESS": 2,
}
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_WIMP_LINK_RE = re.compile(
    r"\[wimpLink\b[^\]]*\](.*?)\[/wimpLink\]", re.IGNORECASE | re.DOTALL
)
_WIMP_TAG_RE = re.compile(r"\[/?wimpLink\b[^\]]*\]", re.IGNORECASE)


class TidalProviderError(RuntimeError):
    """Raised when TIDAL cannot complete a provider operation."""

    status_code: int | None

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(message)


class TidalStreamError(TidalProviderError):
    """Raised when a TIDAL stream cannot be safely downloaded."""


class TidalNotLinkedError(TidalProviderError):
    """Raised when the TIDAL download account has not been linked."""


@runtime_checkable
class SourceProvider(Protocol):
    """Provider interface for TIDAL catalog and audio source operations."""

    def search(self, q: str) -> dict[str, Any]: ...

    def discography(
        self,
        artist_id: str,
        *,
        on_page: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]: ...

    def album(self, album_id: str) -> dict[str, Any]: ...

    def download(
        self,
        track_id: str,
        target: Path,
        *,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None: ...

    def resolve_artist(self, name: str, mbid: str | None = None) -> str | None: ...

    def match_artist_name(
        self, name: str, mbid: str | None = None
    ) -> ArtistNameMatch: ...

    def similar_artists(
        self, artist_tidal_id: str, limit: int = 50
    ) -> list[dict[str, Any]]: ...

    def artist_details(
        self,
        artist_tidal_id: str,
        *,
        top_tracks_limit: int = 5,
        include_bio: bool = False,
    ) -> dict[str, Any] | None: ...

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None: ...


def personal_link_key(user_id: int) -> str:
    return f"{PERSONAL_LINK_PREFIX}{user_id}"


def pending_link_key(kind: str, user_id: int, session_hash: str) -> str:
    return f"{PENDING_LINK_PREFIX}{kind}:{user_id}:{session_hash}"


def encode_tokens(tokens: Mapping[str, Any], settings: Settings) -> str:
    """Serialize and encrypt a token mapping for the Link.secret column."""
    payload = json.dumps(dict(tokens), separators=(",", ":"), sort_keys=True)
    return encrypt_secret(payload, settings.app_key)


def decode_tokens(secret: str, settings: Settings) -> dict[str, Any]:
    """Decrypt a Link.secret value into a token mapping."""
    try:
        raw = decrypt_secret(secret, settings.app_key)
        data = json.loads(raw)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise TidalProviderError("Unable to read TIDAL credentials") from exc
    if not isinstance(data, dict):
        raise TidalProviderError("Invalid TIDAL credentials")
    return data


def token_expiry_iso(expiry: Any) -> str | None:
    if expiry is None:
        return None
    if isinstance(expiry, datetime):
        value = expiry if expiry.tzinfo is not None else expiry.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    text = str(expiry).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def expiry_from_now(expires_in: Any) -> str | None:
    try:
        seconds = int(expires_in)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return (utcnow() + timedelta(seconds=seconds)).astimezone(UTC).isoformat()


def expiry_is_expired(expiry: Any, *, margin_seconds: int = 60) -> bool:
    if not expiry:
        return False
    text = str(expiry).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed <= utcnow() + timedelta(seconds=margin_seconds)


def tokens_from_tidal_session(session: Any) -> dict[str, Any]:
    """Extract a JSON-serializable token payload from a tidalapi Session."""
    tokens: dict[str, Any] = {
        "token_type": str(getattr(session, "token_type", None) or "Bearer"),
        "access_token": str(getattr(session, "access_token", None) or ""),
        "refresh_token": str(getattr(session, "refresh_token", None) or ""),
        "expiry_time": token_expiry_iso(getattr(session, "expiry_time", None)),
        "is_pkce": bool(getattr(session, "is_pkce", True)),
    }
    session_id = getattr(session, "session_id", None)
    if session_id:
        tokens["session_id"] = str(session_id)
    country_code = getattr(session, "country_code", None)
    if country_code:
        tokens["country_code"] = str(country_code)
    return tokens


def _token_identity(tokens: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        tokens.get("token_type"),
        tokens.get("access_token"),
        tokens.get("refresh_token"),
        tokens.get("expiry_time"),
        tokens.get("is_pkce"),
    )


def _apply_tokens_to_session(session: Any, tokens: Mapping[str, Any]) -> None:
    """Reload token fields on a tidalapi session from stored credentials."""
    session.token_type = str(tokens.get("token_type") or "Bearer")
    session.access_token = str(tokens.get("access_token") or "")
    session.refresh_token = tokens.get("refresh_token") or None
    expiry = tokens.get("expiry_time")
    if isinstance(expiry, str) and expiry.strip():
        try:
            expiry = datetime.fromisoformat(expiry.strip().replace("Z", "+00:00"))
        except ValueError:
            pass
    session.expiry_time = expiry
    session.is_pkce = bool(tokens.get("is_pkce", True))
    session_id = tokens.get("session_id")
    if session_id:
        session.session_id = str(session_id)
    country_code = tokens.get("country_code")
    if country_code:
        session.country_code = str(country_code)


_DEFAULT_TIDAL_TIMEOUT: tuple[float, float] = (10.0, 30.0)


def _deadline_http_timeout(
    timeout: float | tuple[float | None, float | None] | None,
    deadline: _WebDeadline | None,
) -> float | tuple[float | None, float | None] | None:
    if deadline is None:
        return timeout
    remaining = max(deadline.remaining(), 0.5)
    configured = _DEFAULT_TIDAL_TIMEOUT if timeout is None else timeout
    if isinstance(configured, tuple):
        connect, read = configured
        return (
            remaining if connect is None else min(float(connect), remaining),
            remaining if read is None else min(float(read), remaining),
        )
    return min(float(configured), remaining)


class _TimeoutHTTPAdapter(HTTPAdapter):
    """Requests adapter applying a default connect/read timeout when omitted."""

    def __init__(
        self,
        inner: BaseAdapter | None = None,
        *,
        timeout: tuple[float, float] = _DEFAULT_TIDAL_TIMEOUT,
    ) -> None:
        self._inner = inner
        self._default_timeout = timeout
        super().__init__()

    def send(
        self,
        request: PreparedRequest,
        stream: bool = False,
        timeout: float | tuple[float | None, float | None] | None = None,
        verify: bool | str = True,
        cert: str | tuple[str, str] | None = None,
        proxies: dict[str, str] | None = None,
    ) -> Response:
        if timeout is None:
            timeout = self._default_timeout
        target = self._inner
        if target is not None:
            return target.send(
                request,
                stream=stream,
                timeout=timeout,
                verify=verify,
                cert=cert,
                proxies=proxies,
            )
        return super().send(
            request,
            stream=stream,
            timeout=timeout,
            verify=verify,
            cert=cert,
            proxies=proxies,
        )

    def close(self) -> None:
        if self._inner is not None:
            self._inner.close()
        super().close()


def _install_default_timeout(session: Any) -> bool:
    """Mount default-timeout adapters on a tidalapi session's requests session."""
    request_session = getattr(session, "request_session", None)
    mount = getattr(request_session, "mount", None)
    if request_session is None or not callable(mount):
        return False
    if getattr(request_session, "_musicbuddy_timeout_wrapped", False):
        return True
    adapters = getattr(request_session, "adapters", None)
    if adapters:
        for prefix, adapter in list(adapters.items()):
            if isinstance(adapter, _TimeoutHTTPAdapter):
                continue
            mount(prefix, _TimeoutHTTPAdapter(adapter))
    else:
        mount("http://", _TimeoutHTTPAdapter())
        mount("https://", _TimeoutHTTPAdapter())
    request_session._musicbuddy_timeout_wrapped = True
    return True


def _new_tidal_session() -> Any:
    config = Config(
        quality=Quality.hi_res_lossless.value,
        video_quality=VideoQuality.high.value,
        backoff=True,
    )
    session = TidalSession(config)
    _install_default_timeout(session)
    return session


def create_tidal_session(
    tokens: Mapping[str, Any],
    *,
    boundary: _LimiterBoundary | None = None,
) -> Any:
    """Create an authenticated tidalapi session from stored tokens."""
    access_token = str(tokens.get("access_token") or "")
    if not access_token:
        raise TidalProviderError("TIDAL access token is missing")
    session = _new_tidal_session()
    _install_default_timeout(session)
    if boundary is not None:
        _install_limiter_adapter(session, boundary)
    try:
        loaded = session.load_oauth_session(
            token_type=str(tokens.get("token_type") or "Bearer"),
            access_token=access_token,
            refresh_token=tokens.get("refresh_token") or None,
            expiry_time=tokens.get("expiry_time"),
            is_pkce=bool(tokens.get("is_pkce", True)),
        )
    except limiter.ProviderBlocked:
        raise
    except Exception as exc:
        raise TidalProviderError("Unable to load TIDAL session") from exc
    if not loaded:
        raise TidalProviderError("TIDAL session is not valid")
    return session


def validate_tidal_redirect(redirect: str) -> str:
    """Validate the pasted TIDAL PKCE redirect URL and return it trimmed."""
    value = redirect.strip()
    parts = urlsplit(value)
    origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    if parts.scheme.lower() != "https" or origin != TIDAL_REDIRECT_ORIGIN:
        raise TidalProviderError("Invalid TIDAL redirect origin")
    codes = parse_qs(parts.query).get("code")
    if not codes or not codes[0].strip():
        raise TidalProviderError("TIDAL redirect is missing an authorization code")
    return value


def begin_download_pkce(
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, str]:
    """Return the PKCE login URL and verifier data for the download account."""
    factory = session_factory or _new_tidal_session
    session = factory()
    try:
        url = str(session.pkce_login_url())
        config = session.config
        return {
            "url": url,
            "code_verifier": str(config.code_verifier),
            "client_unique_key": str(config.client_unique_key),
            "redirect_uri": str(config.pkce_uri_redirect),
        }
    except TidalProviderError:
        raise
    except Exception as exc:
        raise TidalProviderError("Unable to start TIDAL login") from exc


def complete_download_pkce(
    *,
    code_verifier: str,
    client_unique_key: str,
    redirect_uri: str,
    redirect: str,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Exchange a pasted TIDAL redirect for tokens using the stored PKCE verifier."""
    cleaned = validate_tidal_redirect(redirect)
    if not code_verifier:
        raise TidalProviderError("TIDAL login verifier is missing")
    factory = session_factory or _new_tidal_session
    session = factory()
    try:
        config = session.config
        config.code_verifier = code_verifier
        config.client_unique_key = client_unique_key
        config.pkce_uri_redirect = redirect_uri or TIDAL_PKCE_REDIRECT_URI
        token_json = session.pkce_get_auth_token(cleaned)
        if not isinstance(token_json, dict):
            raise TidalProviderError("Invalid TIDAL token response")
        session.process_auth_token(token_json, is_pkce_token=True)
        return tokens_from_tidal_session(session)
    except TidalProviderError:
        raise
    except Exception as exc:
        raise TidalProviderError("TIDAL login could not be completed") from exc


def _apply_lock_timeout(
    db: Session,
    deadline: _WebDeadline | None,
    *,
    use_default: bool = False,
) -> None:
    if deadline is None:
        if not use_default:
            return
        seconds = max(TIDAL_SOURCE_LOCK_TIMEOUT_SECONDS, 0.001)
    else:
        remaining = deadline.remaining()
        if remaining <= 0:
            raise deadline.blocked()
        seconds = min(
            max(remaining, 0.001),
            max(TIDAL_SOURCE_LOCK_TIMEOUT_SECONDS, 0.001),
        )
    timeout_ms = max(1, math.ceil(seconds * 1000))
    db.execute(
        text("SELECT set_config('lock_timeout', :timeout, true)"),
        {"timeout": f"{timeout_ms}ms"},
    )


def _is_lock_timeout_error(exc: DBAPIError) -> bool:
    original = getattr(exc, "orig", None)
    for attribute in ("sqlstate", "pgcode"):
        if getattr(original, attribute, None) == "55P03":
            return True
    return False


def _raise_lock_timeout(
    deadline: _WebDeadline | None,
    *,
    use_default: bool = False,
) -> None:
    if deadline is not None:
        raise deadline.blocked() from None
    seconds = TIDAL_SOURCE_LOCK_TIMEOUT_SECONDS if use_default else 0.0
    raise limiter.ProviderBlocked(
        limiter.TIDAL_PROVIDER, utcnow() + timedelta(seconds=seconds)
    ) from None


def _install_locked_token_refresh(
    session: Any,
    *,
    db_engine: Any,
    link_id: int,
    settings: Settings,
    state: dict[str, Any],
    on_change: Callable[[], None] | None = None,
    deadline: _WebDeadline | None = None,
) -> None:
    """Serialize tidalapi token refreshes across processes with the shared lock."""
    original = getattr(session, "token_refresh", None)
    if not callable(original):
        return

    def locked_token_refresh(refresh_token: str) -> bool:
        with Session(db_engine) as refresh_db:
            _apply_lock_timeout(refresh_db, deadline)
            try:
                refresh_db.execute(
                    text("SELECT pg_advisory_lock(:key)"),
                    {"key": TIDAL_TOKEN_LOCK_KEY},
                )
            except DBAPIError as exc:
                if _is_lock_timeout_error(exc):
                    _raise_lock_timeout(deadline)
                raise
            try:
                link = refresh_db.scalar(select(Link).where(Link.id == link_id))
                if link is None:
                    raise TidalProviderError("TIDAL link was removed")
                stored_secret = link.secret
                stored = decode_tokens(stored_secret, settings)
                current = tokens_from_tidal_session(session)
                if _token_identity(stored) != _token_identity(current):
                    state["expected_secret"] = stored_secret
                    _apply_tokens_to_session(session, stored)
                    if on_change is not None:
                        on_change()
                    return True
                refresh_db.rollback()
                refreshed = original(refresh_token)
                if not refreshed:
                    return False
                new_tokens = tokens_from_tidal_session(session)
                _apply_lock_timeout(refresh_db, deadline)
                try:
                    token_link = refresh_db.scalar(
                        select(Link).where(Link.id == link_id).with_for_update()
                    )
                except DBAPIError as exc:
                    if _is_lock_timeout_error(exc):
                        _raise_lock_timeout(deadline)
                    raise
                if token_link is None:
                    raise TidalProviderError("TIDAL link was removed")
                if token_link.secret != state["expected_secret"]:
                    stored = decode_tokens(token_link.secret, settings)
                    state["expected_secret"] = token_link.secret
                    _apply_tokens_to_session(session, stored)
                    if on_change is not None:
                        on_change()
                    return True
                encoded = encode_tokens(new_tokens, settings)
                token_link.secret = encoded
                refresh_db.add(token_link)
                refresh_db.commit()
                state["expected_secret"] = encoded
                if on_change is not None:
                    on_change()
                return True
            finally:
                refresh_db.rollback()
                refresh_db.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": TIDAL_TOKEN_LOCK_KEY},
                )
                refresh_db.commit()

    session.token_refresh = locked_token_refresh


def source_for(
    db: Session,
    settings: Settings,
    max_wait: float | None = None,
) -> SourceProvider:
    """Build a concrete source provider using the linked download account only."""
    engine = db.get_bind()
    app_settings = settings_store.load(db)
    db_engine = getattr(engine, "engine", engine)
    deadline = _WebDeadline(max_wait) if max_wait is not None else None
    boundary = _LimiterBoundary(engine, app_settings, deadline=deadline)
    lock_held = False
    with Session(db_engine) as lock_db:
        _apply_lock_timeout(lock_db, deadline, use_default=True)
        try:
            lock_db.execute(
                text("SELECT pg_advisory_lock(:key)"), {"key": TIDAL_TOKEN_LOCK_KEY}
            )
        except DBAPIError as exc:
            if _is_lock_timeout_error(exc):
                _raise_lock_timeout(deadline, use_default=True)
            raise
        try:
            link = db.scalar(select(Link).where(Link.key == DOWNLOAD_LINK_KEY))
            if link is None:
                raise TidalNotLinkedError("TIDAL download account is not linked")
            link_id = link.id
            token_state: dict[str, Any] = {"expected_secret": link.secret}
            stored_tokens = decode_tokens(link.secret, settings)
            stored_identity = _token_identity(stored_tokens)
            session = create_tidal_session(stored_tokens, boundary=boundary)
            current = tokens_from_tidal_session(session)

            def persist(new_tokens: dict[str, Any]) -> None:
                with Session(db_engine) as token_db:
                    _apply_lock_timeout(token_db, deadline)
                    try:
                        if not lock_held:
                            token_db.execute(
                                text("SELECT pg_advisory_xact_lock(:key)"),
                                {"key": TIDAL_TOKEN_LOCK_KEY},
                            )
                        token_link = token_db.scalar(
                            select(Link).where(Link.id == link_id).with_for_update()
                        )
                    except DBAPIError as exc:
                        if _is_lock_timeout_error(exc):
                            _raise_lock_timeout(deadline)
                        raise
                    if token_link is None:
                        raise TidalProviderError("TIDAL link was removed")
                    if token_link.secret != token_state["expected_secret"]:
                        stored = decode_tokens(token_link.secret, settings)
                        token_state["expected_secret"] = token_link.secret
                        _apply_tokens_to_session(session, stored)
                        return
                    encoded = encode_tokens(new_tokens, settings)
                    token_link.secret = encoded
                    token_db.add(token_link)
                    token_db.commit()
                    token_state["expected_secret"] = encoded

            lock_held = True
            try:
                # Compare against the tokens stored in the DB Link, including any
                # rotation tidalapi performed inside load_oauth_session.
                if _token_identity(current) != stored_identity:
                    persist(current)
            finally:
                lock_held = False
            provider = TidalSourceProvider(
                session,
                persist=persist,
                engine=engine,
                app_settings=app_settings,
                max_wait=max_wait,
                deadline=deadline,
            )
            _install_locked_token_refresh(
                session,
                db_engine=db_engine,
                link_id=link_id,
                settings=settings,
                state=token_state,
                on_change=provider._sync_token_identity,
                deadline=deadline,
            )
            return provider
        finally:
            lock_db.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": TIDAL_TOKEN_LOCK_KEY}
            )


def _mget(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _plain_bio(value: Any) -> str | None:
    text = _text(value)
    if not text.strip():
        return None
    cleaned = _WIMP_LINK_RE.sub(lambda match: match.group(1), text)
    cleaned = _WIMP_TAG_RE.sub("", cleaned).strip()
    return cleaned or None


def _date_string(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if hasattr(value, "isoformat") and not isinstance(value, str):
        try:
            return str(value.isoformat())
        except Exception:
            return None
    text = _text(value).strip()
    if not text:
        return None
    match = _ISO_DATE_RE.match(text)
    if match:
        return match.group(0)
    return text


def _year_from_date(date_value: str | None) -> int | None:
    if not date_value:
        return None
    try:
        return int(date_value[:4])
    except ValueError:
        return None


def _normalize_kind(value: Any) -> str:
    raw = _text(value).strip().lower()
    if not raw:
        return "album"
    if "singles" in raw and "ep" in raw:
        return "single"
    mapping = {
        "album": "album",
        "ep": "ep",
        "single": "single",
        "compilation": "compilation",
        "live": "live",
        "remix": "remix",
    }
    return mapping.get(raw, raw)


def _cover_url(album: Any) -> str | None:
    raw_cover = _mget(album, "cover", None)
    if not raw_cover:
        return None
    cover_text = _text(raw_cover).strip()
    if not cover_text:
        return None
    if cover_text.startswith("https://") or cover_text.startswith("http://"):
        return cover_text
    image_fn = _mget(album, "image", None)
    if callable(image_fn):
        try:
            image = str(image_fn(640))
        except TypeError:
            try:
                image = str(image_fn())
            except Exception:
                image = ""
        except Exception:
            image = ""
        if image:
            return image
    return f"https://resources.tidal.com/images/{cover_text.replace('-', '/')}/640x640.jpg"


def _artist_pair(artist: Any) -> tuple[str, str]:
    if artist is None:
        return "", ""
    if isinstance(artist, str):
        return artist, ""
    return _text(_mget(artist, "name", "")), _text(_mget(artist, "id", ""))


def _primary_artist(obj: Any) -> tuple[str, str]:
    artist = _mget(obj, "artist", None)
    artists = _mget(obj, "artists", None) or []
    if artist is None and isinstance(artists, list) and artists:
        artist = artists[0]
    return _artist_pair(artist)


def _album_date(album: Any) -> str | None:
    raw_date = (
        _mget(album, "release_date", None)
        or _mget(album, "tidal_release_date", None)
        or _mget(album, "available_release_date", None)
        or _mget(album, "date", None)
    )
    return _date_string(raw_date)


def _album_explicit(album: Any) -> bool:
    value = _mget(album, "explicit", False)
    return bool(value)


def _album_immersive(album: Any) -> bool:
    modes = _mget(album, "audio_modes", None) or []
    tags = _mget(album, "media_metadata_tags", None) or []
    for item in [*list(modes), *list(tags)]:
        value = _text(item).upper()
        if value in _IMMERSIVE_TAGS and value != "360":
            return True
        if "ATMOS" in value or "360" in value:
            return True
    return False


def _album_deluxe(album: Any) -> bool:
    title = _text(_mget(album, "name", None) or _mget(album, "title", None)).lower()
    version = _text(_mget(album, "version", None)).lower()
    combined = f"{title} {version}"
    return any(token in combined for token in _DELUXE_TOKENS)


def _normalize_quality_token(value: Any) -> str | None:
    text_value = _text(value).strip().upper()
    if not text_value:
        return None
    if "HI_RES" in text_value or "HIRES" in text_value or "HI-RES" in text_value:
        return "HI_RES_LOSSLESS"
    if "LOSSLESS" in text_value or "FLAC" in text_value or "ALAC" in text_value:
        return "LOSSLESS"
    if text_value in ("HIGH", "LOW", "AAC", "MP3", "MP4A"):
        return "HIGH"
    return None


def _album_quality(album: Any) -> str:
    candidates: list[str] = []
    for name in ("audio_quality", "quality"):
        normalized = _normalize_quality_token(_mget(album, name, None))
        if normalized:
            candidates.append(normalized)
    tags = _mget(album, "media_metadata_tags", None) or []
    for tag in list(tags):
        normalized = _normalize_quality_token(tag)
        if normalized:
            candidates.append(normalized)
    if not candidates:
        return "HIGH"
    return max(candidates, key=lambda item: _QUALITY_RANK[item])


def _advertised_track_count(album: Any) -> int | None:
    for name in ("number_of_tracks", "num_tracks", "numberOfTracks", "track_count"):
        raw = _mget(album, name, None)
        if raw in (None, -1):
            continue
        if isinstance(raw, bool):
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value >= 0:
            return value
    return None


def _album_ranking(album: Any) -> dict[str, Any]:
    return {
        "explicit": _album_explicit(album),
        "quality": _album_quality(album),
        "immersive": _album_immersive(album),
        "deluxe": _album_deluxe(album),
        "track_count": _advertised_track_count(album) or 0,
        "date": _album_date(album),
    }


def _album_barcode(album: Any) -> str | None:
    value = _mget(album, "upc", None)
    if value in (None, "", -1, 0):
        value = _mget(album, "barcode", None)
    if value in (None, "", -1, 0):
        value = _mget(album, "universal_product_number", None)
    if value in (None, "", -1, 0):
        return None
    return _text(value)


def album_summary(album: Any) -> dict[str, Any]:
    """Convert a tidalapi album into the catalog summary shape."""
    artist_name, artist_id = _primary_artist(album)
    return {
        "id": _text(_mget(album, "id", "")),
        "title": _text(_mget(album, "name", None) or _mget(album, "title", None)),
        "artist": artist_name,
        "artist_id": artist_id,
        "cover": _cover_url(album),
        "date": _album_date(album),
        "kind": _normalize_kind(_mget(album, "type", None) or _mget(album, "kind", None)),
    }


def _album_tracks(album: Any) -> list[Any]:
    tracks_attr = _mget(album, "tracks", None)
    advertised = _advertised_track_count(album)
    if callable(tracks_attr):
        collected: list[Any] = []
        offset = 0
        paged = True
        while True:
            if advertised is not None and len(collected) >= advertised:
                break
            try:
                page = tracks_attr(limit=_ALBUM_TRACK_PAGE_SIZE, offset=offset)
            except limiter.ProviderBlocked:
                raise
            except TypeError:
                if offset > 0:
                    break
                # Lightweight test doubles may only expose tracks().
                paged = False
                try:
                    page = tracks_attr()
                except limiter.ProviderBlocked:
                    raise
                except Exception as exc:
                    raise TidalProviderError("Unable to load TIDAL album tracks") from exc
            except Exception as exc:
                raise TidalProviderError("Unable to load TIDAL album tracks") from exc
            page_rows = list(page or [])
            if not page_rows:
                break
            collected.extend(page_rows)
            offset += len(page_rows)
            if not paged:
                break
            if advertised is not None and len(collected) >= advertised:
                break
            if advertised is None and len(page_rows) < _ALBUM_TRACK_PAGE_SIZE:
                break
        tracks = collected
    elif isinstance(tracks_attr, list):
        tracks = tracks_attr
    else:
        tracks = []
    return list(tracks or [])


def _track_artist_names(track: Any, fallback: str) -> tuple[str, list[str]]:
    raw_artists = _mget(track, "artists", None) or []
    names: list[str] = []
    if isinstance(raw_artists, list):
        for artist in raw_artists:
            name, _ = _artist_pair(artist)
            if name:
                names.append(name)
    primary, _ = _primary_artist(track)
    if not primary and names:
        primary = names[0]
    if not names and primary:
        names.append(primary)
    if not primary:
        primary = fallback
    return primary, names


def album_detail(album: Any, tracks: list[Any] | None = None) -> dict[str, Any]:
    """Convert a tidalapi album and its tracks into the full detail shape."""
    if tracks is None:
        tracks = _album_tracks(album)
    summary = album_summary(album)
    fallback_artist = _text(summary["artist"])
    discs_raw = _mget(album, "num_volumes", None)
    try:
        discs = int(discs_raw) if discs_raw not in (None, -1) else 0
    except (TypeError, ValueError):
        discs = 0
    track_rows: list[dict[str, Any]] = []
    max_disc = 1
    for track in tracks:
        artist_name, artist_names = _track_artist_names(track, fallback_artist)
        try:
            disc = int(_mget(track, "volume_num", None) or _mget(track, "disc", None) or 1)
        except (TypeError, ValueError):
            disc = 1
        try:
            number = int(_mget(track, "track_num", None) or _mget(track, "track", None) or 1)
        except (TypeError, ValueError):
            number = 1
        max_disc = max(max_disc, disc)
        isrc_raw = _mget(track, "isrc", None)
        isrc = _text(isrc_raw).strip() if isrc_raw else None
        track_rows.append(
            {
                "id": _text(_mget(track, "id", "")),
                "title": _text(
                    _mget(track, "title", None) or _mget(track, "name", None)
                ),
                "artist": artist_name,
                "artists": artist_names,
                "disc": disc,
                "discs": discs or max_disc,
                "track": number,
                "isrc": isrc or None,
            }
        )
    if not discs:
        discs = max_disc
    for row in track_rows:
        row["discs"] = discs
    advertised_count = _advertised_track_count(album)
    if advertised_count is not None:
        track_count = advertised_count
        complete = len(track_rows) >= advertised_count
    else:
        track_count = len(track_rows)
        complete = True
    date_value = summary["date"]
    year_raw = _mget(album, "year", None)
    try:
        year = int(year_raw) if year_raw is not None else None
    except (TypeError, ValueError):
        year = None
    if year is None:
        year = _year_from_date(date_value)
    detail = dict(summary)
    detail.update(
        {
            "year": year,
            "barcode": _album_barcode(album),
            "explicit": _album_explicit(album),
            "quality": _album_quality(album),
            "immersive": _album_immersive(album),
            "deluxe": _album_deluxe(album),
            "track_count": track_count,
            "complete": complete,
            "tracks": track_rows,
        }
    )
    return detail


def oauth_pkce_pair() -> tuple[str, str]:
    """Return a fresh OAuth PKCE code verifier and S256 challenge."""
    verifier = base64.urlsafe_b64encode(os.urandom(48)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_personal_auth_url(
    settings: Settings,
    *,
    state: str,
    code_challenge: str,
) -> str:
    redirect_uri = f"{settings.public_base_url}/auth/tidal/callback"
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.tidal_client_id,
            "redirect_uri": redirect_uri,
            "scope": TIDAL_OAUTH_SCOPES,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{TIDAL_AUTH_URL}?{query}"


def exchange_personal_code(
    settings: Settings,
    *,
    code: str,
    code_verifier: str,
    client: httpx.Client | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Exchange an official TIDAL OAuth code for tokens using httpx."""
    redirect_uri = f"{settings.public_base_url}/auth/tidal/callback"
    data: dict[str, str] = {
        "grant_type": "authorization_code",
        "client_id": settings.tidal_client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if settings.tidal_client_secret:
        data["client_secret"] = settings.tidal_client_secret
    owns = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        response = http.post(TIDAL_TOKEN_URL, data=data)
    except httpx.HTTPError as exc:
        raise TidalProviderError("TIDAL token exchange failed") from exc
    finally:
        if owns:
            http.close()
    if response.status_code < 200 or response.status_code >= 300:
        raise TidalProviderError(
            f"TIDAL token exchange failed with status {response.status_code}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise TidalProviderError("Invalid TIDAL token response") from exc
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise TidalProviderError("Invalid TIDAL token response")
    tokens: dict[str, Any] = {
        "token_type": _text(payload.get("token_type") or "Bearer"),
        "access_token": _text(payload["access_token"]),
        "refresh_token": _text(payload.get("refresh_token") or ""),
        "expiry_time": expiry_from_now(payload.get("expires_in")),
        "is_pkce": True,
    }
    if payload.get("scope"):
        tokens["scope"] = _text(payload["scope"])
    return tokens


def refresh_personal_tokens(
    settings: Settings,
    tokens: Mapping[str, Any],
    *,
    client: httpx.Client | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Refresh official TIDAL OAuth tokens, preserving the rotated refresh token."""
    refresh_token = _text(tokens.get("refresh_token"))
    if not refresh_token:
        raise TidalProviderError("TIDAL refresh token is missing")
    data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": settings.tidal_client_id,
    }
    if settings.tidal_client_secret:
        data["client_secret"] = settings.tidal_client_secret
    owns = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        response = http.post(TIDAL_TOKEN_URL, data=data)
    except httpx.HTTPError as exc:
        raise TidalProviderError("TIDAL token refresh failed") from exc
    finally:
        if owns:
            http.close()
    if response.status_code < 200 or response.status_code >= 300:
        raise TidalProviderError(
            f"TIDAL token refresh failed with status {response.status_code}",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise TidalProviderError("Invalid TIDAL token response") from exc
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise TidalProviderError("Invalid TIDAL token response")
    updated = dict(tokens)
    updated["token_type"] = _text(payload.get("token_type") or tokens.get("token_type") or "Bearer")
    updated["access_token"] = _text(payload["access_token"])
    if payload.get("refresh_token"):
        updated["refresh_token"] = _text(payload["refresh_token"])
    updated["expiry_time"] = expiry_from_now(payload.get("expires_in"))
    updated["is_pkce"] = True
    if payload.get("scope"):
        updated["scope"] = _text(payload["scope"])
    return updated


def _parse_retry_after(raw: Any) -> float | None:
    if raw is None:
        return None
    text_value = str(raw).strip()
    if not text_value:
        return None
    try:
        return max(0.0, float(text_value))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(text_value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return max(0.0, (parsed - utcnow()).total_seconds())
    except (TypeError, ValueError):
        return None


def _http_error_details(exc: BaseException) -> tuple[int, float | None] | None:
    """Extract an HTTP status and Retry-After from tidalapi/requests exceptions."""
    candidates: list[Any] = [exc]
    response = getattr(exc, "response", None)
    if response is None:
        response = getattr(exc, "__cause__", None)
        response = getattr(response, "response", None)
    if response is not None:
        candidates.append(response)
        status = getattr(response, "status_code", None)
        if isinstance(status, int):
            headers = getattr(response, "headers", None)
            retry_after: float | None = None
            if headers:
                raw = None
                try:
                    raw = headers.get("Retry-After") or headers.get("retry-after")
                except AttributeError:
                    raw = None
                retry_after = _parse_retry_after(raw)
            return status, retry_after
    for candidate in candidates:
        status = getattr(candidate, "status_code", None)
        if isinstance(status, int):
            return status, None
    return None


def _tidal_retry_after(exc: TooManyRequests) -> float | None:
    raw = getattr(exc, "retry_after", None)
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return value


def _provider_blocked_from_tidal_429(
    engine: Any | None,
    exc: TooManyRequests,
    started_at: datetime | None = None,
) -> limiter.ProviderBlocked:
    retry_after = _tidal_retry_after(exc)
    if engine is not None:
        until = limiter.record_response(
            engine,
            limiter.TIDAL_PROVIDER,
            429,
            retry_after=retry_after,
            request_started_at=started_at,
        )
        if until is None:
            delay = retry_after if retry_after is not None else 60.0
            until = utcnow() + timedelta(seconds=max(delay, 1.0))
    else:
        delay = retry_after if retry_after is not None else 60.0
        until = utcnow() + timedelta(seconds=max(delay, 0.0))
    return limiter.ProviderBlocked(limiter.TIDAL_PROVIDER, until)


class _LimiterBoundary:
    """Shared TIDAL pause/bucket/response accounting boundary."""

    def __init__(
        self,
        engine: Any | None,
        app_settings: Any | None = None,
        *,
        max_wait: float | None = None,
        deadline: _WebDeadline | None = None,
    ) -> None:
        self.engine = engine
        self.app_settings = app_settings
        self.max_wait = max_wait
        if deadline is None and max_wait is not None:
            deadline = _WebDeadline(max_wait)
        self._deadline = deadline

    def ensure_not_blocked(self) -> None:
        if self.engine is None:
            return
        db_engine = getattr(self.engine, "engine", self.engine)
        with Session(db_engine) as db:
            until = limiter.blocked_until(db, limiter.TIDAL_PROVIDER)
        if until is not None:
            raise limiter.ProviderBlocked(limiter.TIDAL_PROVIDER, until)

    def http_timeout(
        self,
        timeout: float | tuple[float | None, float | None] | None,
    ) -> float | tuple[float | None, float | None] | None:
        return _deadline_http_timeout(timeout, self._deadline)

    def admit(self, *, max_wait: float | None = None) -> None:
        self.ensure_not_blocked()
        if self.engine is not None and self.app_settings is not None:
            deadline = self._deadline
            if deadline is None and max_wait is not None:
                deadline = _WebDeadline(max_wait)
            if deadline is None:
                limiter.acquire(
                    self.engine,
                    limiter.TIDAL_API_HOST,
                    rate=float(self.app_settings.tidal_rps),
                    burst=int(self.app_settings.tidal_burst),
                )
            else:
                remaining = deadline.remaining()
                if remaining <= 0:
                    raise deadline.blocked()
                limiter.acquire(
                    self.engine,
                    limiter.TIDAL_API_HOST,
                    rate=float(self.app_settings.tidal_rps),
                    burst=int(self.app_settings.tidal_burst),
                    max_wait=remaining,
                )
            # A pause may have started while waiting for a bucket token.
            self.ensure_not_blocked()

    def record_http_response(
        self, status: int, retry_after: float | None, started_at: datetime
    ) -> None:
        if self.engine is None:
            return
        until = limiter.record_response(
            self.engine,
            limiter.TIDAL_PROVIDER,
            status,
            retry_after=retry_after,
            request_started_at=started_at,
        )
        if status == 429 or (500 <= status < 600 and retry_after is not None):
            if until is None:
                db_engine = getattr(self.engine, "engine", self.engine)
                with Session(db_engine) as db:
                    until = limiter.blocked_until(db, limiter.TIDAL_PROVIDER)
            if until is not None:
                raise limiter.ProviderBlocked(limiter.TIDAL_PROVIDER, until)


def _install_limiter_adapter(
    session: Any,
    boundary: _LimiterBoundary,
    max_wait: float | None = None,
) -> bool:
    request_session = getattr(session, "request_session", None)
    adapters = getattr(request_session, "adapters", None)
    mount = getattr(request_session, "mount", None)
    if request_session is None or adapters is None or not callable(mount):
        return False
    if getattr(request_session, "_musicbuddy_limiter_wrapped", False):
        return True
    for prefix, adapter in list(adapters.items()):
        mount(prefix, _LimiterAdapter(adapter, boundary, max_wait=max_wait))
    request_session._musicbuddy_limiter_wrapped = True
    return True


class _LimiterAdapter(BaseAdapter):
    """Requests adapter that applies shared TIDAL admission around each HTTP call."""

    def __init__(
        self,
        inner: BaseAdapter,
        boundary: _LimiterBoundary,
        max_wait: float | None = None,
    ) -> None:
        self._inner = inner
        self._boundary = boundary
        self._max_wait = max_wait

    def send(
        self,
        request: PreparedRequest,
        stream: bool = False,
        timeout: float | tuple[float | None, float | None] | None = None,
        verify: bool | str = True,
        cert: str | tuple[str, str] | None = None,
        proxies: dict[str, str] | None = None,
    ) -> Response:
        self._boundary.admit(max_wait=self._max_wait)
        effective_timeout = self._boundary.http_timeout(timeout)
        started_at = utcnow()
        response = self._inner.send(
            request,
            stream=stream,
            timeout=effective_timeout,
            verify=verify,
            cert=cert,
            proxies=proxies,
        )
        self._boundary.record_http_response(
            response.status_code,
            _parse_retry_after(
                response.headers.get("Retry-After") or response.headers.get("retry-after")
            ),
            started_at,
        )
        return response

    def close(self) -> None:
        self._inner.close()


class TidalSourceProvider:
    """Synchronous TIDAL source provider backed by a tidalapi Session."""

    def __init__(
        self,
        session: Any,
        *,
        persist: Callable[[dict[str, Any]], None] | None = None,
        http_client: httpx.Client | None = None,
        timeout: float = 30.0,
        chunk_size: int = 256 * 1024,
        engine: Any | None = None,
        app_settings: Any | None = None,
        max_wait: float | None = None,
        deadline: _WebDeadline | None = None,
    ) -> None:
        self._session = session
        self._persist = persist
        self._http_client = http_client
        self._timeout = timeout
        self._chunk_size = chunk_size
        self._engine = engine
        self._app_settings = app_settings
        self._boundary = _LimiterBoundary(
            engine, app_settings, max_wait=max_wait, deadline=deadline
        )
        self._token_identity = _token_identity(tokens_from_tidal_session(session))
        self._http_boundary = self._install_http_boundary() if engine is not None else False

    def _install_http_boundary(self) -> bool:
        return _install_limiter_adapter(self._session, self._boundary)

    def _ensure_not_blocked(self) -> None:
        self._boundary.ensure_not_blocked()

    def _admit(self) -> None:
        self._boundary.admit()

    def _record_http_response(
        self, status: int, retry_after: float | None, started_at: datetime
    ) -> None:
        self._boundary.record_http_response(status, retry_after, started_at)

    def _sync_token_identity(self) -> None:
        self._token_identity = _token_identity(tokens_from_tidal_session(self._session))

    def _persist_changes(self) -> None:
        if self._persist is None:
            return
        current = tokens_from_tidal_session(self._session)
        identity = _token_identity(current)
        if identity != self._token_identity:
            self._persist(current)
            self._token_identity = _token_identity(tokens_from_tidal_session(self._session))

    def _call(
        self,
        operation: Callable[[], Any],
        *,
        reraise_not_found: bool = False,
        reraise_value_error: bool = False,
    ) -> Any:
        def handle_expected(exc: BaseException) -> None:
            if isinstance(exc, ObjectNotFound) and reraise_not_found:
                return
            if isinstance(exc, ValueError) and reraise_value_error:
                return
            if isinstance(exc, ObjectNotFound) and not reraise_not_found:
                raise TidalProviderError("TIDAL request failed") from exc
            if isinstance(exc, ValueError) and not reraise_value_error:
                raise TidalProviderError("TIDAL request failed") from exc

        if self._http_boundary:
            self._ensure_not_blocked()
            try:
                return operation()
            except limiter.ProviderBlocked:
                raise
            except TooManyRequests as exc:
                raise _provider_blocked_from_tidal_429(
                    self._engine, exc, None
                ) from None
            except (ObjectNotFound, ValueError) as exc:
                handle_expected(exc)
                raise
            except TidalProviderError:
                raise
            except Exception as exc:
                raise TidalProviderError("TIDAL request failed") from exc
        self._admit()
        started_at = utcnow()
        try:
            result = operation()
        except limiter.ProviderBlocked:
            raise
        except TooManyRequests as exc:
            raise _provider_blocked_from_tidal_429(
                self._engine, exc, started_at
            ) from None
        except (ObjectNotFound, ValueError) as exc:
            handle_expected(exc)
            raise
        except TidalProviderError:
            raise
        except Exception as exc:
            details = _http_error_details(exc)
            if details is not None and self._engine is not None:
                status, retry_after = details
                self._record_http_response(status, retry_after, started_at)
            raise TidalProviderError("TIDAL request failed") from exc
        if self._engine is not None:
            self._record_http_response(200, None, started_at)
        return result

    def search(self, q: str) -> dict[str, Any]:
        query = q.strip()
        if not query:
            return {"artists": [], "albums": []}
        try:
            result = self._call(
                lambda: self._session.search(
                    query, models=[Artist, Album]
                )
            )
            if not isinstance(result, Mapping):
                raise TidalProviderError("Invalid TIDAL search response")
            raw_artists = result.get("artists") or []
            raw_albums = result.get("albums") or []
            artists = []
            for artist in raw_artists:
                name, artist_id = _artist_pair(artist)
                artists.append({"id": artist_id, "name": name})
            albums = [album_summary(album) for album in raw_albums]
            return {"artists": artists, "albums": albums}
        finally:
            self._persist_changes()

    def _search_artist_result(self, query: str) -> Any:
        def operation() -> Any:
            request = getattr(self._session, "request", None)
            request_get = getattr(request, "request", None)
            convert_type = getattr(self._session, "convert_type", None)
            if callable(request_get) and callable(convert_type):
                # Raw search metadata keeps artists.totalNumberOfItems and topHit,
                # which pinned Session.search discards from its mapped result.
                response = request_get(
                    "GET",
                    "search",
                    params={
                        "query": query,
                        "limit": ARTIST_SEARCH_LIMIT,
                        "offset": 0,
                        "types": convert_type(Artist, "type"),
                    },
                )
                return response.json()
            return self._session.search(
                query,
                models=[Artist],
                limit=ARTIST_SEARCH_LIMIT,
                offset=0,
            )

        try:
            try:
                return self._call(operation, reraise_not_found=True)
            except ObjectNotFound:
                return None
        finally:
            self._persist_changes()

    def match_artist_name(
        self, name: str, mbid: str | None = None
    ) -> ArtistNameMatch:
        """Safely match all exact-name artist results to one valid TIDAL id."""
        query = artist_search_query(name)
        if not query:
            return ArtistNameMatch(None, "no_match")
        page = artist_page(self._search_artist_result(query))
        if page is None:
            return ArtistNameMatch(None, "incomplete")
        return match_artist_rows(
            page.rows,
            name,
            mbid,
            top_hits=page.top_hits,
            truncated=page.truncated,
        )

    def resolve_artist(self, name: str, mbid: str | None = None) -> str | None:
        """Resolve an artist name (and optional MBID) to a TIDAL artist id."""
        query = artist_search_query(name)
        if not query:
            return None
        page = artist_page(self._search_artist_result(query))
        if page is None:
            return None
        wanted_mbid = (mbid or "").strip().lower()
        if wanted_mbid:
            for item in page.rows:
                artist_id = _text(_mget(item, "id", "")).strip()
                if not artist_id:
                    continue
                candidate_mbid = _text(
                    _mget(item, "mbid", None) or _mget(item, "artist_mbid", None)
                ).strip()
                if candidate_mbid.lower() == wanted_mbid:
                    return artist_id
        if not page.rows:
            return None
        match = match_artist_rows(
            page.rows,
            name,
            mbid,
            top_hits=page.top_hits,
            require_top=True,
            strict_ids=False,
            truncated=page.truncated,
        )
        if match.reason != "matched":
            return None
        return match.tidal_id

    def similar_artists(
        self, artist_tidal_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Return TIDAL similar artists with rank-derived similarity (DIS-02)."""
        identifier = _text(artist_tidal_id).strip()
        if not identifier or limit <= 0:
            return []
        try:
            try:
                artist = self._call(
                    lambda: self._session.artist(identifier),
                    reraise_not_found=True,
                )
                rows = self._call(
                    lambda: artist.get_similar(),
                    reraise_not_found=True,
                )
            except ObjectNotFound:
                return []
        finally:
            self._persist_changes()
        row_list = list(rows or [])
        total = len(row_list)
        denominator = max(1, total - 1)
        results: list[dict[str, Any]] = []
        for rank, item in enumerate(row_list[:limit]):
            name, tidal_id = _artist_pair(item)
            name = name.strip()
            tidal_id = tidal_id.strip()
            if not name and not tidal_id:
                continue
            similarity = max(0.2, 1.0 - 0.8 * rank / denominator)
            raw_mbid = _mget(item, "mbid", None) or _mget(item, "artist_mbid", None)
            mbid = _text(raw_mbid).strip() or None
            results.append(
                {
                    "name": name,
                    "mbid": mbid,
                    "tidal_id": tidal_id or None,
                    "similarity": similarity,
                }
            )
        return results

    def artist_details(
        self,
        artist_tidal_id: str,
        *,
        top_tracks_limit: int = 5,
        include_bio: bool = False,
    ) -> dict[str, Any] | None:
        """Return TIDAL image, bio, top tracks and web URL for an artist (DIS-06)."""
        identifier = _text(artist_tidal_id).strip()
        if not identifier:
            return None
        try:
            try:
                artist = self._call(
                    lambda: self._session.artist(identifier),
                    reraise_not_found=True,
                )
            except ObjectNotFound:
                return None
            image: str | None = None
            try:
                raw_image = self._call(
                    lambda: artist.image(480),
                    reraise_not_found=True,
                    reraise_value_error=True,
                )
                image = _text(raw_image).strip() or None
            except (ValueError, ObjectNotFound):
                image = None
            bio: str | None = None
            if include_bio:
                try:
                    raw_bio = self._call(
                        lambda: artist.get_bio(),
                        reraise_not_found=True,
                    )
                except limiter.ProviderBlocked:
                    raise
                except Exception:
                    raw_bio = None
                bio = _plain_bio(raw_bio)
            top_tracks: list[dict[str, Any]] = []
            limit = max(0, top_tracks_limit)
            if limit > 0:
                try:
                    def top_tracks_operation() -> Any:
                        try:
                            return artist.get_top_tracks(limit=limit)
                        except TypeError:
                            return artist.get_top_tracks()

                    raw_tracks = self._call(
                        top_tracks_operation,
                        reraise_not_found=True,
                    )
                except ObjectNotFound:
                    raw_tracks = []
                for track in list(raw_tracks or [])[:limit]:
                    track_id = _text(_mget(track, "id", "")).strip()
                    title = _text(
                        _mget(track, "name", None) or _mget(track, "title", None)
                    ).strip()
                    if not track_id or not title:
                        continue
                    entry: dict[str, Any] = {
                        "id": track_id,
                        "name": title,
                        "title": title,
                        "url": f"https://tidal.com/browse/track/{track_id}",
                    }
                    album_title: str | None = None
                    raw_album = _mget(track, "album", None)
                    if isinstance(raw_album, str):
                        album_title = raw_album.strip() or None
                    elif isinstance(raw_album, Mapping):
                        album_title = (
                            _text(
                                raw_album.get("name")
                                or raw_album.get("title")
                            ).strip()
                            or None
                        )
                    elif raw_album is not None:
                        album_title = (
                            _text(
                                _mget(raw_album, "name", None)
                                or _mget(raw_album, "title", None)
                            ).strip()
                            or None
                        )
                    if album_title:
                        entry["album"] = album_title
                    raw_duration = _mget(track, "duration", None)
                    if raw_duration is not None and not isinstance(
                        raw_duration, bool
                    ):
                        try:
                            duration = int(raw_duration)
                        except (TypeError, ValueError):
                            duration = None
                        if duration is not None and duration >= 0:
                            entry["duration"] = duration
                    top_tracks.append(entry)
            name, tidal_id = _artist_pair(artist)
            raw_mbid = _mget(artist, "mbid", None) or _mget(artist, "artist_mbid", None)
            return {
                "name": name.strip(),
                "mbid": _text(raw_mbid).strip() or None,
                "tidal_id": tidal_id.strip() or identifier,
                "image": image,
                "bio": bio,
                "top_tracks": top_tracks,
                "tidal_url": f"https://tidal.com/browse/artist/{identifier}",
            }
        finally:
            self._persist_changes()

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """Pick the artist's most popular TIDAL album (DIS-07)."""
        identifier = _text(artist_tidal_id).strip()
        if not identifier:
            return None
        try:
            try:
                artist = self._call(
                    lambda: self._session.artist(identifier),
                    reraise_not_found=True,
                )
                albums = self._collect_artist_albums(
                    artist, ("get_albums",), on_page=on_page
                )
            except ObjectNotFound:
                return None
        finally:
            self._persist_changes()
        best: Any | None = None
        best_popularity: float | None = None
        best_date = ""
        for album in list(albums or []):
            kind = _normalize_kind(_mget(album, "type", None) or _mget(album, "kind", None))
            if kind != "album":
                continue
            raw_popularity = _mget(album, "popularity", None)
            if raw_popularity is None or isinstance(raw_popularity, bool):
                continue
            try:
                popularity = float(raw_popularity)
            except (TypeError, ValueError):
                continue
            if popularity == -1:
                continue
            release_date = _album_date(album) or ""
            if (
                best is None
                or best_popularity is None
                or popularity > best_popularity
                or (popularity == best_popularity and release_date > best_date)
            ):
                best = album
                best_popularity = popularity
                best_date = release_date
        if best is None or best_popularity is None:
            return None
        popularity_value: int | float
        if best_popularity.is_integer():
            popularity_value = int(best_popularity)
        else:
            popularity_value = best_popularity
        return {
            "tidal_id": _text(_mget(best, "id", "")).strip(),
            "title": _text(
                _mget(best, "name", None) or _mget(best, "title", None)
            ).strip(),
            "popularity": popularity_value,
        }

    def _fetch_album_page(
        self, artist: Any, method_name: str, offset: int
    ) -> tuple[list[Any], bool]:
        method = _mget(artist, method_name, None)
        if not callable(method):
            return [], False

        def operation() -> tuple[list[Any], bool]:
            try:
                page = method(limit=_DISCOGRAPHY_PAGE_SIZE, offset=offset)
            except TypeError:
                if offset > 0:
                    raise
                page = method()
                return list(page or []), False
            return list(page or []), True

        result = self._call(operation)
        if isinstance(result, tuple) and len(result) == 2:
            rows, paged = result
            return list(rows), bool(paged)
        return [], False

    def _collect_artist_albums(
        self,
        artist: Any,
        method_names: tuple[str, ...],
        on_page: Callable[[], None] | None = None,
    ) -> list[Any]:
        method_name = next(
            (name for name in method_names if callable(_mget(artist, name, None))), None
        )
        if method_name is None:
            return []
        collected: list[Any] = []
        seen_ids: set[str] = set()
        offset = 0
        while True:
            page, paged = self._fetch_album_page(artist, method_name, offset)
            if on_page is not None:
                on_page()
            if not page:
                break
            added = False
            for album in page:
                album_id = _text(_mget(album, "id", ""))
                if album_id and album_id in seen_ids:
                    continue
                if album_id:
                    seen_ids.add(album_id)
                collected.append(album)
                added = True
            offset += len(page)
            if not paged or not added:
                break
        return collected

    def discography(
        self,
        artist_id: str,
        *,
        on_page: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            artist = self._call(lambda: self._session.artist(artist_id))
            entries: list[tuple[Any, str | None]] = []
            for album in self._collect_artist_albums(
                artist, ("get_albums",), on_page=on_page
            ):
                entries.append((album, None))
            for album in self._collect_artist_albums(
                artist, ("get_ep_singles", "get_albums_ep_singles"), on_page=on_page
            ):
                entries.append((album, None))
            for album in self._collect_artist_albums(
                artist,
                ("get_other", "get_albums_other", "get_compilations"),
                on_page=on_page,
            ):
                entries.append((album, "compilation"))
            seen: set[str] = set()
            rows: list[dict[str, Any]] = []
            for album, forced_kind in entries:
                summary = album_summary(album)
                if summary["id"] in seen:
                    continue
                seen.add(summary["id"])
                summary.update(_album_ranking(album))
                if forced_kind is not None:
                    summary["kind"] = forced_kind
                rows.append(summary)
            return rows
        finally:
            self._persist_changes()

    def album(self, album_id: str) -> dict[str, Any]:
        try:
            album = self._call(lambda: self._session.album(album_id))
            tracks = _album_tracks(album)
            return album_detail(album, tracks)
        finally:
            self._persist_changes()

    def download(
        self,
        track_id: str,
        target: Path,
        *,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        destination = Path(target)
        throttle: Throttle | None = None
        if self._app_settings is not None:
            throttle = Throttle(float(self._app_settings.bandwidth_mb_s) * 1_000_000)
        try:
            track = self._call(lambda: self._session.track(track_id))
            stream = self._call(lambda: track.get_stream())
            manifest = self._call(lambda: stream.get_stream_manifest())
            self._validate_stream(stream, manifest)
            urls = self._stream_urls(manifest)
            is_mpd = bool(_mget(manifest, "is_mpd", False))
            if is_mpd:
                self._download_dash(
                    manifest,
                    urls,
                    destination,
                    throttle=throttle,
                    on_bytes=on_bytes,
                )
            else:
                self._download_direct(
                    urls[0], destination, throttle=throttle, on_bytes=on_bytes
                )
        finally:
            self._persist_changes()

    def _validate_stream(self, stream: Any, manifest: Any) -> None:
        quality = _text(_mget(stream, "audio_quality", None)).upper()
        codec_getter = _mget(manifest, "get_codecs", None)
        codec_raw: Any
        if callable(codec_getter):
            codec_raw = codec_getter()
        else:
            codec_raw = _mget(manifest, "codecs", None)
        codec = _text(codec_raw).upper()
        if quality and quality not in _LOSSLESS_QUALITIES:
            raise TidalStreamError(f"TIDAL stream is not lossless: {quality}")
        if codec and codec not in _LOSSLESS_CODECS:
            raise TidalStreamError(f"TIDAL stream codec is not lossless: {codec}")
        if not quality and not codec:
            raise TidalStreamError("TIDAL stream quality is unknown")
        encrypted = _mget(manifest, "is_encrypted", None)
        encryption_type = _mget(manifest, "encryption_type", None)
        encryption_key = _mget(manifest, "encryption_key", None)
        if encrypted:
            raise TidalStreamError("TIDAL stream is DRM encrypted")
        if encryption_type not in (None, "", "NONE") and _text(encryption_type).upper() != "NONE":
            raise TidalStreamError("TIDAL stream is DRM encrypted")
        if encryption_key:
            raise TidalStreamError("TIDAL stream is DRM encrypted")
        is_mpd = bool(_mget(manifest, "is_mpd", False))
        is_bts = bool(_mget(manifest, "is_bts", False))
        if not is_mpd and not is_bts:
            raise TidalStreamError("Unsupported TIDAL stream manifest format")

    def _stream_urls(self, manifest: Any) -> list[str]:
        urls_raw = _mget(manifest, "urls", None)
        if callable(urls_raw):
            urls_raw = urls_raw()
        urls = [str(url) for url in (urls_raw or []) if str(url)]
        if not urls:
            raise TidalStreamError("TIDAL stream manifest has no URLs")
        for url in urls:
            self._require_https(url)
        return urls

    @staticmethod
    def _require_https(url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or not parts.netloc:
            raise TidalStreamError("TIDAL stream URL must use HTTPS")

    @contextmanager
    def _client(self) -> Iterator[httpx.Client]:
        if self._http_client is not None:
            yield self._http_client
        else:
            with httpx.Client(timeout=self._timeout, follow_redirects=False) as client:
                yield client

    def _fetch_to_file(
        self,
        client: httpx.Client,
        url: str,
        destination: Path,
        *,
        max_bytes: int,
        offset: int = 0,
        expected_identity: str | None = None,
        on_identity: Callable[[str], None] | None = None,
        throttle: Throttle | None = None,
        on_bytes: Callable[[int], None] | None = None,
    ) -> str:
        self._require_https(url)
        return stream_to_file(
            url,
            destination,
            allowed_hosts=TIDAL_CDN_HOSTS,
            max_bytes=max_bytes,
            offset=offset,
            expected_identity=expected_identity,
            timeout=self._timeout,
            client=client,
            on_identity=on_identity,
            throttle=throttle,
            engine=self._engine,
            provider=limiter.TIDAL_PROVIDER,
            admit=self._boundary.admit,
            on_bytes=on_bytes,
        )

    @staticmethod
    def _direct_sidecars(target: Path) -> tuple[Path, ...]:
        return (
            target.with_name(f".{target.name}.part.json"),
            target.with_name(f".{target.name}.json"),
            target.with_name(f".{target.name}.part.meta.json"),
            target.with_name(f"{target.name}.part.json"),
            target.with_name(f"{target.name}.json"),
        )

    @classmethod
    def _load_direct_state(cls, target: Path, temp: Path) -> tuple[str, int]:
        if not temp.exists():
            return "", 0
        for sidecar in cls._direct_sidecars(target):
            if not sidecar.exists():
                continue
            try:
                raw = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return "", 0
            if not isinstance(raw, dict):
                return "", 0
            identity = raw.get("url_identity")
            count = raw.get("bytes")
            if not isinstance(identity, str) or not identity:
                return "", 0
            if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                return "", 0
            try:
                if temp.stat().st_size != count:
                    return "", 0
            except OSError:
                return "", 0
            return identity, count
        return "", 0

    @classmethod
    def _discard_direct_state(cls, target: Path, temp: Path) -> None:
        for path in (temp, *cls._direct_sidecars(target)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    @classmethod
    def _write_direct_state(cls, target: Path, identity: str, count: int) -> None:
        sidecar = cls._direct_sidecars(target)[0]
        payload = json.dumps(
            {"url_identity": identity, "bytes": count},
            separators=(",", ":"),
        )
        scratch = sidecar.with_name(sidecar.name + ".tmp")
        scratch.write_text(payload, encoding="utf-8")
        os.replace(scratch, sidecar)

    @classmethod
    def _remove_direct_sidecars(cls, target: Path) -> None:
        for sidecar in cls._direct_sidecars(target):
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass

    def _save_partial_state(self, target: Path, temp: Path, identity: str) -> None:
        try:
            size = temp.stat().st_size if temp.exists() else 0
        except OSError:
            size = 0
        if size > 0 and identity:
            try:
                self._write_direct_state(target, identity, size)
            except OSError:
                pass
        elif size == 0:
            self._discard_direct_state(target, temp)

    def _download_direct(
        self,
        url: str,
        target: Path,
        *,
        throttle: Throttle | None = None,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.part")
        identity, offset = self._load_direct_state(target, temp)
        if offset == 0:
            self._discard_direct_state(target, temp)
        captured = identity
        with self._client() as client:
            try:
                if offset > 0:
                    resume_validated = False

                    def on_resume_identity(value: str) -> None:
                        nonlocal captured, resume_validated
                        captured = value
                        resume_validated = True

                    try:
                        identity = self._fetch_to_file(
                            client,
                            url,
                            temp,
                            max_bytes=TIDAL_TRACK_MAX_BYTES,
                            offset=offset,
                            expected_identity=identity,
                            on_identity=on_resume_identity,
                            throttle=throttle,
                            on_bytes=on_bytes,
                        )
                    except FetchRejected:
                        if resume_validated:
                            raise
                        self._discard_direct_state(target, temp)
                        identity = ""
                        offset = 0
                        captured = ""

                if offset == 0:
                    def on_fresh_identity(value: str) -> None:
                        nonlocal captured
                        captured = value

                    identity = self._fetch_to_file(
                        client,
                        url,
                        temp,
                        max_bytes=TIDAL_TRACK_MAX_BYTES,
                        offset=0,
                        on_identity=on_fresh_identity,
                        throttle=throttle,
                        on_bytes=on_bytes,
                    )
            except FetchRejected as exc:
                self._save_partial_state(target, temp, captured)
                raise TidalStreamError(str(exc)) from None
            except limiter.ProviderBlocked:
                self._save_partial_state(target, temp, captured)
                raise
            except TidalStreamError:
                self._save_partial_state(target, temp, captured)
                raise
            except httpx.HTTPError:
                self._save_partial_state(target, temp, captured)
                raise TidalStreamError("TIDAL download failed") from None
            except OSError:
                self._save_partial_state(target, temp, captured)
                raise TidalStreamError("Unable to write TIDAL download") from None
            except Exception:
                self._save_partial_state(target, temp, captured)
                raise
            try:
                size = temp.stat().st_size
            except OSError:
                size = 0
            if size == 0:
                self._discard_direct_state(target, temp)
                raise TidalStreamError("TIDAL download was empty")
            try:
                self._write_direct_state(target, identity or captured, size)
                os.replace(temp, target)
            except OSError:
                raise TidalStreamError("Unable to write TIDAL download") from None
            self._remove_direct_sidecars(target)

    @staticmethod
    def _dash_key(manifest: Any, urls: list[str]) -> str:
        dash_info = _mget(manifest, "dash_info", None)
        rep_id = _mget(manifest, "representation_id", None) or _mget(
            manifest, "representationId", None
        )
        if not rep_id:
            rep_id = _mget(dash_info, "representation_id", None) or _mget(
                dash_info, "representationId", None
            )
        bandwidth = _mget(manifest, "bandwidth", None)
        if bandwidth is None:
            bandwidth = _mget(dash_info, "bandwidth", None)
        codec_getter = _mget(manifest, "get_codecs", None)
        if callable(codec_getter):
            codec = _text(codec_getter())
        else:
            codec = _text(_mget(manifest, "codecs", None))
        templates = [
            TidalSourceProvider._strip_query(url) for url in urls
        ]
        material = json.dumps(
            [_text(rep_id), codec.upper(), _text(bandwidth), templates],
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _strip_query(url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit(
            (parts.scheme.lower(), parts.netloc.lower(), parts.path, "", "")
        )

    def _download_dash(
        self,
        manifest: Any,
        urls: list[str],
        target: Path,
        *,
        throttle: Throttle | None = None,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        work = target.with_name(f".{target.name}.dash")
        work.mkdir(parents=True, exist_ok=True)
        meta_path = work / "meta.txt"
        checkpoint_key = self._dash_key(manifest, urls)
        try:
            existing_meta = meta_path.read_text(encoding="utf-8").strip()
        except OSError:
            existing_meta = ""
        if existing_meta != checkpoint_key:
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True, exist_ok=True)
            meta_path.write_text(checkpoint_key, encoding="utf-8")
        assembled = target.with_name(f".{target.name}.assembling")
        try:
            with self._client() as client:
                total_existing = 0
                for index, url in enumerate(urls):
                    segment = work / f"{index:06d}.part"
                    if segment.exists() and segment.stat().st_size > 0:
                        total_existing += segment.stat().st_size
                        continue
                    remaining = TIDAL_TRACK_MAX_BYTES - total_existing
                    if remaining <= 0:
                        raise TidalStreamError("TIDAL download exceeds size limit")
                    temp = work / f"{index:06d}.tmp"
                    try:
                        self._fetch_to_file(
                            client,
                            url,
                            temp,
                            max_bytes=remaining,
                            throttle=throttle,
                            on_bytes=on_bytes,
                        )
                        segment_size = temp.stat().st_size
                        total_existing += segment_size
                        if total_existing > TIDAL_TRACK_MAX_BYTES:
                            raise TidalStreamError("TIDAL download exceeds size limit")
                        os.replace(temp, segment)
                    except TidalStreamError:
                        try:
                            temp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    except FetchRejected as exc:
                        try:
                            temp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise TidalStreamError(str(exc)) from None
                    except httpx.HTTPError:
                        try:
                            temp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise TidalStreamError("TIDAL download failed") from None
                    except OSError:
                        try:
                            temp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise TidalStreamError("Unable to write TIDAL download") from None
            with assembled.open("wb") as output:
                total = 0
                for index in range(len(urls)):
                    segment = work / f"{index:06d}.part"
                    with segment.open("rb") as handle:
                        shutil.copyfileobj(handle, output)
                        total += segment.stat().st_size
                output.flush()
                os.fsync(output.fileno())
            if total == 0:
                raise TidalStreamError("TIDAL download was empty")
            os.replace(assembled, target)
            shutil.rmtree(work, ignore_errors=True)
        except TidalStreamError:
            try:
                assembled.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except OSError:
            try:
                assembled.unlink(missing_ok=True)
            except OSError:
                pass
            raise TidalStreamError("Unable to write TIDAL download") from None


_PERSONAL_TOKEN_LOCK_NAMESPACE = "tidal_personal_token"


@contextmanager
def _personal_link_lock(engine: Any, link_key: str) -> Iterator[Connection]:
    params = {"namespace": _PERSONAL_TOKEN_LOCK_NAMESPACE, "key": link_key}
    with engine.connect() as conn:
        conn.execute(
            text(
                "SELECT pg_advisory_lock("
                "hashtext(:namespace), hashtext(:key))"
            ),
            params,
        )
        try:
            yield conn
        finally:
            conn.rollback()
            conn.execute(
                text(
                    "SELECT pg_advisory_unlock("
                    "hashtext(:namespace), hashtext(:key))"
                ),
                params,
            )
            conn.commit()


def _token_link_fields(
    existing_extra: Any, tokens: Mapping[str, Any], settings: Settings
) -> tuple[str, dict[str, Any]]:
    encoded = encode_tokens(tokens, settings)
    extra = dict(existing_extra) if isinstance(existing_extra, dict) else {}
    extra["expires_at"] = tokens.get("expiry_time")
    return encoded, extra


class TidalFavoritesSource:
    """Read-only personal TIDAL favorites for a user (DIS-01, DIS-02).

    Each call builds a separate tidalapi session from the person's stored
    personal link; it is never used for search or downloads.
    """

    def __init__(
        self,
        db: Session,
        settings: Settings,
        *,
        session_factory: Callable[[], Any] | None = None,
        http_client: httpx.Client | None = None,
        page_size: int = 50,
    ) -> None:
        self._db = db
        self._settings = settings
        self._session_factory = session_factory
        self._http_client = http_client
        self._page_size = page_size

    def _refresh_with_limiter(
        self, boundary: _LimiterBoundary, tokens: Mapping[str, Any]
    ) -> dict[str, Any]:
        boundary.ensure_not_blocked()
        boundary.admit()
        started_at = utcnow()
        try:
            updated = refresh_personal_tokens(
                self._settings, tokens, client=self._http_client
            )
        except limiter.ProviderBlocked:
            raise
        except TidalProviderError as exc:
            status = getattr(exc, "status_code", None)
            if isinstance(status, int):
                boundary.record_http_response(status, None, started_at)
            raise
        boundary.record_http_response(200, None, started_at)
        return updated

    def _load_fresh_tokens(
        self,
        link: Link,
        boundary: _LimiterBoundary,
        engine: Any,
    ) -> dict[str, Any] | None:
        try:
            snapshot = decode_tokens(link.secret, self._settings)
        except TidalProviderError:
            return None
        link_key = link.key
        with _personal_link_lock(engine, link_key) as conn:
            row = conn.execute(
                select(Link).where(Link.key == link_key)
            ).mappings().one_or_none()
            if row is None:
                return None
            try:
                stored = decode_tokens(str(row["secret"]), self._settings)
            except TidalProviderError:
                return None
            if _token_identity(stored) != _token_identity(snapshot):
                # Another process already rotated the stored tokens.
                return stored
            if (
                not expiry_is_expired(stored.get("expiry_time"))
                or not stored.get("refresh_token")
            ):
                return stored
            expected_secret = str(row["secret"])
            conn.rollback()
            updated = self._refresh_with_limiter(boundary, stored)
            link_after = conn.execute(
                select(Link).where(Link.key == link_key).with_for_update()
            ).mappings().one_or_none()
            if link_after is None:
                return None
            link_secret = str(link_after["secret"])
            if link_secret != expected_secret:
                try:
                    return decode_tokens(link_secret, self._settings)
                except TidalProviderError:
                    return None
            encoded, extra = _token_link_fields(
                link_after["extra"], updated, self._settings
            )
            conn.execute(
                update(Link)
                .where(Link.id == link_after["id"])
                .values(secret=encoded, extra=extra)
            )
            conn.commit()
            return updated

    def _install_token_refresh(
        self,
        session: Any,
        link_key: str,
        boundary: _LimiterBoundary,
        engine: Any,
    ) -> None:
        if not hasattr(session, "token_refresh"):
            return

        def locked_token_refresh(refresh_token: str) -> bool:
            del refresh_token
            with _personal_link_lock(engine, link_key) as conn:
                row = conn.execute(
                    select(Link).where(Link.key == link_key)
                ).mappings().one_or_none()
                if row is None:
                    return False
                try:
                    stored = decode_tokens(str(row["secret"]), self._settings)
                except TidalProviderError:
                    return False
                current = tokens_from_tidal_session(session)
                if _token_identity(stored) != _token_identity(current):
                    _apply_tokens_to_session(session, stored)
                    return True
                if not stored.get("refresh_token"):
                    return False
                expected_secret = str(row["secret"])
                conn.rollback()
                updated = self._refresh_with_limiter(boundary, stored)
                link_after = conn.execute(
                    select(Link).where(Link.key == link_key).with_for_update()
                ).mappings().one_or_none()
                if link_after is None:
                    _apply_tokens_to_session(session, updated)
                    return True
                link_secret = str(link_after["secret"])
                if link_secret != expected_secret:
                    try:
                        stored = decode_tokens(link_secret, self._settings)
                    except TidalProviderError:
                        return True
                    _apply_tokens_to_session(session, stored)
                    return True
                encoded, extra = _token_link_fields(
                    link_after["extra"], updated, self._settings
                )
                conn.execute(
                    update(Link)
                    .where(Link.id == link_after["id"])
                    .values(secret=encoded, extra=extra)
                )
                conn.commit()
                _apply_tokens_to_session(session, updated)
                return True

        session.token_refresh = locked_token_refresh

    def favorites(
        self, user_id: int, on_page: Callable[[], None] | None = None
    ) -> list[tuple[str, str | None, str | None]]:
        link = self._db.scalar(
            select(Link)
            .where(Link.key == personal_link_key(user_id))
            .execution_options(populate_existing=True)
        )
        if link is None:
            return []
        engine_bind = self._db.get_bind()
        engine = getattr(engine_bind, "engine", engine_bind)
        app_settings = settings_store.load(self._db)
        boundary = _LimiterBoundary(engine, app_settings)
        link_key = link.key
        try:
            tokens = self._load_fresh_tokens(link, boundary, engine)
            if tokens is None:
                return []
            access_token = _text(tokens.get("access_token")).strip()
            if not access_token:
                return []

            factory = self._session_factory or _new_tidal_session
            session = factory()
            _install_default_timeout(session)
            if engine is not None:
                _install_limiter_adapter(session, boundary)
            self._install_token_refresh(
                session,
                link_key,
                boundary,
                engine,
            )
            try:
                loaded = session.load_oauth_session(
                    _text(tokens.get("token_type") or "Bearer"),
                    access_token,
                    tokens.get("refresh_token") or None,
                    tokens.get("expiry_time"),
                    is_pkce=True,
                )
            except limiter.ProviderBlocked:
                raise
            except TooManyRequests as exc:
                raise _provider_blocked_from_tidal_429(engine, exc) from None
            except Exception as exc:
                raise TidalProviderError("Unable to load TIDAL session") from exc
            if not loaded:
                raise TidalProviderError("TIDAL session is not valid")

            favorites = session.user.favorites
            rows: list[tuple[str, str | None, str | None]] = []
            offset = 0
            while True:
                try:
                    page = favorites.artists(limit=self._page_size, offset=offset)
                except limiter.ProviderBlocked:
                    raise
                except ObjectNotFound:
                    break
                except TooManyRequests as exc:
                    raise _provider_blocked_from_tidal_429(engine, exc) from None
                except Exception as exc:
                    raise TidalProviderError("Unable to load TIDAL favorites") from exc
                if on_page is not None:
                    on_page()
                page_rows = list(page or [])
                if not page_rows:
                    break
                for artist in page_rows:
                    name, tidal_id = _artist_pair(artist)
                    name = name.strip()
                    tidal_id = tidal_id.strip()
                    if not name and not tidal_id:
                        continue
                    raw_mbid = _mget(artist, "mbid", None) or _mget(
                        artist, "artist_mbid", None
                    )
                    mbid = _text(raw_mbid).strip() or None
                    rows.append((name, mbid, tidal_id or None))
                if len(page_rows) < self._page_size:
                    break
                offset += len(page_rows)
            return rows
        finally:
            self._db.expire(link, ["secret", "extra"])


def fetch_tidal_artwork(
    db: Session, settings: Settings, url: str, *, max_bytes: int
) -> bytes:
    """Fetch TIDAL artwork through the shared TIDAL limiter/pause boundary."""
    del settings
    engine = db.get_bind()
    app_settings = settings_store.load(db)
    boundary = _LimiterBoundary(engine, app_settings)
    return fetch_bytes(
        url,
        allowed_hosts=TIDAL_CDN_HOSTS,
        max_bytes=max_bytes,
        engine=engine,
        provider=limiter.TIDAL_PROVIDER,
        admit=boundary.admit,
    )


from musicbuddy.providers.tidal.fake import FakeSourceProvider  # noqa: E402

__all__ = [
    "DOWNLOAD_LINK_KEY",
    "FakeSourceProvider",
    "PENDING_LINK_PREFIX",
    "PERSONAL_LINK_PREFIX",
    "SourceProvider",
    "TIDAL_AUTH_URL",
    "TIDAL_CDN_HOSTS",
    "TIDAL_OAUTH_SCOPES",
    "TIDAL_PKCE_REDIRECT_URI",
    "TIDAL_SOURCE_LOCK_TIMEOUT_SECONDS",
    "TIDAL_TOKEN_LOCK_KEY",
    "TIDAL_TOKEN_URL",
    "TIDAL_TRACK_MAX_BYTES",
    "TidalNotLinkedError",
    "TidalFavoritesSource",
    "TidalProviderError",
    "TidalSourceProvider",
    "TidalStreamError",
    "album_detail",
    "album_summary",
    "begin_download_pkce",
    "build_personal_auth_url",
    "complete_download_pkce",
    "create_tidal_session",
    "decode_tokens",
    "encode_tokens",
    "exchange_personal_code",
    "expiry_is_expired",
    "fetch_tidal_artwork",
    "oauth_pkce_pair",
    "pending_link_key",
    "personal_link_key",
    "refresh_personal_tokens",
    "source_for",
    "tokens_from_tidal_session",
    "validate_tidal_redirect",
]
