"""Discovery refresh job with auto-add and promotion (DIS-07, DIS-09, USR-04)."""

from __future__ import annotations

import hashlib
import importlib
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import func, literal_column, select, text, update
from sqlalchemy.orm import Session

from musicbuddy.core import quota
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.core.settings_store import load as load_settings
from musicbuddy.db.discovery import (
    DiscoveryAutoAdd,
    DiscoveryPrefs,
    Recommendation,
)
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist, Job
from musicbuddy.discovery import actions
from musicbuddy.discovery.engine import (
    RefreshPlan,
    prepare_refresh,
    publish_refresh,
    visible,
)
from musicbuddy.discovery.sources import (
    ArtistInfo,
    DiscoveryProviders,
    SeedArtist,
    SimilarArtist,
    call_with_on_page,
)
from musicbuddy.jobs import control
from musicbuddy.listening.rules import normalize_text

AUTO_ADD_WINDOW = timedelta(days=7)


class DiscoveryJobError(RuntimeError):
    """Raised when a discovery job is malformed or unsupported."""


class _HeartbeatSimilar:
    name: str
    requires_mbid: bool

    def __init__(self, source: Any, heartbeat: Callable[[], None]) -> None:
        self._source = source
        self._heartbeat = heartbeat
        self.name = str(getattr(source, "name", "") or "")
        self.requires_mbid = bool(getattr(source, "requires_mbid", False))

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        self._heartbeat()
        found: list[SimilarArtist] = self._source.similar(seed, limit)
        self._heartbeat()
        return found


class _HeartbeatEnricher:
    def __init__(self, enricher: Any, heartbeat: Callable[[], None]) -> None:
        self._enricher = enricher
        self._heartbeat = heartbeat

    def enrich(
        self, name: str, mbid: str | None, tidal_id: str | None
    ) -> ArtistInfo | None:
        self._heartbeat()
        info: ArtistInfo | None = self._enricher.enrich(name, mbid, tidal_id)
        self._heartbeat()
        return info


class _HeartbeatFavorites:
    def __init__(self, source: Any, heartbeat: Callable[[], None]) -> None:
        self._source = source
        self._heartbeat = heartbeat

    def favorites(
        self,
        user_id: int,
        on_page: Callable[[], None] | None = None,
    ) -> list[tuple[str, str | None, str | None]]:
        self._heartbeat()
        rows: list[tuple[str, str | None, str | None]] = list(
            call_with_on_page(
                self._source.favorites,
                user_id,
                on_page=on_page or self._heartbeat,
            )
        )
        self._heartbeat()
        return rows


class _HeartbeatCatalog:
    def __init__(self, catalog: Any, heartbeat: Callable[[], None]) -> None:
        self._catalog = catalog
        self._heartbeat = heartbeat

    def resolve_artist(self, name: str, mbid: str | None) -> str | None:
        self._heartbeat()
        tidal_id: str | None = self._catalog.resolve_artist(name, mbid)
        self._heartbeat()
        return tidal_id

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        self._heartbeat()
        album: dict[str, Any] | None = call_with_on_page(
            self._catalog.top_album,
            artist_tidal_id,
            on_page=on_page or self._heartbeat,
        )
        self._heartbeat()
        return album


class _PrefetchedCatalog:
    """Catalog values read before the final write transaction."""

    def __init__(
        self,
        resolved: dict[tuple[str, str | None], str | None],
        albums: dict[str, dict[str, Any] | None],
        auto_add_artist_keys: set[str] | None = None,
    ) -> None:
        self._resolved = resolved
        self._albums = albums
        self.auto_add_artist_keys = set(auto_add_artist_keys or ())

    def resolve_artist(self, name: str, mbid: str | None) -> str | None:
        return self._resolved.get((name, mbid))

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        del on_page
        album = self._albums.get(artist_tidal_id)
        if isinstance(album, dict):
            return dict(album)
        return None


