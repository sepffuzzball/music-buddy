"""Quality-upgrade scan and duplicate detection/resolution jobs (LIB-04, LIB-05)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from musicbuddy.core import recycle, settings_store
from musicbuddy.core.album_lock import album_lock_for
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen
from musicbuddy.db.music import Album, Artist, Job, ReviewItem, Track
from musicbuddy.jobs.control import JobStopped, checkpoint
from musicbuddy.jobs.dispatch import enqueue, request_job
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.library.quality_rules import (
    TrackRef,
    group_duplicates,
    is_compilation,
    needs_upgrade,
    pick_keep,
    tidal_best_quality,
)
from musicbuddy.providers.tidal import TidalProviderError, source_for

QUALITY_BATCH_SIZE = 50
KEEPER_MISSING_DETAIL = (
    "The copy you chose is no longer there. Rescan duplicates and try again."
)
KEEPER_CHANGED_DETAIL = "The duplicate group changed since it was loaded"


class QualityJobError(RuntimeError):
    """Raised when a quality or duplicate job cannot complete."""


class KeeperMissing(RuntimeError):
    """The chosen keeper copy is gone, outside the library, or unreadable."""


class KeeperChanged(RuntimeError):
    """A retry asked for a different keeper than the one already persisted."""


class DuplicateNotOpen(ValueError):
    """The duplicate review item is no longer open."""


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _local_quality(track: Track) -> dict[str, Any] | None:
    extra = track.extra if isinstance(track.extra, dict) else {}
    quality = extra.get("quality")
    if isinstance(quality, dict):
        return dict(quality)
    if isinstance(quality, str) and quality.strip():
        return tidal_best_quality({"quality": quality})
    return None


def _track_ref(
    track: Track,
    album_track_count: int,
    *,
    compilation: bool = False,
    album_kind: str | None = None,
    artist: str | None = None,
) -> TrackRef:
    extra = track.extra if isinstance(track.extra, dict) else {}
    metadata_raw = extra.get("metadata")
    metadata: dict[str, Any] = metadata_raw if isinstance(metadata_raw, dict) else {}
    disc = _int_or_none(extra.get("disc_number"))
    if disc is None:
        disc = _int_or_none(metadata.get("disc"))
    position = _int_or_none(extra.get("track_number"))
    if position is None:
        position = _int_or_none(metadata.get("track"))
    return TrackRef(
        id=int(track.id),
        album_id=int(track.album_id),
        isrc=track.isrc,
        mbid=track.mbid,
        disc=disc,
        position=position,
        quality=_local_quality(track) or {},
        album_track_count=album_track_count,
        created_at=track.created_at,
        path=track.path,
        title=track.title,
        compilation=compilation,
        album_kind=album_kind,
        artist=artist,
    )


def _handle_quality_scan(db: Session, job: Job, settings: Settings) -> None:
    app = settings_store.load(db)
    if not app.library.upgrades_enabled:
        job.progress = 100
        db.commit()
        return
    total = int(
        db.scalar(select(func.count(Album.id)).where(Album.tidal_id.is_not(None))) or 0
    )
    if total == 0:
        job.progress = 100
        db.commit()
        return

    source = source_for(db, settings)
    processed = 0
    last_id: int | None = None
    while True:
        checkpoint(db, job)
        statement = (
            select(Album)
            .where(Album.tidal_id.is_not(None))
            .order_by(Album.id)
            .limit(QUALITY_BATCH_SIZE)
        )
        if last_id is not None:
            statement = statement.where(Album.id > last_id)
        albums = list(db.scalars(statement).all())
        if not albums:
            break
        for album in albums:
            last_id = int(album.id)
            processed += 1
            tidal_id = str(album.tidal_id or "").strip()
            if tidal_id:
                tracks = list(
                    db.scalars(
                        select(Track).where(Track.album_id == album.id).order_by(Track.id)
                    ).all()
                )
                local_qualities = [_local_quality(track) for track in tracks]
                if any(quality is not None for quality in local_qualities):
                    album_meta: dict[str, Any] | None = None
                    try:
                        raw_album = source.album(tidal_id)
                    except ProviderBlocked:
                        raise
                    except TidalProviderError:
                        raw_album = None
                    if isinstance(raw_album, dict):
                        album_meta = raw_album
                    available = tidal_best_quality(album_meta)
                    if available is not None and any(
                        quality is not None and needs_upgrade(quality, available)
                        for quality in local_qualities
                    ):
                        download, _created = request_job(
                            db,
                            "download",
                            {"tidal_id": tidal_id},
                            owner_id=None,
                            priority=PRIORITY["upgrade"],
                            needs_approval=False,
                        )
                        extra = (
                            dict(download.extra)
                            if isinstance(download.extra, dict)
                            else {}
                        )
                        extra["upgrade"] = True
                        download.extra = extra
            job.progress = int(processed * 100 / total) if total else 100
            db.commit()
    job.progress = 100
    db.commit()


def _candidate_track_ids(candidates: Any) -> list[int]:
    raw_items: Any = candidates
    if isinstance(candidates, dict):
        raw_items = candidates.get("track_ids", candidates.get("ids", []))
    if not isinstance(raw_items, list):
        return []
    ids: list[int] = []
    for entry in raw_items:
        raw = entry
        if isinstance(entry, dict):
            raw = entry.get("track_id", entry.get("id"))
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    return ids


def _upsert_duplicate_item(
    db: Session,
    dedupe_key: str,
    track_ids: list[int],
    recommended_track_id: int,
) -> ReviewItem:
    item = db.scalar(
        select(ReviewItem)
        .where(
            ReviewItem.kind == "duplicate",
            ReviewItem.status == "open",
            ReviewItem.dedupe_key == dedupe_key,
        )
        .order_by(ReviewItem.id)
        .limit(1)
    )
    if item is None:
        wanted = set(track_ids)
        open_items = db.scalars(
            select(ReviewItem)
            .where(ReviewItem.kind == "duplicate", ReviewItem.status == "open")
            .order_by(ReviewItem.id)
        ).all()
        for candidate in open_items:
            if set(_candidate_track_ids(candidate.candidates)) & wanted:
                item = candidate
                break
    if item is None:
        item = ReviewItem(
            kind="duplicate",
            status="open",
            candidates=list(track_ids),
            recommended_track_id=recommended_track_id,
            dedupe_key=dedupe_key,
        )
        db.add(item)
        db.flush()
        return item
    item.candidates = list(track_ids)
    item.recommended_track_id = recommended_track_id
    item.dedupe_key = dedupe_key
    db.flush()
    return item


def _handle_duplicate_scan(db: Session, job: Job, settings: Settings) -> None:
    app = settings_store.load(db)
    policy = app.library.duplicates_policy
    checkpoint(db, job)
    tracks = list(
        db.scalars(
            select(Track)
            .where(or_(Track.isrc.is_not(None), Track.mbid.is_not(None)))
            .order_by(Track.id)
        ).all()
    )
    if not tracks:
        job.progress = 100
        db.commit()
        return
    count_rows = db.execute(
        select(Track.album_id, func.count(Track.id)).group_by(Track.album_id)
    ).all()
    counts = {int(album_id): int(count) for album_id, count in count_rows}
    album_ids = {int(track.album_id) for track in tracks}
    albums = {
        int(album.id): album
        for album in db.scalars(select(Album).where(Album.id.in_(album_ids))).all()
    }
    artist_ids = {int(album.artist_id) for album in albums.values()}
    artists = {
        int(artist.id): artist
        for artist in db.scalars(select(Artist).where(Artist.id.in_(artist_ids))).all()
    }
    refs: list[TrackRef] = []
    for track in tracks:
        album = albums.get(int(track.album_id))
        artist = artists.get(int(album.artist_id)) if album is not None else None
        album_kind = album.kind if album is not None else None
        artist_name = artist.name if artist is not None else None
        compilation = is_compilation(
            kind=album_kind,
            extra=album.extra if album is not None else None,
            artist=artist_name,
        )
        refs.append(
            _track_ref(
                track,
                counts.get(int(track.album_id), 0),
                compilation=compilation,
                album_kind=album_kind,
                artist=artist_name,
            )
        )
    groups = group_duplicates(refs)
    for group in groups:
        checkpoint(db, job)
        ordered = sorted(group, key=lambda ref: ref.id)
        track_ids = [int(ref.id) for ref in ordered]
        keep = pick_keep(ordered)
        dedupe_key = "dup:" + ",".join(str(track_id) for track_id in track_ids)
        item = _upsert_duplicate_item(db, dedupe_key, track_ids, int(keep.id))
        if policy == "keep_best" and not group.ambiguous:
            resolve_duplicate(db, settings, item, int(keep.id), job=job)
        else:
            db.commit()
    job.progress = 100
    db.commit()


def _track_file(root: Path, raw_path: str) -> Path:
    relative = Path(raw_path)
    if not raw_path or relative.is_absolute() or not relative.parts:
        raise ValueError(f"Track path is outside the library: {raw_path!r}")
    if any(part in ("", ".", "..") for part in relative.parts):
        raise ValueError(f"Track path is outside the library: {raw_path!r}")
    candidate = root / relative
    if not candidate.resolve().is_relative_to(root):
        raise ValueError(f"Track path is outside the library: {raw_path!r}")
    return candidate


def _persisted_plan(item: ReviewItem) -> tuple[int, dict[int, str]] | None:
    if not isinstance(item.proposed, dict):
        return None
    raw_keep = item.proposed.get("keep_track_id")
    keep_id = _int_or_none(raw_keep)
    if keep_id is None:
        return None
    ops: dict[int, str] = {}
    raw_ops = item.proposed.get("ops")
    if isinstance(raw_ops, list):
        for entry in raw_ops:
            if not isinstance(entry, dict):
                continue
            track_id = _int_or_none(entry.get("track_id"))
            op_id = entry.get("op_id")
            if track_id is not None and isinstance(op_id, str) and op_id.strip():
                ops[track_id] = op_id.strip()
    return keep_id, ops


def _lock_review_item(db: Session, item_id: int) -> ReviewItem | None:
    return db.execute(
        select(ReviewItem)
        .where(ReviewItem.id == item_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _load_tracks(db: Session, track_ids: set[int], *, fresh: bool = False) -> dict[int, Track]:
    if not track_ids:
        return {}
    statement = select(Track).where(Track.id.in_(sorted(track_ids))).order_by(Track.id)
    if fresh:
        statement = statement.execution_options(populate_existing=True)
    return {int(track.id): track for track in db.scalars(statement).all()}


def _readable_audio(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        audio = MutagenFile(str(path))
    except Exception:
        return False
    return audio is not None


def _keeper_path(root: Path, track: Track) -> Path:
    try:
        path = _track_file(root, track.path)
    except ValueError as exc:
        raise KeeperMissing(KEEPER_MISSING_DETAIL) from exc
    if not path.is_file() or not _readable_audio(path):
        raise KeeperMissing(KEEPER_MISSING_DETAIL)
    return path


def _lock_albums(db: Session, album_ids: list[int]) -> None:
    for album_id in sorted(set(int(album_id) for album_id in album_ids)):
        album_lock_for(db, album_id)


def _revalidate_job_claim(
    db: Session, job: Job, expected_token: str | None
) -> None:
    row = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        raise JobStopped("missing")
    status = str(row.status or "").strip().lower()
    if status != "running" or row.claim_token != expected_token:
        raise JobStopped(status)
    row.heartbeat_at = utcnow()


def _proposed_payload(keep_id: int, ops: dict[int, str]) -> dict[str, Any]:
    return {
        "keep_track_id": int(keep_id),
        "ops": [
            {"track_id": int(track_id), "op_id": ops[track_id]}
            for track_id in sorted(ops)
        ],
    }


def resolve_duplicate(
    db: Session,
    settings: Settings,
    item: ReviewItem,
    keep_track_id: int,
    *,
    job: Job | None = None,
) -> None:
    """Keep ``keep_track_id`` and recycle/delete every other candidate track."""
    expected_claim_token = job.claim_token if job is not None else None
    if item.id is None:
        raise ValueError("Review item has not been saved")
    item_id = int(item.id)
    root = Path(settings.library_path).resolve()
    locked = _lock_review_item(db, item_id)
    if locked is None:
        raise ValueError("Review item not found")
    if locked.status != "open":
        raise DuplicateNotOpen("Review item is not open")
    candidate_ids = sorted(set(_candidate_track_ids(locked.candidates)))
    if not candidate_ids:
        raise ValueError("Review item has no candidate tracks")
    persisted = _persisted_plan(locked)
    requested = int(keep_track_id)
    if persisted is not None:
        keep_id, stored_ops = persisted
        if requested != keep_id:
            raise KeeperChanged(KEEPER_CHANGED_DETAIL)
        if stored_ops:
            ops = {
                track_id: op_id
                for track_id, op_id in stored_ops.items()
                if track_id != keep_id
            }
        else:
            ops = {
                candidate_id: f"duplicate:{item_id}:{candidate_id}"
                for candidate_id in candidate_ids
                if candidate_id != keep_id
            }
    else:
        if requested not in candidate_ids:
            raise ValueError(f"keep_track_id {requested} is not a candidate")
        keep_id = requested
        ops = {
            candidate_id: f"duplicate:{item_id}:{candidate_id}"
            for candidate_id in candidate_ids
            if candidate_id != keep_id
        }

    known_ids = set(candidate_ids) | set(ops) | {keep_id}
    tracks = _load_tracks(db, known_ids)
    keeper = tracks.get(keep_id)
    if keeper is None:
        raise KeeperMissing(KEEPER_MISSING_DETAIL)
    _keeper_path(root, keeper)
    # Validate every source path before persisting or moving anything.
    for track_id in sorted(ops):
        track = tracks.get(track_id)
        if track is not None:
            _track_file(root, track.path)

    persisted_now = persisted is None
    if persisted_now:
        locked.proposed = _proposed_payload(keep_id, ops)
        db.commit()
        locked = _lock_review_item(db, item_id)
        if locked is None:
            raise ValueError("Review item not found")
        if locked.status != "open":
            raise DuplicateNotOpen("Review item is not open")
        candidate_ids = sorted(set(_candidate_track_ids(locked.candidates)))
        known_ids = set(candidate_ids) | set(ops) | {keep_id}

    try:
        # Lock every candidate album in sorted order, then re-read the rows and
        # re-stat the files so the decision is based on committed state.
        tracks = _load_tracks(db, known_ids)
        album_ids = sorted({int(track.album_id) for track in tracks.values()})
        _lock_albums(db, album_ids)
        if job is not None:
            _revalidate_job_claim(db, job, expected_claim_token)
        tracks = _load_tracks(db, known_ids, fresh=True)
        keeper = tracks.get(keep_id)
        if keeper is None:
            raise KeeperMissing(KEEPER_MISSING_DETAIL)
        keeper_path = _keeper_path(root, keeper)
        removal: list[tuple[Track, str, Path]] = []
        for track_id in sorted(ops):
            track = tracks.get(track_id)
            if track is None:
                continue
            source = _track_file(root, track.path)
            removal.append((track, ops[track_id], source))
        # Never recycle when that would leave zero live copies. The keeper was
        # re-stat'ed above and is not part of the removal operations.
        if keep_id in ops or not keeper_path.is_file():
            raise KeeperMissing(KEEPER_MISSING_DETAIL)
        keeper_resolved = keeper_path.resolve()
        live_after = {keeper_resolved}
        live_after.update(
            source.resolve()
            for track, _op_id, source in removal
            if int(track.id) not in ops and source.is_file()
        )
        moved_paths = {
            source.resolve()
            for _track, _op_id, source in removal
            if source.exists() and source.resolve() != keeper_resolved
        }
        if not (live_after - moved_paths):
            raise KeeperMissing(KEEPER_MISSING_DETAIL)

        keeper_extra = dict(keeper.extra) if isinstance(keeper.extra, dict) else {}
        raw_aliases = keeper_extra.get("plex_rating_key_aliases")
        aliases = list(raw_aliases) if isinstance(raw_aliases, list) else []
        removed_album_ids: set[int] = set()
        for track, op_id, source in removal:
            # If a removed row points at the keeper's own file, recycling it
            # would leave no live copy at all; the keeper already owns it.
            if source.exists() and source.resolve() != keeper_resolved:
                recycle.move(root, source, op_id=op_id)
            db.execute(
                update(Listen)
                .where(Listen.track_id == int(track.id))
                .values(track_id=int(keeper.id), match_status="matched")
            )
            removed_extra = track.extra if isinstance(track.extra, dict) else {}
            key = removed_extra.get("plex_rating_key")
            if isinstance(key, str) and key.strip() and key.strip() not in aliases:
                aliases.append(key.strip())
            raw_removed_aliases = removed_extra.get("plex_rating_key_aliases")
            if isinstance(raw_removed_aliases, list):
                for raw_alias in raw_removed_aliases:
                    if isinstance(raw_alias, str):
                        alias = raw_alias.strip()
                        if alias and alias not in aliases:
                            aliases.append(alias)
            removed_album_ids.add(int(track.album_id))
            db.delete(track)
        if aliases or "plex_rating_key_aliases" in keeper_extra:
            keeper_extra["plex_rating_key_aliases"] = aliases
            keeper.extra = keeper_extra
        if ops:
            enqueue(db, "listen_match", None, {}, priority=PRIORITY["backfill"])
        db.flush()
        for album_id in sorted(removed_album_ids):
            remaining = int(
                db.scalar(
                    select(func.count(Track.id)).where(Track.album_id == album_id)
                )
                or 0
            )
            if remaining == 0:
                album = db.get(Album, album_id)
                if album is not None:
                    db.delete(album)
        locked.status = "applied"
        locked.resolved_at = utcnow()
        db.commit()
    except KeeperMissing:
        if persisted_now:
            db.rollback()
            current = _lock_review_item(db, item_id)
            if current is not None and current.status == "open":
                current.proposed = None
                db.commit()
        raise

def handle(db: Session, job: Job, settings: Settings) -> None:
    """Execute a ``quality_scan`` or ``duplicate_scan`` job."""
    kind = str(job.kind or "").strip().lower()
    if kind == "quality_scan":
        _handle_quality_scan(db, job, settings)
    elif kind == "duplicate_scan":
        _handle_duplicate_scan(db, job, settings)
    else:
        raise QualityJobError(f"Unsupported quality job kind: {job.kind!r}")


__all__ = [
    "DuplicateNotOpen",
    "KeeperChanged",
    "KeeperMissing",
    "QualityJobError",
    "handle",
    "resolve_duplicate",
]
