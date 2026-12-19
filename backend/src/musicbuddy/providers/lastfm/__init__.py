"""Last.fm relay provider: auth URL, signed API calls and scrobble batches (INT-18)."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlencode

import httpx
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from musicbuddy.core import limiter, settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow

LASTFM_HOST = "ws.audioscrobbler.com"
LASTFM_PROVIDER = "lastfm"
LASTFM_API_URL = "https://ws.audioscrobbler.com/2.0/"
LASTFM_AUTH_URL = "https://www.last.fm/api/auth/"
MAX_SCROBBLE_BATCH = 50
INVALID_SESSION_CODE = 9


class LastfmError(RuntimeError):
    """Raised when Last.fm cannot complete a provider operation."""

    code: int | None
    status_code: int | None

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        status_code: int | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message)


class LastfmProviderError(LastfmError):
    """Raised for transport, HTTP or response-format failures."""


class LastfmInvalidSession(LastfmError):
    """Raised when Last.fm rejects the stored session key (error code 9)."""

    def __init__(self, message: str = "Invalid session key") -> None:
        super().__init__(message, code=INVALID_SESSION_CODE)


@dataclass(frozen=True)
class ScrobbleAck:
    """Per-track scrobble acknowledgement from Last.fm."""

    status: Literal["accepted", "ignored", "unknown"] = "unknown"
    code: str | None = None
    message: str = ""

    def __post_init__(self) -> None:
        raw: Any = self.status
        if isinstance(raw, bool):
            object.__setattr__(self, "status", "accepted" if raw else "ignored")
        elif raw not in ("accepted", "ignored", "unknown"):
            object.__setattr__(self, "status", "unknown")

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"


@dataclass(frozen=True)
class ScrobbleResult:
    """Per-track scrobble acknowledgements parsed from a Last.fm response."""

    acks: tuple[ScrobbleAck, ...]
    complete: bool = True

    @property
    def accepted(self) -> int:
        return sum(1 for ack in self.acks if ack.status == "accepted")

    @property
    def ignored(self) -> int:
        return sum(1 for ack in self.acks if ack.status == "ignored")

    @property
    def unknown(self) -> int:
        return sum(1 for ack in self.acks if ack.status == "unknown")


@runtime_checkable
class LastfmProvider(Protocol):
    def get_session(self, token: str) -> tuple[str, str]: ...

    def scrobble(
        self, session_key: str, tracks: Sequence[Mapping[str, Any]]
    ) -> ScrobbleResult: ...


def build_auth_url(api_key: str, callback_url: str) -> str:
    """Return the Last.fm authorization URL for a user. (INT-18)."""
    query = urlencode({"api_key": api_key, "cb": callback_url})
    return f"{LASTFM_AUTH_URL}?{query}"


def api_signature(params: Mapping[str, Any], api_secret: str) -> str:
    """Compute Last.fm ``api_sig``: md5 of sorted key/value pairs plus the secret."""
    normalized: dict[str, str] = {}
    for key, value in params.items():
        if key in ("api_sig", "format") or value is None:
            continue
        normalized[str(key)] = str(value)
    payload = "".join(f"{key}{normalized[key]}" for key in sorted(normalized))
    return hashlib.md5((payload + api_secret).encode("utf-8")).hexdigest()


def _parse_retry_after(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    return max(0.0, value)


class LastfmClient:
    """Signed Last.fm API client using the shared per-host limiter (RATE-01/05)."""

    def __init__(
        self,
        *,
        api_key: str = "",
        api_secret: str = "",
        base_url: str = LASTFM_API_URL,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        db: Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._api_key = api_key
        self._api_secret = api_secret
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)
        self._db = db
        self._sleep = sleep
        self._now = now

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _engine(self) -> Engine | None:
        if self._db is None:
            return None
        bind = self._db.get_bind()
        if isinstance(bind, Engine):
            return bind
        if isinstance(bind, Connection):
            return bind.engine
        candidate = getattr(bind, "engine", None)
        return candidate if isinstance(candidate, Engine) else None

    def _rate(self) -> float:
        if self._db is not None:
            try:
                rate = settings_store.load(self._db).lastfm_rps
                if rate > 0:
                    return float(rate)
            except Exception:
                pass
        return 1.0

    def _admit(self) -> None:
        engine = self._engine()
        if engine is None:
            return
        with Session(engine) as check:
            until = limiter.blocked_until(check, LASTFM_PROVIDER)
        if until is not None:
            raise limiter.ProviderBlocked(LASTFM_PROVIDER, until)
        limiter.acquire(
            engine,
            LASTFM_HOST,
            rate=self._rate(),
            burst=1,
            sleep=self._sleep,
            now=self._now,
        )

    def _record(self, response: httpx.Response) -> None:
        engine = self._engine()
        if engine is None:
            if response.status_code == 429:
                raw = response.headers.get("Retry-After") or response.headers.get(
                    "retry-after"
                )
                delay = _parse_retry_after(raw)
                delay = 60.0 if delay is None else delay
                blocked_until = utcnow() + timedelta(seconds=max(delay, 1.0))
                raise limiter.ProviderBlocked(LASTFM_PROVIDER, blocked_until)
            return
        raw = response.headers.get("Retry-After") or response.headers.get("retry-after")
        recorded_until: datetime | None = limiter.record_response(
            engine,
            LASTFM_PROVIDER,
            response.status_code,
            retry_after=_parse_retry_after(raw),
        )
        if response.status_code == 429:
            until = recorded_until
            if until is None:
                with Session(engine) as check:
                    until = limiter.blocked_until(check, LASTFM_PROVIDER)
            if until is None:
                until = utcnow() + timedelta(minutes=1)
            raise limiter.ProviderBlocked(LASTFM_PROVIDER, until)

    def _call(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        http_method: str = "GET",
    ) -> dict[str, Any]:
        request_params: dict[str, str] = {}
        for key, value in params.items():
            if value is None:
                continue
            request_params[str(key)] = str(value)
        request_params["method"] = method
        if self._api_key:
            request_params.setdefault("api_key", self._api_key)
        request_params["format"] = "json"
        request_params["api_sig"] = api_signature(request_params, self._api_secret)

        self._admit()
        try:
            if http_method.upper() == "POST":
                response = self._client.post(self._base_url + "/", data=request_params)
            else:
                response = self._client.get(self._base_url + "/", params=request_params)
        except httpx.HTTPError:
            raise LastfmProviderError("Last.fm request failed") from None
        self._record(response)

        payload: Any
        try:
            payload = response.json()
        except ValueError:
            if response.status_code < 200 or response.status_code >= 300:
                raise LastfmProviderError(
                    f"Last.fm request failed with status {response.status_code}",
                    status_code=response.status_code,
                ) from None
            raise LastfmProviderError("Invalid Last.fm response") from None
        if not isinstance(payload, dict):
            raise LastfmProviderError("Invalid Last.fm response")
        if payload.get("error") is not None:
            raw_code = payload.get("error")
            code: int | None = None
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                code = raw_code
            elif isinstance(raw_code, str):
                try:
                    code = int(raw_code)
                except ValueError:
                    code = None
            message = str(payload.get("message") or f"Last.fm error {raw_code}")
            if code == INVALID_SESSION_CODE:
                raise LastfmInvalidSession(message)
            raise LastfmError(
                message, code=code, status_code=response.status_code
            )
        if response.status_code < 200 or response.status_code >= 300:
            raise LastfmProviderError(
                f"Last.fm request failed with status {response.status_code}",
                status_code=response.status_code,
            )
        return payload

    def get_session(self, token: str) -> tuple[str, str]:
        """Exchange an auth token for ``(session_key, username)``."""
        stripped = token.strip()
        if not stripped:
            raise LastfmProviderError("Missing Last.fm auth token")
        payload = self._call("auth.getSession", {"token": stripped})
        session = payload.get("session")
        if not isinstance(session, dict):
            raise LastfmProviderError("Invalid Last.fm session response")
        key = session.get("key")
        name = session.get("name")
        if not isinstance(key, str) or not key or not isinstance(name, str) or not name:
            raise LastfmProviderError("Invalid Last.fm session response")
        return key, name

    def _get_unsigned(
        self, method: str, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Perform an unsigned read-only Last.fm GET request (DIS-02, DIS-06)."""
        request_params: dict[str, str] = {}
        for key, value in params.items():
            if value is None:
                continue
            request_params[str(key)] = str(value)
        request_params["method"] = method
        if self._api_key:
            request_params.setdefault("api_key", self._api_key)
        request_params["format"] = "json"

        self._admit()
        try:
            response = self._client.get(self._base_url + "/", params=request_params)
        except httpx.HTTPError:
            raise LastfmProviderError("Last.fm request failed") from None
        self._record(response)

        payload: Any
        try:
            payload = response.json()
        except ValueError:
            if response.status_code < 200 or response.status_code >= 300:
                raise LastfmProviderError(
                    f"Last.fm request failed with status {response.status_code}",
                    status_code=response.status_code,
                ) from None
            raise LastfmProviderError("Invalid Last.fm response") from None
        if not isinstance(payload, dict):
            raise LastfmProviderError("Invalid Last.fm response")
        if payload.get("error") is not None:
            raw_code = payload.get("error")
            code: int | None = None
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                code = raw_code
            elif isinstance(raw_code, str):
                try:
                    code = int(raw_code)
                except ValueError:
                    code = None
            message = str(payload.get("message") or f"Last.fm error {raw_code}")
            raise LastfmError(message, code=code, status_code=response.status_code)
        if response.status_code < 200 or response.status_code >= 300:
            raise LastfmProviderError(
                f"Last.fm request failed with status {response.status_code}",
                status_code=response.status_code,
            )
        return payload

    def _artist_call(
        self, method: str, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Call an artist metadata method; Last.fm error 6 means no result."""
        try:
            return self._get_unsigned(method, params)
        except LastfmError as exc:
            if exc.code == 6:
                return {}
            raise

    def similar_artists(
        self,
        *,
        name: str = "",
        mbid: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return ``artist.getSimilar`` rows as name, mbid and match."""
        wanted_mbid = (mbid or "").strip()
        wanted_name = name.strip()
        if limit <= 0 or (not wanted_mbid and not wanted_name):
            return []
        params: dict[str, Any] = {"limit": limit}
        if wanted_mbid:
            params["mbid"] = wanted_mbid
        else:
            params["artist"] = wanted_name
            params["autocorrect"] = 1
        payload = self._artist_call("artist.getSimilar", params)
        raw = payload.get("similarartists")
        entries: list[Any] = []
        if isinstance(raw, dict):
            raw_artists = raw.get("artist")
            if isinstance(raw_artists, list):
                entries = list(raw_artists)
            elif isinstance(raw_artists, dict):
                entries = [raw_artists]
        elif isinstance(raw, list):
            entries = list(raw)
        results: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_name = entry.get("name")
            row_name = str(raw_name).strip() if raw_name is not None else ""
            if not row_name:
                continue
            raw_mbid = entry.get("mbid")
            row_mbid = str(raw_mbid).strip() if raw_mbid is not None else ""
            match = _optional_float(entry.get("match"))
            results.append(
                {
                    "name": row_name,
                    "mbid": row_mbid or None,
                    "match": match,
                }
            )
            if len(results) >= max(0, limit):
                break
        return results

    def top_tags(
        self,
        name: str,
        *,
        limit: int = 5,
        min_count: int = 10,
    ) -> list[str]:
        """Return top artist tags with count >= min_count, lowercased."""
        wanted_name = name.strip()
        if not wanted_name or limit <= 0:
            return []
        payload = self._artist_call(
            "artist.getTopTags", {"artist": wanted_name, "autocorrect": 1}
        )
        raw = payload.get("toptags")
        entries: list[Any] = []
        if isinstance(raw, dict):
            raw_tags = raw.get("tag")
            if isinstance(raw_tags, list):
                entries = list(raw_tags)
            elif isinstance(raw_tags, dict):
                entries = [raw_tags]
        elif isinstance(raw, list):
            entries = list(raw)
        scored: list[tuple[int, int, str]] = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            raw_name = entry.get("name")
            tag_name = str(raw_name).strip().lower() if raw_name is not None else ""
            if not tag_name:
                continue
            count = _optional_int(entry.get("count"))
            if count is None or count < min_count:
                continue
            scored.append((-count, index, tag_name))
        scored.sort()
        result: list[str] = []
        for _, _, tag_name in scored:
            if tag_name in result:
                continue
            result.append(tag_name)
            if len(result) >= limit:
                break
        return result

    def artist_listeners(
        self, name: str = "", *, mbid: str | None = None
    ) -> int | None:
        """Return ``artist.getInfo`` listener count, or None when unavailable."""
        wanted_mbid = (mbid or "").strip()
        wanted_name = name.strip()
        if not wanted_mbid and not wanted_name:
            return None
        if wanted_mbid:
            params: dict[str, Any] = {"mbid": wanted_mbid}
        else:
            params = {"artist": wanted_name, "autocorrect": 1}
        payload = self._artist_call("artist.getInfo", params)
        artist = payload.get("artist")
        if not isinstance(artist, dict):
            return None
        stats = artist.get("stats")
        if not isinstance(stats, dict):
            return None
        listeners = _optional_int(stats.get("listeners"))
        if listeners is None or listeners < 0:
            return None
        return listeners

    def _parse_scrobble_result(
        self, payload: Mapping[str, Any], count: int
    ) -> ScrobbleResult:
        scrobbles = payload.get("scrobbles")
        entries: list[Any] = []
        accepted_attr: int | None = None
        ignored_attr: int | None = None
        if isinstance(scrobbles, dict):
            raw_entries = scrobbles.get("scrobble")
            if isinstance(raw_entries, list):
                entries = list(raw_entries)
            elif isinstance(raw_entries, dict):
                entries = [raw_entries]
            attr = scrobbles.get("@attr")
            if isinstance(attr, dict):
                accepted_attr = _optional_int(attr.get("accepted"))
                ignored_attr = _optional_int(attr.get("ignored"))
        elif isinstance(scrobbles, list):
            entries = list(scrobbles)

        if entries:
            acks: list[ScrobbleAck] = []
            for index in range(count):
                if index < len(entries):
                    acks.append(_entry_ack(entries[index]))
                else:
                    acks.append(ScrobbleAck("unknown"))
            result_acks = tuple(acks)
            return ScrobbleResult(
                result_acks,
                complete=all(ack.status != "unknown" for ack in result_acks),
            )
        if accepted_attr == count and ignored_attr == 0:
            return ScrobbleResult(
                tuple(ScrobbleAck("accepted") for _ in range(count)),
                complete=True,
            )
        unknown = tuple(ScrobbleAck("unknown") for _ in range(count))
        return ScrobbleResult(unknown, complete=False)

    def scrobble(
        self, session_key: str, tracks: Sequence[Mapping[str, Any]]
    ) -> ScrobbleResult:
        """Submit up to 50 scrobbles in one signed POST request."""
        if not tracks:
            return ScrobbleResult(())
        if len(tracks) > MAX_SCROBBLE_BATCH:
            raise LastfmError(f"At most {MAX_SCROBBLE_BATCH} scrobbles per request")
        params: dict[str, Any] = {"sk": session_key}
        for index, track in enumerate(tracks):
            params[f"artist[{index}]"] = str(track.get("artist") or "")
            params[f"track[{index}]"] = str(track.get("track") or "")
            params[f"timestamp[{index}]"] = str(int(track.get("timestamp") or 0))
            album = track.get("album")
            if isinstance(album, str) and album:
                params[f"album[{index}]"] = album
        payload = self._call("track.scrobble", params, http_method="POST")
        return self._parse_scrobble_result(payload, len(tracks))


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _entry_ack(entry: Any) -> ScrobbleAck:
    if not isinstance(entry, dict) or "ignoredMessage" not in entry:
        return ScrobbleAck("unknown")
    return _ignored_ack(entry.get("ignoredMessage"))


def _ack_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        number = int(text)
    else:
        return None
    if number < 0 or number > 99:
        return None
    return number


def _ignored_ack(ignored: Any) -> ScrobbleAck:
    if isinstance(ignored, dict):
        code_raw = ignored.get("code")
        text_raw = ignored.get("#text")
    elif isinstance(ignored, (str, int)) and not isinstance(ignored, bool):
        code_raw = ignored
        text_raw = None
    else:
        return ScrobbleAck("unknown")
    code = _ack_code(code_raw)
    if code is None:
        return ScrobbleAck("unknown")
    if code == 0:
        return ScrobbleAck("accepted")
    message = str(text_raw).strip() if isinstance(text_raw, str) else ""
    return ScrobbleAck("ignored", code=str(code), message=message)


def provider_for(
    settings: Settings,
    db: Session | None = None,
    client: httpx.Client | None = None,
) -> LastfmProvider:
    if settings.demo_mode:
        from musicbuddy.providers.lastfm.fake import FakeLastfmProvider

        return FakeLastfmProvider(api_key=settings.lastfm_api_key)
    return LastfmClient(
        api_key=settings.lastfm_api_key,
        api_secret=settings.lastfm_api_secret,
        client=client,
        db=db,
    )


__all__ = [
    "INVALID_SESSION_CODE",
    "LASTFM_API_URL",
    "LASTFM_AUTH_URL",
    "LASTFM_HOST",
    "LASTFM_PROVIDER",
    "MAX_SCROBBLE_BATCH",
    "LastfmClient",
    "LastfmError",
    "LastfmInvalidSession",
    "LastfmProvider",
    "LastfmProviderError",
    "ScrobbleAck",
    "ScrobbleResult",
    "api_signature",
    "build_auth_url",
    "provider_for",
]