def _provider_error_label(exc: BaseException) -> str:
    label = type(exc).__name__
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return f"{label} status={status_code}"
    return label


class _CatalogPrefetcher:
    def __init__(
        self,
        catalog: Any,
        heartbeat: Callable[[], None],
        warnings: list[str],
    ) -> None:
        self._catalog = catalog
        self._heartbeat = heartbeat
        self._warnings = warnings
        self._resolved: dict[tuple[str, str | None], str | None] = {}
        self._albums: dict[str, dict[str, Any] | None] = {}
        self.failures = 0
        self.blocked = False

    def _record_error(
        self,
        operation: str,
        subject: str,
        exc: BaseException,
    ) -> None:
        self.failures += 1
        if isinstance(exc, ProviderBlocked):
            self.blocked = True
        message = (
            f"catalog {operation} failed for {subject} "
            f"({_provider_error_label(exc)})"
        )
        if message not in self._warnings:
            self._warnings.append(message)

    def resolve(self, name: str, mbid: str | None) -> str | None:
        key = (name, mbid)
        if key in self._resolved:
            return self._resolved[key]
        if self.blocked:
            self._resolved[key] = None
            return None
        try:
            value: str | None = self._catalog.resolve_artist(name, mbid)
        except control.JobStopped:
            raise
        except Exception as exc:
            self._record_error("resolve_artist", str(name), exc)
            value = None
        self._resolved[key] = value
        return value

    def top_album(self, artist_tidal_id: str) -> dict[str, Any] | None:
        if artist_tidal_id in self._albums:
            return self._albums[artist_tidal_id]
        if self.blocked:
            self._albums[artist_tidal_id] = None
            return None
        try:
            album: dict[str, Any] | None = call_with_on_page(
                self._catalog.top_album,
                artist_tidal_id,
                on_page=self._heartbeat,
            )
        except control.JobStopped:
            raise
        except Exception as exc:
            self._record_error("top_album", artist_tidal_id, exc)
            album = None
        self._albums[artist_tidal_id] = album
        return album

    def wrapper(
        self,
        auto_add_artist_keys: set[str] | None = None,
    ) -> _PrefetchedCatalog:
        return _PrefetchedCatalog(
            self._resolved,
            self._albums,
            auto_add_artist_keys,
        )


def _providers_for(db: Session, settings: Settings) -> DiscoveryProviders:
    module = importlib.import_module("musicbuddy.discovery.providers")
    resolver = cast(Any, module.providers_for)
    return cast(DiscoveryProviders, resolver(db, settings))


def _advisory_lock_key(*parts: object) -> int:
    value = ":".join(str(part) for part in parts)
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _lock_auto_add(db: Session, user_id: int) -> None:
    key = _advisory_lock_key("discovery_auto_add", user_id)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _record_warning(job: Job, message: str) -> None:
    cleaned = str(message or "").strip().splitlines()[0] if str(message or "").strip() else ""
    if not cleaned:
        return
    if len(cleaned) > 500:
        cleaned = cleaned[:497] + "..."
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    warnings = extra.get("warnings")
    items = list(warnings) if isinstance(warnings, list) else []
    if cleaned not in items:
        items.append(cleaned)
    extra["warnings"] = items
    job.extra = extra


def _heartbeat(db: Session, job: Job, expected_token: str | None) -> None:
    if expected_token is None:
        db.rollback()
        raise control.JobStopped("missing")
    if control.shutdown_requested():
        db.rollback()
        raise control.ShutdownRequested()
    result = cast(
        Any,
        db.execute(
            update(Job)
            .where(
                Job.id == job.id,
                Job.claim_token == expected_token,
                func.lower(func.trim(Job.status)) == "running",
            )
            .values(heartbeat_at=utcnow())
        ),
    )
    if int(result.rowcount or 0) != 1:
        db.rollback()
        raise control.JobStopped("lost")
    db.commit()


