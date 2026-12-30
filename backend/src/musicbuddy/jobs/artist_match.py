"""Metadata-only background matching of unlinked library artists on TIDAL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Artist, Job, Link
from musicbuddy.jobs import control, monitor
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    SourceProvider,
    TidalNotLinkedError,
    TidalProviderError,
    source_for,
)

ARTIST_MATCH_BATCH_SIZE = 20
LOOKUP_ERROR_REASON = "lookup_error"


def _extra(job: Job) -> dict[str, Any]:
    return dict(job.extra) if isinstance(job.extra, dict) else {}


def _int_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def _cursor(extra: dict[str, Any]) -> int:
    return max(0, _int_value(extra.get("cursor")))


def _through_id(extra: dict[str, Any]) -> int | None:
    raw = extra.get("through_id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw > 0:
        return raw
    return None


def _parse_since(extra: dict[str, Any]) -> datetime | None:
    raw = extra.get("since")
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _has_total(extra: dict[str, Any]) -> bool:
    raw = extra.get("total")
    return isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0


def _download_account(db: Session) -> tuple[int, int | None] | None:
    row = db.execute(
        select(Link.id, Link.user_id).where(Link.key == DOWNLOAD_LINK_KEY).limit(1)
    ).first()
    if row is None:
        return None
    return (int(row[0]), row[1])


def _skipped_counts(extra: dict[str, Any]) -> dict[str, int]:
    raw = extra.get("skipped")
    if not isinstance(raw, dict):
        return {}
    return {str(key): _int_value(value) for key, value in raw.items() if _int_value(value) > 0}


def _record_outcome(row: Job, *, artist_id: int, result: str) -> None:
    extra = _extra(row)
    checked = _int_value(extra.get("checked")) + 1
    matched = _int_value(extra.get("matched"))
    skipped = _skipped_counts(extra)
    if result == "matched":
        matched += 1
    else:
        skipped[result] = skipped.get(result, 0) + 1
    extra["cursor"] = int(artist_id)
    extra["checked"] = checked
    extra["matched"] = matched
    extra["skipped"] = skipped
    total = _int_value(extra.get("total"))
    row.progress = min(100, max(0, (checked * 100) // total)) if total > 0 else 0
    row.extra = extra
    row.heartbeat_at = utcnow()


def _unlinked_statement(since: datetime | None) -> Any:
    statement = select(Artist.id).where(Artist.tidal_id.is_(None))
    if since is not None:
        statement = statement.where(Artist.created_at > since)
    return statement


def _initial_bounds(db: Session, since: datetime | None) -> tuple[int, int | None]:
    statement = _unlinked_statement(since).with_only_columns(
        func.count(Artist.id), func.max(Artist.id)
    )
    raw_total, raw_max = db.execute(statement).one()
    return int(raw_total or 0), (int(raw_max) if raw_max is not None else None)


def _ensure_bounds(
    db: Session, job: Job, since: datetime | None
) -> tuple[int, int | None]:
    extra = _extra(job)
    if _has_total(extra) and "through_id" in extra:
        return _int_value(extra.get("total")), _through_id(extra)
    total, max_id = _initial_bounds(db, since)
    row = monitor._lock_running_job(db, job)
    fresh = _extra(row)
    if not _has_total(fresh):
        fresh["total"] = total
    if "through_id" not in fresh:
        fresh["through_id"] = max_id
    row.extra = fresh
    row.heartbeat_at = utcnow()
    db.commit()
    return _int_value(fresh.get("total")), _through_id(fresh)


def _count_unlinked(
    db: Session, since: datetime | None, through_id: int | None
) -> int:
    if through_id is None:
        return 0
    statement = _unlinked_statement(since).with_only_columns(func.count(Artist.id))
    statement = statement.where(Artist.id <= through_id)
    return int(db.scalar(statement) or 0)


def _batch_rows(
    db: Session,
    cursor: int,
    since: datetime | None,
    through_id: int | None,
) -> list[tuple[int, str, str | None]]:
    if through_id is None:
        return []
    statement = select(Artist.id, Artist.name, Artist.mbid).where(
        Artist.tidal_id.is_(None)
    )
    if cursor > 0:
        statement = statement.where(Artist.id > cursor)
    if since is not None:
        statement = statement.where(Artist.created_at > since)
    statement = statement.where(Artist.id <= through_id)
    raw_rows = db.execute(
        statement.order_by(Artist.id).limit(ARTIST_MATCH_BATCH_SIZE + 1)
    ).all()
    rows: list[tuple[int, str, str | None]] = []
    for raw_id, raw_name, raw_mbid in raw_rows:
        rows.append(
            (
                int(raw_id),
                str(raw_name),
                raw_mbid if isinstance(raw_mbid, str) else None,
            )
        )
    return rows


def _yield_job(db: Session, job: Job) -> None:
    row = monitor._lock_running_job(db, job)
    row.status = "queued"
    row.attempts = max(0, int(row.attempts or 0) - 1)
    row.claim_token = None
    row.heartbeat_at = None
    row.started_at = None
    row.finished_at = None
    row.error = None
    row.next_run = utcnow() + timedelta(seconds=1)
    db.commit()


def _summary_warning(remaining: int) -> str:
    if remaining == 1:
        return "1 artist still needs Match on TIDAL"
    return f"{remaining} artists still need Match on TIDAL"


def _finalize(
    db: Session, job: Job, since: datetime | None, through_id: int | None
) -> None:
    remaining = _count_unlinked(db, since, through_id)
    row = monitor._lock_running_job(db, job)
    extra = _extra(row)
    if remaining > 0:
        extra["warnings"] = [_summary_warning(remaining)]
    else:
        extra.pop("warnings", None)
    row.extra = extra
    row.heartbeat_at = utcnow()
    db.commit()


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Match unlinked library artists to TIDAL artist ids in resumable batches."""
    initial_extra = _extra(job)
    since = _parse_since(initial_extra)
    cursor = _cursor(initial_extra)
    _total, through_id = _ensure_bounds(db, job, since)
    rows = _batch_rows(db, cursor, since, through_id)
    if not rows:
        _finalize(db, job, since, through_id)
        return
    has_more = len(rows) > ARTIST_MATCH_BATCH_SIZE
    batch = rows[:ARTIST_MATCH_BATCH_SIZE]
    account = _download_account(db)
    if account is None:
        db.rollback()
        return
    name_index = monitor.artist_name_index(db)
    control.checkpoint(db, job)

    source: SourceProvider | None = None
    try:
        try:
            source = source_for(db, settings)
        except ProviderBlocked:
            db.rollback()
            raise
        except TidalNotLinkedError:
            db.rollback()
            return
        for artist_id, name, mbid in batch:
            if _download_account(db) != account:
                db.rollback()
                return
            control.checkpoint(db, job)
            result: str | None = None
            match: Any = None
            try:
                match = source.match_artist_name(name, mbid)
            except ProviderBlocked:
                raise
            except TidalNotLinkedError:
                return
            except TidalProviderError:
                result = LOOKUP_ERROR_REASON
            row = monitor._lock_running_job(db, job)
            if _download_account(db) != account:
                db.rollback()
                return
            if result is None:
                result = monitor.apply_artist_match(
                    db, artist_id, name, mbid, match, name_index=name_index
                )
            _record_outcome(row, artist_id=artist_id, result=result)
            db.commit()
    finally:
        if source is not None:
            monitor._close_provider(source)

    if has_more:
        _yield_job(db, job)
        return
    _finalize(db, job, since, through_id)


__all__ = ["handle"]
