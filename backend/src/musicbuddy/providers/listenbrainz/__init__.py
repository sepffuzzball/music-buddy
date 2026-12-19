"""ListenBrainz fresh releases provider (CAL-01).

The public fresh-releases endpoint used here is marked unverified: tests and
DEMO_MODE use the deterministic fake implementation instead of live calls.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

import httpx
from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from musicbuddy.core import limiter
from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import ProviderState
from musicbuddy.discovery.sources import SeedArtist, SimilarArtist

LISTENBRAINZ_BASE_URL = "https://api.listenbrainz.org"
LISTENBRAINZ_LABS_URL = "https://labs.api.listenbrainz.org"
LISTENBRAINZ_LABS_HOST = "labs.api.listenbrainz.org"
LISTENBRAINZ_SIMILAR_PATH = "/similar-artists/json"
LISTENBRAINZ_SIMILAR_ALGORITHM = (
    "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
)
LISTENBRAINZ_FRESH_RELEASES_PATH = "/1/explore/fresh-releases/"
LISTENBRAINZ_PROVIDER = "listenbrainz"
LISTENBRAINZ_HOST = "api.listenbrainz.org"
LISTENBRAINZ_VALIDATE_TOKEN_PATH = "/1/validate-token"
LISTENBRAINZ_SUBMIT_LISTENS_PATH = "/1/submit-listens"
MAX_SUBMIT_LISTENS = 1000
DEFAULT_FRESH_DAYS = 30
DEFAULT_RATE_LIMIT_BACKOFF_SECONDS = 60.0


class ListenBrainzProviderError(RuntimeError):
    """Raised when ListenBrainz cannot complete a provider operation."""


@runtime_checkable
class FreshReleasesProvider(Protocol):
    def fresh_releases(self, artist_mbid: str | None = None) -> list[dict[str, Any]]: ...


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _artist_mbids(row: dict[str, Any]) -> set[str]:
    raw = row.get("artist_mbids") or row.get("artist_mbid") or row.get("artist_mbid_list")
    values: list[Any]
    if isinstance(raw, (list, tuple)):
        values = list(raw)
    elif raw is None:
        values = []
    else:
        values = [raw]
    result: set[str] = set()
    for item in values:
        if isinstance(item, dict):
            item = item.get("mbid") or item.get("id")
        text = str(item or "").strip().lower()
        if text:
            result.add(text)
    return result


def _rows(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("releases", "fresh_releases", "fresh-releases"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        nested = payload.get("payload")
        if isinstance(nested, dict):
            for key in ("releases", "fresh_releases"):
                value = nested.get(key)
                if isinstance(value, list):
                    return value
    return []


def _normalize_kind(row: dict[str, Any]) -> str:
    secondary = row.get("release_group_secondary_types") or row.get("secondary_types") or []
    if isinstance(secondary, list):
        lowered = {str(item).strip().lower() for item in secondary}
        for candidate in ("live", "compilation", "remix"):
            if candidate in lowered:
                return candidate
    primary = (
        row.get("release_group_primary_type")
        or row.get("kind")
        or row.get("primary_type")
        or "album"
    )
    return str(primary).strip().lower() or "album"


class ListenBrainzClient:
    """HTTP client for ListenBrainz fresh releases (endpoint marked unverified)."""

    def __init__(
        self,
        *,
        base_url: str = LISTENBRAINZ_BASE_URL,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        db: Session | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)
        self._db = db
        self._now = now

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _now_utc(self) -> datetime:
        value = self._now() if self._now is not None else utcnow()
        return _as_utc(value)

    def _blocked(self, now: datetime) -> bool:
        if self._db is None:
            return False
        state = self._db.scalar(
            select(ProviderState)
            .where(ProviderState.provider == LISTENBRAINZ_PROVIDER)
            .execution_options(populate_existing=True)
        )
        if state is None or state.backoff_until is None:
            return False
        return _as_utc(state.backoff_until) > now

    def _reset_until(self, raw: str | None, now: datetime) -> datetime | None:
        if raw is None:
            return None
        text = raw.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
        if value > 1_000_000_000:
            return datetime.fromtimestamp(value, tz=UTC)
        return now + timedelta(seconds=max(0.0, value))

    def _persist_backoff(self, until: datetime, now: datetime) -> None:
        if self._db is None:
            return
        state = self._db.scalar(
            select(ProviderState)
            .where(ProviderState.provider == LISTENBRAINZ_PROVIDER)
            .with_for_update()
        )
        if state is None:
            state = ProviderState(
                provider=LISTENBRAINZ_PROVIDER,
                consecutive_429=0,
                backoff_until=until,
                updated_at=now,
            )
            self._db.add(state)
        else:
            existing = (
                _as_utc(state.backoff_until) if state.backoff_until is not None else None
            )
            if existing is None or existing < until:
                state.backoff_until = until
            state.updated_at = now
        self._db.commit()

    def _record_rate_limit(self, response: httpx.Response, now: datetime) -> None:
        headers = response.headers
        remaining_raw = headers.get("X-RateLimit-Remaining")
        if remaining_raw is None:
            remaining_raw = headers.get("x-ratelimit-remaining")
        if remaining_raw is None:
            return
        try:
            remaining = int(float(str(remaining_raw).strip()))
        except ValueError:
            return
        if remaining > 0:
            return
        reset_raw = headers.get("X-RateLimit-Reset")
        if reset_raw is None:
            reset_raw = headers.get("x-ratelimit-reset")
        until = self._reset_until(reset_raw, now)
        if until is None:
            until = now + timedelta(seconds=DEFAULT_RATE_LIMIT_BACKOFF_SECONDS)
        self._persist_backoff(until, now)

    def _limiter_engine(self) -> Engine | None:
        if self._db is None:
            return None
        bind = self._db.get_bind()
        if isinstance(bind, Engine):
            return bind
        if isinstance(bind, Connection):
            return bind.engine
        candidate = getattr(bind, "engine", None)
        return candidate if isinstance(candidate, Engine) else None

    def _limiter_admit(self) -> None:
        engine = self._limiter_engine()
        if engine is None:
            return
        with Session(engine) as check:
            until = limiter.blocked_until(check, LISTENBRAINZ_PROVIDER)
        if until is not None:
            raise limiter.ProviderBlocked(LISTENBRAINZ_PROVIDER, until)
        limiter.acquire(engine, LISTENBRAINZ_HOST, rate=1.0, burst=1)

    def _limiter_record(self, response: httpx.Response) -> None:
        engine = self._limiter_engine()
        if engine is None:
            return
        raw = response.headers.get("Retry-After") or response.headers.get("retry-after")
        retry_after: float | None = None
        if raw is not None:
            try:
                retry_after = max(0.0, float(raw.strip()))
            except ValueError:
                retry_after = None
        until = limiter.record_response(
            engine,
            LISTENBRAINZ_PROVIDER,
            response.status_code,
            retry_after=retry_after,
        )
        if response.status_code == 429:
            if until is None:
                with Session(engine) as check:
                    until = limiter.blocked_until(check, LISTENBRAINZ_PROVIDER)
            if until is None:
                until = utcnow() + timedelta(minutes=1)
            raise limiter.ProviderBlocked(LISTENBRAINZ_PROVIDER, until)

    def validate_token(self, token: str) -> str | None:
        """Return the ListenBrainz user name for a token, or None when invalid."""
        stripped = token.strip()
        if not stripped:
            return None
        url = f"{self._base_url}{LISTENBRAINZ_VALIDATE_TOKEN_PATH}"
        self._limiter_admit()
        try:
            response = self._client.get(
                url, headers={"Authorization": f"Token {stripped}"}
            )
        except httpx.HTTPError:
            raise ListenBrainzProviderError("ListenBrainz request failed") from None
        self._limiter_record(response)
        if response.status_code in (400, 401, 403):
            return None
        if response.status_code < 200 or response.status_code >= 300:
            raise ListenBrainzProviderError(
                f"ListenBrainz request failed with status {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise ListenBrainzProviderError("Invalid ListenBrainz response") from None
        if not isinstance(payload, dict) or payload.get("valid") is not True:
            return None
        username = payload.get("user_name")
        if isinstance(username, str) and username.strip():
            return username.strip()
        return None

    def _post_listens(
        self,
        token: str,
        listens: Sequence[Mapping[str, Any]],
        listen_type: str,
    ) -> None:
        url = f"{self._base_url}{LISTENBRAINZ_SUBMIT_LISTENS_PATH}"
        payload = {
            "listen_type": listen_type,
            "payload": [dict(item) for item in listens],
        }
        self._limiter_admit()
        try:
            response = self._client.post(
                url,
                headers={"Authorization": f"Token {token}"},
                json=payload,
            )
        except httpx.HTTPError:
            raise ListenBrainzProviderError("ListenBrainz request failed") from None
        self._limiter_record(response)
        if response.status_code < 200 or response.status_code >= 300:
            raise ListenBrainzProviderError(
                f"ListenBrainz request failed with status {response.status_code}"
            )

    def submit_listens(
        self,
        token: str,
        listens: Sequence[Mapping[str, Any]],
        listen_type: str = "single",
    ) -> None:
        """Submit listens to ListenBrainz (single: one request per listen)."""
        stripped = token.strip()
        if not stripped:
            raise ListenBrainzProviderError("Missing ListenBrainz token")
        items = [dict(item) for item in listens]
        if not items:
            return
        if len(items) > MAX_SUBMIT_LISTENS:
            raise ListenBrainzProviderError(
                f"At most {MAX_SUBMIT_LISTENS} listens per request"
            )
        if listen_type == "single":
            for item in items:
                self._post_listens(stripped, [item], "single")
        elif listen_type == "import":
            self._post_listens(stripped, items, "import")
        else:
            raise ListenBrainzProviderError(f"Invalid listen_type: {listen_type!r}")

    def fresh_releases(self, artist_mbid: str | None = None) -> list[dict[str, Any]]:
        now = self._now_utc()
        if self._blocked(now):
            return []
        wanted = artist_mbid.strip().lower() if artist_mbid is not None else None
        if artist_mbid is not None and not wanted:
            return []
        url = f"{self._base_url}{LISTENBRAINZ_FRESH_RELEASES_PATH}"
        try:
            response = self._client.get(url, params={"days": str(DEFAULT_FRESH_DAYS)})
        except httpx.HTTPError:
            raise ListenBrainzProviderError("ListenBrainz request failed") from None
        self._record_rate_limit(response, now)
        if response.status_code < 200 or response.status_code >= 300:
            raise ListenBrainzProviderError(
                f"ListenBrainz request failed with status {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise ListenBrainzProviderError("Invalid ListenBrainz response") from None
        releases: list[dict[str, Any]] = []
        for row in _rows(payload):
            if not isinstance(row, dict):
                continue
            mbids = _artist_mbids(row)
            if wanted is not None and wanted not in mbids:
                continue
            raw_mbid = (
                row.get("release_group_mbid")
                or row.get("release_mbid")
                or row.get("mbid")
                or row.get("id")
            )
            title = (
                row.get("release_name")
                or row.get("title")
                or row.get("release_group_name")
                or ""
            )
            if not raw_mbid and not title:
                continue
            item: dict[str, Any] = {
                "mbid": str(raw_mbid) if raw_mbid else None,
                "tidal_id": str(row.get("tidal_id")) if row.get("tidal_id") else None,
                "title": str(title),
                "kind": _normalize_kind(row),
                "release_date": (
                    row.get("release_date")
                    or row.get("date")
                    or row.get("first_release_date")
                ),
                "artist_mbids": sorted(mbids),
            }
            if wanted is not None:
                item["artist_mbid"] = wanted
            releases.append(item)
        return releases


def _parse_similarity_score(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _similar_rows(payload: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
            return
        if not isinstance(value, dict):
            return
        if any(
            key in value
            for key in (
                "artist_mbid",
                "mbid",
                "name",
                "artist_name",
                "score",
                "similarity",
            )
        ):
            rows.append(value)
            return
        for key in ("data", "similar_artists", "artists", "results", "result", "items"):
            nested = value.get(key)
            if isinstance(nested, (list, dict)):
                walk(nested)

    walk(payload)
    return rows


class ListenBrainzSimilarClient:
    """ListenBrainz Labs similar-artists client (INT-16, DIS-02).

    The Labs endpoint response shape and algorithm identifier are marked
    unverified; parsing is defensive and tests use recorded fixtures only.
    """

    name: str = "listenbrainz"
    requires_mbid: bool = True

    def __init__(
        self,
        *,
        base_url: str = LISTENBRAINZ_LABS_URL,
        algorithm: str = LISTENBRAINZ_SIMILAR_ALGORITHM,
        token: str = "",
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        db: Session | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._algorithm = algorithm
        self._token = token.strip()
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)
        self._db = db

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

    def _admit(self) -> None:
        engine = self._engine()
        if engine is None:
            return
        with Session(engine) as check:
            until = limiter.blocked_until(check, LISTENBRAINZ_PROVIDER)
        if until is not None:
            raise limiter.ProviderBlocked(LISTENBRAINZ_PROVIDER, until)
        limiter.acquire(engine, LISTENBRAINZ_LABS_HOST, rate=1.0, burst=1)

    def _record(self, response: httpx.Response) -> None:
        engine = self._engine()
        if engine is None:
            if response.status_code == 429:
                raw = response.headers.get("Retry-After") or response.headers.get(
                    "retry-after"
                )
                delay = 60.0
                if raw is not None:
                    try:
                        delay = max(0.0, float(str(raw).strip()))
                    except ValueError:
                        delay = 60.0
                blocked_until = utcnow() + timedelta(seconds=max(delay, 1.0))
                raise limiter.ProviderBlocked(LISTENBRAINZ_PROVIDER, blocked_until)
            return
        raw = response.headers.get("Retry-After") or response.headers.get("retry-after")
        retry_after: float | None = None
        if raw is not None:
            try:
                retry_after = max(0.0, float(str(raw).strip()))
            except ValueError:
                retry_after = None
        recorded_until: datetime | None = limiter.record_response(
            engine,
            LISTENBRAINZ_PROVIDER,
            response.status_code,
            retry_after=retry_after,
        )
        if response.status_code == 429:
            until = recorded_until
            if until is None:
                with Session(engine) as check:
                    until = limiter.blocked_until(check, LISTENBRAINZ_PROVIDER)
            if until is None:
                until = utcnow() + timedelta(minutes=1)
            raise limiter.ProviderBlocked(LISTENBRAINZ_PROVIDER, until)

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        mbid = (seed.mbid or "").strip()
        if not mbid or limit <= 0:
            return []
        url = f"{self._base_url}{LISTENBRAINZ_SIMILAR_PATH}"
        params = {"artist_mbids": mbid, "algorithm": self._algorithm}
        headers: dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Token {self._token}"
        self._admit()
        try:
            response = self._client.get(url, params=params, headers=headers)
        except httpx.HTTPError:
            raise ListenBrainzProviderError("ListenBrainz request failed") from None
        self._record(response)
        if response.status_code == 404:
            return []
        if response.status_code < 200 or response.status_code >= 300:
            raise ListenBrainzProviderError(
                f"ListenBrainz request failed with status {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise ListenBrainzProviderError("Invalid ListenBrainz response") from None

        parsed: list[tuple[str, str | None, float | None]] = []
        for row in _similar_rows(payload):
            raw_name = row.get("name") or row.get("artist_name") or row.get("artist")
            name = str(raw_name).strip() if raw_name is not None else ""
            if not name:
                continue
            raw_mbid = row.get("artist_mbid") or row.get("mbid")
            row_mbid = str(raw_mbid).strip() if raw_mbid is not None else ""
            raw_score = row.get("score")
            if raw_score is None:
                raw_score = row.get("similarity")
            parsed.append((name, row_mbid or None, _parse_similarity_score(raw_score)))
        if not parsed:
            return []
        max_score = max(
            (score for _, _, score in parsed if score is not None and score > 0),
            default=0.0,
        )
        results: list[SimilarArtist] = []
        for result_name, result_mbid, result_score in parsed[:limit]:
            if max_score > 0 and result_score is not None:
                similarity = max(0.0, min(1.0, result_score / max_score))
            else:
                similarity = 0.0
            results.append(
                SimilarArtist(
                    name=result_name,
                    mbid=result_mbid,
                    tidal_id=None,
                    similarity=similarity,
                    source="listenbrainz",
                )
            )
        return results


from musicbuddy.providers.listenbrainz.fake import (  # noqa: E402
    FakeListenBrainzProvider,
    FakeListenBrainzSimilarSource,
)


def provider_for(settings: Settings, db: Session | None = None) -> FreshReleasesProvider:
    if settings.demo_mode:
        return FakeListenBrainzProvider()
    base_url = settings.listenbrainz_url or LISTENBRAINZ_BASE_URL
    return ListenBrainzClient(base_url=base_url, db=db)


def relay_provider_for(
    settings: Settings,
    db: Session | None = None,
    client: httpx.Client | None = None,
) -> FakeListenBrainzProvider | ListenBrainzClient:
    if settings.demo_mode:
        return FakeListenBrainzProvider()
    base_url = settings.listenbrainz_url or LISTENBRAINZ_BASE_URL
    return ListenBrainzClient(base_url=base_url, client=client, db=db)


def similar_provider_for(
    settings: Settings,
    db: Session | None = None,
    client: httpx.Client | None = None,
) -> FakeListenBrainzSimilarSource | ListenBrainzSimilarClient:
    if settings.demo_mode:
        return FakeListenBrainzSimilarSource()
    base_url = settings.listenbrainz_labs_url or LISTENBRAINZ_LABS_URL
    return ListenBrainzSimilarClient(
        base_url=base_url,
        algorithm=settings.listenbrainz_similar_algorithm
        or LISTENBRAINZ_SIMILAR_ALGORITHM,
        token=settings.listenbrainz_app_token,
        client=client,
        db=db,
    )


__all__ = [
    "DEFAULT_FRESH_DAYS",
    "FakeListenBrainzProvider",
    "FakeListenBrainzSimilarSource",
    "FreshReleasesProvider",
    "LISTENBRAINZ_BASE_URL",
    "LISTENBRAINZ_FRESH_RELEASES_PATH",
    "LISTENBRAINZ_HOST",
    "LISTENBRAINZ_LABS_HOST",
    "LISTENBRAINZ_LABS_URL",
    "LISTENBRAINZ_PROVIDER",
    "LISTENBRAINZ_SIMILAR_ALGORITHM",
    "LISTENBRAINZ_SIMILAR_PATH",
    "LISTENBRAINZ_SUBMIT_LISTENS_PATH",
    "LISTENBRAINZ_VALIDATE_TOKEN_PATH",
    "MAX_SUBMIT_LISTENS",
    "ListenBrainzClient",
    "ListenBrainzProviderError",
    "ListenBrainzSimilarClient",
    "provider_for",
    "relay_provider_for",
    "similar_provider_for",
]