def _lock_running_job(
    db: Session,
    job: Job,
    expected_token: str | None,
) -> Job:
    row = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        db.rollback()
        raise control.JobStopped("missing")
    status = str(row.status or "").strip().lower()
    if (
        expected_token is None
        or status != "running"
        or row.claim_token != expected_token
    ):
        db.rollback()
        raise control.JobStopped(status)
    return row


def _with_heartbeat(
    providers: DiscoveryProviders,
    heartbeat: Callable[[], None],
) -> DiscoveryProviders:
    return DiscoveryProviders(
        similar=[_HeartbeatSimilar(source, heartbeat) for source in providers.similar],
        enricher=(
            _HeartbeatEnricher(providers.enricher, heartbeat)
            if providers.enricher is not None
            else None
        ),
        favorites=(
            _HeartbeatFavorites(providers.favorites, heartbeat)
            if providers.favorites is not None
            else None
        ),
        catalog=(
            _HeartbeatCatalog(providers.catalog, heartbeat)
            if providers.catalog is not None
            else None
        ),
    )


def _find_existing_artist(
    db: Session,
    rec: Recommendation,
    effective_tidal_id: str | None,
) -> Artist | None:
    mbid = rec.artist_mbid.strip() if rec.artist_mbid else None
    if mbid:
        found = db.scalar(
            select(Artist).where(Artist.mbid == mbid).order_by(Artist.id).limit(1)
        )
        if found is not None:
            return found
    if effective_tidal_id:
        found = db.scalar(
            select(Artist)
            .where(Artist.tidal_id == effective_tidal_id)
            .order_by(Artist.id)
            .limit(1)
        )
        if found is not None:
            return found
    normalized = normalize_text(rec.name) if rec.name else ""
    if not normalized:
        return None
    rows = db.scalars(
        select(Artist)
        .where(literal_column(_normalized_sql("artists.name")) == normalized)
        .order_by(Artist.id)
        .limit(2)
    ).all()
    if len(rows) != 1:
        return None
    candidate = rows[0]
    if mbid and candidate.mbid and candidate.mbid != mbid:
        return None
    if (
        effective_tidal_id
        and candidate.tidal_id
        and candidate.tidal_id != effective_tidal_id
    ):
        return None
    return candidate


def _prefetch_providers(
    db: Session,
    providers: DiscoveryProviders,
    app: AppSettings,
    now: datetime,
    user_id: int,
    rows: list[Recommendation],
    heartbeat: Callable[[], None],
    warnings: list[str] | None = None,
) -> DiscoveryProviders:
    if providers.catalog is None:
        return providers
    warning_items = warnings if warnings is not None else []
    prefetcher = _CatalogPrefetcher(
        providers.catalog, heartbeat, warning_items
    )
    prefetched_keys: set[str] = set()
    prefs = db.get(DiscoveryPrefs, user_id)
    if prefs is not None and prefs.auto_add and int(prefs.weekly_cap) > 0:
        window_start = now - AUTO_ADD_WINDOW
        recent = db.scalar(
            select(func.count())
            .select_from(DiscoveryAutoAdd)
            .where(
                DiscoveryAutoAdd.user_id == user_id,
                DiscoveryAutoAdd.created_at >= window_start,
            )
        )
        remaining = int(prefs.weekly_cap) - int(recent or 0)
        if remaining > 0:
            existing = set(
                db.scalars(
                    select(DiscoveryAutoAdd.artist_key).where(
                        DiscoveryAutoAdd.user_id == user_id
                    )
                ).all()
            )
            eligible = [
                rec
                for rec in rows
                if int(rec.score) >= int(prefs.min_score)
                and rec.artist_key not in existing
            ]
            eligible.sort(
                key=lambda rec: (
                    -int(rec.score),
                    -float(rec.raw_score),
                    int(rec.id) if rec.id is not None else 0,
                    rec.artist_key,
                )
            )
            eligible = list(visible(db, user_id, eligible, now))
            found = 0
            attempts = 0
            max_attempts = remaining + 3
            for rec in eligible:
                if (
                    found >= remaining
                    or attempts >= max_attempts
                    or prefetcher.blocked
                ):
                    break
                attempts += 1
                effective_tidal_id = rec.tidal_id.strip() if rec.tidal_id else ""
                if not effective_tidal_id:
                    failures_before = prefetcher.failures
                    resolved = prefetcher.resolve(rec.name, rec.artist_mbid)
                    if prefetcher.blocked:
                        break
                    if prefetcher.failures > failures_before:
                        continue
                    effective_tidal_id = resolved.strip() if resolved else ""
                existing_artist = _find_existing_artist(
                    db, rec, effective_tidal_id or None
                )
                album_tidal_id = ""
                if existing_artist is not None and existing_artist.tidal_id:
                    album_tidal_id = existing_artist.tidal_id.strip()
                if not album_tidal_id:
                    album_tidal_id = effective_tidal_id
                if not album_tidal_id:
                    continue
                failures_before = prefetcher.failures
                album = prefetcher.top_album(album_tidal_id)
                if prefetcher.blocked:
                    break
                if prefetcher.failures > failures_before:
                    continue
                if album is not None:
                    prefetched_keys.add(rec.artist_key)
                    found += 1
                    if found >= remaining:
                        break

    entries = list(
        db.scalars(
            select(DiscoveryAutoAdd)
            .where(
                DiscoveryAutoAdd.user_id == user_id,
                DiscoveryAutoAdd.promoted_at.is_(None),
            )
            .order_by(DiscoveryAutoAdd.id.asc())
        ).all()
    )
    for entry in entries:
        artist = (
            db.get(Artist, int(entry.artist_id))
            if entry.artist_id is not None
            else None
        )
        if artist is not None:
            mbid: str | None = artist.mbid
            name: str | None = artist.name
            tidal_id: str | None = artist.tidal_id
        else:
            mbid, key_name = _key_identity(entry.artist_key)
            name = key_name
            tidal_id = None
        plays = _plays_since(
            db,
            user_id,
            int(entry.artist_id) if entry.artist_id is not None else None,
            mbid,
            name,
            entry.created_at,
        )
        if plays < int(app.discovery.promote_plays):
            continue
        if not tidal_id and not prefetcher.blocked:
            prefetcher.resolve(name or entry.artist_key, mbid)

    return DiscoveryProviders(
        similar=providers.similar,
        enricher=providers.enricher,
        favorites=providers.favorites,
        catalog=prefetcher.wrapper(prefetched_keys),
    )


def _apply_auto_add(
    db: Session,
    settings: Settings,
    user: User,
    app: AppSettings,
    providers: DiscoveryProviders,
    now: datetime,
    job: Job | None = None,
) -> None:
    del app
    prefs = db.get(DiscoveryPrefs, int(user.id))
    if prefs is None or not prefs.auto_add:
        return
    _lock_auto_add(db, int(user.id))
    window_start = now - AUTO_ADD_WINDOW
    recent = db.scalar(
        select(func.count())
        .select_from(DiscoveryAutoAdd)
        .where(
            DiscoveryAutoAdd.user_id == user.id,
            DiscoveryAutoAdd.created_at >= window_start,
        )
    )
    count = int(recent or 0)
    if count >= int(prefs.weekly_cap):
        return
    rows = list(
        db.scalars(
            select(Recommendation)
            .where(
                Recommendation.user_id == user.id,
                Recommendation.score >= prefs.min_score,
            )
            .order_by(
                Recommendation.score.desc(),
                Recommendation.raw_score.desc(),
                Recommendation.id.asc(),
            )
        ).all()
    )
    rows = visible(db, int(user.id), rows, now)
    existing = set(
        db.scalars(
            select(DiscoveryAutoAdd.artist_key).where(
                DiscoveryAutoAdd.user_id == user.id
            )
        ).all()
    )
    allowed = getattr(providers.catalog, "auto_add_artist_keys", None)
    for rec in rows:
        if count >= int(prefs.weekly_cap):
            break
        if rec.artist_key in existing:
            continue
        if allowed is not None and rec.artist_key not in allowed:
            continue
        try:
            with db.begin_nested():
                outcome = actions.grab_album(
                    db, settings, user, rec, providers, auto=True
                )
                if outcome.get("status") != "no_album":
                    db.add(
                        DiscoveryAutoAdd(
                            user_id=int(user.id),
                            artist_id=outcome.get("artist_id"),
                            artist_key=rec.artist_key,
                            album_job_id=outcome.get("job_id"),
                            created_at=now,
                        )
                    )
                    db.flush()
        except quota.QuotaExceeded:
            break
        except actions.ArtistIdentityConflict:
            if job is not None:
                _record_warning(
                    job, f"artist identity conflict: {rec.artist_key}"
                )
            continue
        if outcome.get("status") == "no_album":
            continue
        existing.add(rec.artist_key)
        count += 1


def _normalized_sql(expr: str) -> str:
    return (
        "btrim(regexp_replace(regexp_replace(lower("
        + expr
        + "), '[^[:alnum:][:space:]]|_', ' ', 'g'), '[[:space:]]+', ' ', 'g'))"
    )


def _key_identity(artist_key: str) -> tuple[str | None, str | None]:
    if artist_key.startswith("mbid:"):
        return artist_key[len("mbid:") :] or None, None
    if artist_key.startswith("name:"):
        return None, artist_key[len("name:") :] or None
    return None, None


def _plays_since(
    db: Session,
    user_id: int,
    artist_id: int | None,
    mbid: str | None,
    name: str | None,
    since: datetime,
) -> int:
    conditions: list[str] = []
    params: dict[str, Any] = {"user_id": user_id, "since": since}
    if artist_id is not None:
        conditions.append("l.artist_id = :artist_id")
        params["artist_id"] = artist_id
    if mbid:
        conditions.append(
            "coalesce(nullif(btrim(a.mbid), ''), "
            "nullif(btrim(l.artist_mbids->>0), '')) = :mbid"
        )
        params["mbid"] = mbid
    normalized = normalize_text(name) if name else ""
    if normalized:
        effective_name = "coalesce(nullif(btrim(a.name), ''), l.artist_name)"
        conditions.append(_normalized_sql(effective_name) + " = :normalized_name")
        params["normalized_name"] = normalized
    if not conditions:
        return 0
    sql = (
        "SELECT count(*) FROM listens AS l "
        "LEFT JOIN artists AS a ON a.id = l.artist_id "
        "WHERE l.user_id = :user_id AND l.listened_at >= :since AND ("
        + " OR ".join(conditions)
        + ")"
    )
    return int(db.execute(text(sql), params).scalar_one() or 0)


def _promote(
    db: Session,
    settings: Settings,
    user: User,
    app: AppSettings,
    providers: DiscoveryProviders,
    now: datetime,
    job: Job | None = None,
) -> None:
    entries = list(
        db.scalars(
            select(DiscoveryAutoAdd)
            .where(
                DiscoveryAutoAdd.user_id == user.id,
                DiscoveryAutoAdd.promoted_at.is_(None),
            )
            .order_by(DiscoveryAutoAdd.id.asc())
        ).all()
    )
    for entry in entries:
        artist = (
            db.get(Artist, int(entry.artist_id))
            if entry.artist_id is not None
            else None
        )
        mbid: str | None
        name: str | None
        tidal_id: str | None
        if artist is not None:
            mbid = artist.mbid
            name = artist.name
            tidal_id = artist.tidal_id
        else:
            mbid, key_name = _key_identity(entry.artist_key)
            name = key_name
            tidal_id = None
        plays = _plays_since(
            db,
            int(user.id),
            int(entry.artist_id) if entry.artist_id is not None else None,
            mbid,
            name,
            entry.created_at,
        )
        if plays < int(app.discovery.promote_plays):
            continue
        rec = Recommendation(
            user_id=int(user.id),
            artist_key=entry.artist_key,
            name=name or entry.artist_key,
            artist_mbid=mbid,
            tidal_id=tidal_id,
            score=0,
            raw_score=0.0,
        )
        try:
            with db.begin_nested():
                outcome = actions.add_and_monitor(
                    db, settings, user, rec, providers
                )
                entry.promoted_at = now
                if (
                    entry.artist_id is None
                    and outcome.get("artist_id") is not None
                ):
                    entry.artist_id = int(outcome["artist_id"])
                db.flush()
        except quota.QuotaExceeded:
            break
        except actions.ArtistIdentityConflict:
            if job is not None:
                _record_warning(
                    job, f"artist identity conflict: {entry.artist_key}"
                )
            continue


def _refresh_scope(
    db: Session,
    job: Job,
    settings: Settings,
    app: AppSettings,
    providers: DiscoveryProviders,
    now: datetime,
    user_id: int | None,
    claim_token: str | None,
) -> None:
    def heartbeat() -> None:
        _heartbeat(db, job, claim_token)

    wrapped = _with_heartbeat(providers, heartbeat)
    plan: RefreshPlan = prepare_refresh(
        db, wrapped, app.discovery, now, user_id, heartbeat=heartbeat
    )
    write_providers = wrapped
    if plan.published and user_id is not None:
        write_providers = _prefetch_providers(
            db,
            wrapped,
            app,
            now,
            user_id,
            plan.rows,
            heartbeat,
            plan.warnings,
        )

    row = _lock_running_job(db, job, claim_token)
    for warning in plan.warnings:
        _record_warning(row, warning)

    if plan.published:
        publish_refresh(db, plan)
        if user_id is not None:
            user = db.get(User, user_id)
            if user is not None:
                _apply_auto_add(
                    db,
                    settings,
                    user,
                    app,
                    write_providers,
                    now,
                    job=row,
                )
                _promote(
                    db,
                    settings,
                    user,
                    app,
                    write_providers,
                    now,
                    job=row,
                )
    row.heartbeat_at = utcnow()
    db.commit()


def _parse_user_id(payload: dict[str, Any]) -> int:
    raw = payload.get("user_id")
    if raw is None or isinstance(raw, bool):
        raise DiscoveryJobError("discovery_refresh scope 'user' requires user_id")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise DiscoveryJobError(
            "discovery_refresh scope 'user' requires an integer user_id"
        ) from exc


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Run discovery refresh for all active users, the household, or one user."""
    claim_token = job.claim_token
    kind = str(job.kind or "").strip().lower()
    if kind != "discovery_refresh":
        raise DiscoveryJobError(f"Unsupported discovery job kind: {job.kind!r}")
    payload = job.payload if isinstance(job.payload, dict) else {}
    scope = str(payload.get("scope") or "all").strip().lower()
    if scope not in ("all", "user", "household"):
        raise DiscoveryJobError(f"Unknown discovery_refresh scope: {scope!r}")

    app = load_settings(db, settings.app_key)
    providers = _providers_for(db, settings)
    now = utcnow()

    if scope == "user":
        user_id = _parse_user_id(payload)
        if db.get(User, user_id) is None:
            db.commit()
            return
        _refresh_scope(
            db, job, settings, app, providers, now, user_id, claim_token
        )
        return

    if scope == "all":
        user_ids = list(
            db.scalars(
                select(User.id).where(User.disabled.is_(False)).order_by(User.id)
            ).all()
        )
        for raw_user_id in user_ids:
            _refresh_scope(
                db,
                job,
                settings,
                app,
                providers,
                now,
                int(raw_user_id),
                claim_token,
            )
        _refresh_scope(db, job, settings, app, providers, now, None, claim_token)
        return

    _refresh_scope(db, job, settings, app, providers, now, None, claim_token)


__all__ = ["DiscoveryJobError", "handle"]
