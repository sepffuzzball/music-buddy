"""Tests for the metadata-only artist_match job and its Jobs API title."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import bootstrap_login
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from musicbuddy.core import settings_store
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import (
    Album,
    Artist,
    Job,
    JobRun,
    Link,
    Notification,
    UsageLedger,
)
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import artist_match, dispatch, scheduler
from musicbuddy.jobs.control import JobStopped
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    FakeSourceProvider,
    TidalNotLinkedError,
    TidalProviderError,
)
from musicbuddy.providers.tidal.matching import ArtistNameMatch


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


@pytest.fixture
def session_factory(database_url: str) -> Iterator[sessionmaker[Session]]:
    engine = create_engine_from_url(database_url)
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


class RecordingSource(FakeSourceProvider):
    def __init__(
        self,
        artists: list[dict[str, Any]] | None = None,
        *,
        hook: Callable[[str, str | None], None] | None = None,
    ) -> None:
        super().__init__(artists=list(artists or []), albums=[])
        self.calls: list[tuple[str, str | None]] = []
        self.closed = False
        self.hook = hook

    def _resolve(self, name: str, mbid: str | None) -> ArtistNameMatch:
        if self.hook is not None:
            self.hook(name, mbid)
        return super().match_artist_name(name, mbid)

    def match_artist_name(self, name: str, mbid: str | None = None) -> ArtistNameMatch:
        self.calls.append((name, mbid))
        return self._resolve(name, mbid)

    def close(self) -> None:
        self.closed = True


class ErrorSource(RecordingSource):
    def __init__(
        self,
        artists: list[dict[str, Any]] | None = None,
        *,
        errors: dict[str, Exception] | None = None,
        hook: Callable[[str, str | None], None] | None = None,
    ) -> None:
        super().__init__(artists=artists, hook=hook)
        self.errors = dict(errors or {})

    def _resolve(self, name: str, mbid: str | None) -> ArtistNameMatch:
        error = self.errors.get(name)
        if error is not None:
            raise error
        return super()._resolve(name, mbid)


def _add_link(db: Session) -> None:
    db.add(Link(key=DOWNLOAD_LINK_KEY, user_id=None, secret="secret", extra={}))


def _add_artist(
    db: Session,
    name: str,
    *,
    tidal_id: str | None = None,
    monitored: bool = False,
    mbid: str | None = None,
    created_at: datetime | None = None,
    **kwargs: Any,
) -> Artist:
    values: dict[str, Any] = {
        "name": name,
        "tidal_id": tidal_id,
        "monitored": monitored,
        "mbid": mbid,
        "extra": {},
    }
    if created_at is not None:
        values["created_at"] = created_at
    values.update(kwargs)
    artist = Artist(**values)
    db.add(artist)
    db.flush()
    return artist


def _add_job(
    db: Session,
    *,
    extra: dict[str, Any] | None = None,
    status: str = "running",
    claim_token: str | None = "claim-1",
) -> Job:
    job = Job(
        kind="artist_match",
        user_id=None,
        status=status,
        priority=0,
        payload={},
        extra=dict(extra or {}),
        progress=0,
        attempts=1 if status == "running" else 0,
        started_at=utcnow() if status == "running" else None,
        heartbeat_at=utcnow() if status == "running" else None,
        next_run=utcnow() - timedelta(seconds=1),
        claim_token=claim_token,
    )
    db.add(job)
    db.flush()
    return job


def _reload(db: Session, model: type[Any], row_id: int) -> Any:
    db.expire_all()
    return db.get(model, row_id)


def _install_source(
    monkeypatch: pytest.MonkeyPatch, source: Any
) -> None:
    monkeypatch.setattr(
        artist_match, "source_for", lambda db_arg, settings_arg: source
    )


def test_artist_match_links_unmonitored_and_monitored_and_skips_linked(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    unmonitored = _add_artist(
        db,
        "Unmonitored Match",
        monitored=False,
        owner_id=7,
        policy="albums",
        release_types=["album"],
        extra={"keep": True},
    )
    monitored = _add_artist(
        db,
        "Monitored Match",
        monitored=True,
        mbid="123e4567-e89b-12d3-a456-426614174000",
        owner_id=8,
        extra={"keep": "yes"},
    )
    linked = _add_artist(db, "Already Linked", tidal_id="9999", monitored=True)
    job = _add_job(db)
    db.commit()
    unmonitored_id = int(unmonitored.id)
    monitored_id = int(monitored.id)
    linked_id = int(linked.id)
    job_id = int(job.id)

    source = RecordingSource(
        artists=[
            {"id": "1001", "name": "Unmonitored Match"},
            {
                "id": "1002",
                "name": "Monitored Match",
                "mbid": "123e4567-e89b-12d3-a456-426614174000",
            },
        ]
    )
    _install_source(monkeypatch, source)

    artist_match.handle(db, job, settings)

    unmonitored_row = _reload(db, Artist, unmonitored_id)
    monitored_row = _reload(db, Artist, monitored_id)
    linked_row = _reload(db, Artist, linked_id)
    job_row = _reload(db, Job, job_id)
    assert unmonitored_row.tidal_id == "1001"
    assert monitored_row.tidal_id == "1002"
    assert linked_row.tidal_id == "9999"
    assert unmonitored_row.monitored is False
    assert monitored_row.monitored is True
    assert unmonitored_row.owner_id == 7
    assert unmonitored_row.policy == "albums"
    assert unmonitored_row.release_types == ["album"]
    assert unmonitored_row.extra == {"keep": True}
    assert monitored_row.owner_id == 8
    assert monitored_row.extra == {"keep": "yes"}
    assert source.calls == [
        ("Unmonitored Match", None),
        ("Monitored Match", "123e4567-e89b-12d3-a456-426614174000"),
    ]
    assert source.closed is True
    assert db.scalar(select(func.count(Job.id))) == 1
    assert db.scalar(select(func.count(Album.id))) == 0
    assert db.scalar(select(func.count(Notification.id))) == 0
    assert db.scalar(select(func.count(UsageLedger.id))) == 0
    assert db.scalar(select(func.count(Link.id))) == 1
    assert job_row.extra["cursor"] == monitored_id
    assert job_row.extra["total"] == 2
    assert job_row.extra["checked"] == 2
    assert job_row.extra["matched"] == 2
    assert job_row.extra["skipped"] == {}
    assert "warnings" not in job_row.extra
    assert job_row.progress == 100
    assert job_row.claim_token == "claim-1"


def test_artist_match_skips_ambiguous_and_no_match_with_one_summary_warning(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    no_match = _add_artist(db, "No Match Artist")
    ambiguous = _add_artist(db, "Ambiguous Artist")
    job = _add_job(db)
    db.commit()
    no_match_id = int(no_match.id)
    ambiguous_id = int(ambiguous.id)
    job_id = int(job.id)

    source = RecordingSource(
        artists=[
            {"id": "1", "name": "Ambiguous Artist"},
            {"id": "2", "name": "Ambiguous Artist"},
        ]
    )
    _install_source(monkeypatch, source)

    artist_match.handle(db, job, settings)

    assert _reload(db, Artist, no_match_id).tidal_id is None
    assert _reload(db, Artist, ambiguous_id).tidal_id is None
    job_row = _reload(db, Job, job_id)
    assert job_row.extra["checked"] == 2
    assert job_row.extra["matched"] == 0
    assert job_row.extra["skipped"] == {"no_match": 1, "ambiguous": 1}
    assert job_row.extra["warnings"] == ["2 artists still need Match on TIDAL"]
    assert source.closed is True


def test_artist_match_without_download_account_makes_no_provider_calls(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    artist = _add_artist(db, "Unlinked Artist")
    job = _add_job(db)
    db.commit()
    artist_id = int(artist.id)
    job_id = int(job.id)
    calls: list[int] = []

    def source_for(db_arg: Any, settings_arg: Any) -> Any:
        calls.append(1)
        raise AssertionError("provider should not be built")

    monkeypatch.setattr(artist_match, "source_for", source_for)
    artist_match.handle(db, job, settings)

    assert calls == []
    assert _reload(db, Artist, artist_id).tidal_id is None
    job_row = _reload(db, Job, job_id)
    assert job_row.extra["total"] == 1
    assert job_row.extra["through_id"] == artist_id
    assert "cursor" not in job_row.extra


def test_artist_match_without_candidates_makes_no_provider_calls(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    linked = _add_artist(db, "Already Linked", tidal_id="1001")
    job = _add_job(db)
    db.commit()
    linked_id = int(linked.id)
    calls: list[int] = []

    def source_for(db_arg: Any, settings_arg: Any) -> Any:
        calls.append(1)
        raise AssertionError("provider should not be built")

    monkeypatch.setattr(artist_match, "source_for", source_for)
    artist_match.handle(db, job, settings)

    assert calls == []
    assert _reload(db, Artist, linked_id).tidal_id == "1001"
    job_row = _reload(db, Job, job.id)
    assert job_row.extra["total"] == 0
    assert job_row.extra["through_id"] is None
    assert "warnings" not in job_row.extra


def test_artist_match_since_filter_only_processes_newer_artists(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    old = _add_artist(
        db,
        "Old Artist",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    recent = _add_artist(
        db,
        "Recent Artist",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    job = _add_job(db, extra={"since": "2026-01-15T00:00:00+00:00"})
    db.commit()
    old_id = int(old.id)
    recent_id = int(recent.id)
    job_id = int(job.id)

    source = RecordingSource(
        artists=[
            {"id": "1", "name": "Old Artist"},
            {"id": "2", "name": "Recent Artist"},
        ]
    )
    _install_source(monkeypatch, source)

    artist_match.handle(db, job, settings)

    assert _reload(db, Artist, old_id).tidal_id is None
    assert _reload(db, Artist, recent_id).tidal_id == "2"
    assert source.calls == [("Recent Artist", None)]
    job_row = _reload(db, Job, job_id)
    assert job_row.extra["total"] == 1
    assert job_row.extra["cursor"] == recent_id
    assert job_row.extra["checked"] == 1
    assert job_row.extra["matched"] == 1


def test_artist_match_rerun_is_idempotent_and_only_checks_unlinked(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    stable = _add_artist(db, "Stable Artist")
    missing = _add_artist(db, "Missing Artist")
    first_job = _add_job(db)
    db.commit()
    stable_id = int(stable.id)
    missing_id = int(missing.id)

    first_source = RecordingSource(artists=[{"id": "1001", "name": "Stable Artist"}])
    _install_source(monkeypatch, first_source)
    artist_match.handle(db, first_job, settings)
    assert _reload(db, Artist, stable_id).tidal_id == "1001"
    assert _reload(db, Artist, missing_id).tidal_id is None

    second_job = _add_job(db, claim_token="claim-2")
    db.commit()
    second_source = RecordingSource(artists=[{"id": "1001", "name": "Stable Artist"}])
    _install_source(monkeypatch, second_source)
    artist_match.handle(db, second_job, settings)

    assert _reload(db, Artist, stable_id).tidal_id == "1001"
    assert _reload(db, Artist, missing_id).tidal_id is None
    assert second_source.calls == [("Missing Artist", None)]
    assert second_source.closed is True


def test_artist_match_batch_requeues_and_dispatch_resumes_with_initial_bounds(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    _add_link(db)
    artists: list[Artist] = []
    source_rows: list[dict[str, Any]] = []
    for index in range(1, 26):
        name = f"Artist {index:02d}"
        artists.append(_add_artist(db, name))
        if index <= 24:
            source_rows.append({"id": str(5000 + index), "name": name})
    job = _add_job(db, status="queued", claim_token=None)
    db.commit()
    job_id = int(job.id)
    artist_ids = [int(artist.id) for artist in artists]

    first_source = RecordingSource(artists=source_rows)
    _install_source(monkeypatch, first_source)
    before_dispatch = utcnow()
    assert dispatch.run_next(settings) is True

    db.expire_all()
    job_row = db.get(Job, job_id)
    assert job_row is not None
    assert job_row.status == "queued"
    assert job_row.attempts == 0
    assert job_row.claim_token is None
    assert job_row.heartbeat_at is None
    assert job_row.started_at is None
    assert job_row.finished_at is None
    assert job_row.error is None
    assert before_dispatch + timedelta(seconds=1) <= job_row.next_run
    assert job_row.next_run <= utcnow() + timedelta(seconds=1)
    assert job_row.progress == 80
    assert job_row.extra["cursor"] == artist_ids[19]
    assert job_row.extra["total"] == 25
    assert job_row.extra["through_id"] == artist_ids[-1]
    assert job_row.extra["checked"] == 20
    assert job_row.extra["matched"] == 20
    assert job_row.extra["skipped"] == {}
    assert len(first_source.calls) == 20
    assert first_source.closed is True
    assert db.scalar(select(func.count(Job.id))) == 1
    runs = db.scalars(select(JobRun).where(JobRun.job_id == job_id)).all()
    assert len(runs) == 1
    assert runs[0].status == "deferred"
    for count, artist_id in enumerate(artist_ids, start=1):
        expected = str(5000 + count) if count <= 20 else None
        assert db.get(Artist, artist_id).tidal_id == expected

    late = _add_artist(db, "Late Artist")
    db.commit()
    late_id = int(late.id)
    assert late_id > artist_ids[-1]
    job_row.next_run = utcnow() - timedelta(seconds=1)
    db.commit()
    second_source = RecordingSource(
        artists=source_rows + [{"id": "6000", "name": "Late Artist"}]
    )
    _install_source(monkeypatch, second_source)
    assert dispatch.run_next(settings) is True

    db.expire_all()
    job_row = db.get(Job, job_id)
    assert job_row is not None
    assert job_row.status == "done"
    assert job_row.progress == 100
    assert job_row.extra["checked"] == 25
    assert job_row.extra["matched"] == 24
    assert job_row.extra["skipped"] == {"no_match": 1}
    assert job_row.extra["cursor"] == artist_ids[-1]
    assert job_row.extra["through_id"] == artist_ids[-1]
    assert job_row.extra["warnings"] == ["1 artist still needs Match on TIDAL"]
    assert [name for name, _ in second_source.calls] == [
        f"Artist {index:02d}" for index in range(21, 26)
    ]
    assert second_source.closed is True
    assert db.get(Artist, late_id).tidal_id is None
    for count, artist_id in enumerate(artist_ids, start=1):
        expected = str(5000 + count) if count <= 24 else None
        assert db.get(Artist, artist_id).tidal_id == expected


def test_artist_match_source_for_failure_retries_without_advancing_cursor(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    artist = _add_artist(db, "Setup Fails")
    job = _add_job(db, status="queued", claim_token=None)
    db.commit()
    artist_id = int(artist.id)
    job_id = int(job.id)

    def failing_source_for(db_arg: Any, settings_arg: Any) -> Any:
        raise TidalProviderError("token setup failed")

    monkeypatch.setattr(artist_match, "source_for", failing_source_for)
    assert dispatch.run_next(settings) is True

    db.expire_all()
    job_row = db.get(Job, job_id)
    assert job_row is not None
    assert job_row.status == "queued"
    assert job_row.attempts == 1
    assert job_row.claim_token is None
    assert job_row.extra["total"] == 1
    assert job_row.extra["through_id"] == artist_id
    assert "cursor" not in job_row.extra
    assert "checked" not in job_row.extra
    assert "matched" not in job_row.extra
    assert "skipped" not in job_row.extra
    assert "TidalProviderError" in (job_row.error or "")
    assert db.get(Artist, artist_id).tidal_id is None

    job_row.next_run = utcnow() - timedelta(seconds=1)
    db.commit()
    source = RecordingSource(artists=[{"id": "1001", "name": "Setup Fails"}])
    _install_source(monkeypatch, source)
    assert dispatch.run_next(settings) is True

    db.expire_all()
    job_row = db.get(Job, job_id)
    assert job_row is not None
    assert job_row.status == "done"
    assert job_row.extra["cursor"] == artist_id
    assert job_row.extra["checked"] == 1
    assert job_row.extra["matched"] == 1
    assert db.get(Artist, artist_id).tidal_id == "1001"


def test_artist_match_resume_finalizes_when_remaining_candidates_linked_manually(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    artists = [
        _add_artist(db, f"Artist {index:02d}") for index in range(1, 22)
    ]
    rows = [
        {"id": str(5100 + index), "name": f"Artist {index:02d}"}
        for index in range(1, 22)
    ]
    job = _add_job(db, status="queued", claim_token=None)
    db.commit()
    job_id = int(job.id)
    last_id = int(artists[-1].id)

    first_source = RecordingSource(artists=rows)
    _install_source(monkeypatch, first_source)
    assert dispatch.run_next(settings) is True
    db.expire_all()
    job_row = db.get(Job, job_id)
    assert job_row is not None
    assert job_row.status == "queued"
    assert job_row.progress == 95
    assert db.get(Artist, last_id).tidal_id is None

    last = db.get(Artist, last_id)
    assert last is not None
    last.tidal_id = "manual"
    job_row.next_run = utcnow() - timedelta(seconds=1)
    db.commit()

    def unexpected_source_for(db_arg: Any, settings_arg: Any) -> Any:
        raise AssertionError("provider should not be built for an empty final batch")

    monkeypatch.setattr(artist_match, "source_for", unexpected_source_for)
    assert dispatch.run_next(settings) is True

    db.expire_all()
    job_row = db.get(Job, job_id)
    assert job_row is not None
    assert job_row.status == "done"
    assert job_row.progress == 100
    assert job_row.extra["checked"] == 20
    assert job_row.extra["matched"] == 20
    assert "warnings" not in job_row.extra
    assert db.get(Artist, last_id).tidal_id == "manual"


def test_artist_match_provider_blocked_defers_and_resumes_same_artist(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    first = _add_artist(db, "First Artist")
    blocked = _add_artist(db, "Blocked Artist")
    last = _add_artist(db, "Last Artist")
    job = _add_job(db, status="queued", claim_token=None)
    db.commit()
    first_id, blocked_id, last_id = int(first.id), int(blocked.id), int(last.id)
    job_id = int(job.id)
    rows = [
        {"id": "1", "name": "First Artist"},
        {"id": "2", "name": "Blocked Artist"},
        {"id": "3", "name": "Last Artist"},
    ]
    until = utcnow() + timedelta(minutes=5)
    first_source = ErrorSource(
        artists=rows, errors={"Blocked Artist": ProviderBlocked("tidal", until)}
    )
    _install_source(monkeypatch, first_source)
    assert dispatch.run_next(settings) is True

    db.expire_all()
    job_row = db.get(Job, job_id)
    assert job_row is not None
    assert job_row.status == "queued"
    assert job_row.attempts == 0
    assert job_row.claim_token is None
    assert job_row.next_run == until
    assert job_row.progress == 33
    assert job_row.extra["cursor"] == first_id
    assert job_row.extra["total"] == 3
    assert job_row.extra["checked"] == 1
    assert job_row.extra["matched"] == 1
    assert db.get(Artist, first_id).tidal_id == "1"
    assert db.get(Artist, blocked_id).tidal_id is None
    assert db.get(Artist, last_id).tidal_id is None
    assert first_source.closed is True

    job_row.next_run = utcnow() - timedelta(seconds=1)
    db.commit()
    second_source = RecordingSource(artists=rows)
    _install_source(monkeypatch, second_source)
    assert dispatch.run_next(settings) is True

    db.expire_all()
    assert [name for name, _ in second_source.calls] == ["Blocked Artist", "Last Artist"]
    assert db.get(Artist, first_id).tidal_id == "1"
    assert db.get(Artist, blocked_id).tidal_id == "2"
    assert db.get(Artist, last_id).tidal_id == "3"
    assert db.get(Job, job_id).status == "done"


def test_artist_match_manual_link_during_lookup_is_not_replaced(
    db: Session,
    session_factory: sessionmaker[Session],
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    _add_link(db)
    manual = _add_artist(db, "Manual Artist")
    other = _add_artist(db, "Other Artist")
    job = _add_job(db)
    db.commit()
    manual_id = int(manual.id)
    other_id = int(other.id)
    job_id = int(job.id)

    def hook(name: str, mbid: str | None) -> None:
        del mbid
        if name != "Manual Artist":
            return
        with session_factory() as other_db:
            row = other_db.get(Artist, manual_id)
            assert row is not None
            row.tidal_id = "7777"
            other_db.commit()

    source = RecordingSource(
        artists=[
            {"id": "8888", "name": "Manual Artist"},
            {"id": "1002", "name": "Other Artist"},
        ],
        hook=hook,
    )
    _install_source(monkeypatch, source)
    artist_match.handle(db, job, settings)

    assert _reload(db, Artist, manual_id).tidal_id == "7777"
    assert _reload(db, Artist, other_id).tidal_id == "1002"
    job_row = _reload(db, Job, job_id)
    assert job_row.extra["checked"] == 2
    assert job_row.extra["matched"] == 1
    assert job_row.extra["skipped"] == {"changed": 1}


def test_artist_match_lost_claim_stops_before_writing_match(
    db: Session,
    session_factory: sessionmaker[Session],
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    _add_link(db)
    artist = _add_artist(db, "Lost Claim Artist")
    job = _add_job(db)
    db.commit()
    artist_id = int(artist.id)
    job_id = int(job.id)

    def hook(name: str, mbid: str | None) -> None:
        del name, mbid
        with session_factory() as other_db:
            row = other_db.get(Job, job_id)
            assert row is not None
            row.status = "cancelled"
            row.claim_token = None
            other_db.commit()

    source = RecordingSource(
        artists=[{"id": "1001", "name": "Lost Claim Artist"}], hook=hook
    )
    _install_source(monkeypatch, source)

    with pytest.raises(JobStopped):
        artist_match.handle(db, job, settings)

    assert source.closed is True
    assert _reload(db, Artist, artist_id).tidal_id is None
    job_row = _reload(db, Job, job_id)
    assert job_row.status == "cancelled"
    assert job_row.extra.get("cursor") is None


def test_artist_match_unlink_during_lookup_stops_without_writing_match(
    db: Session,
    session_factory: sessionmaker[Session],
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    _add_link(db)
    artist = _add_artist(db, "Unlinked Mid Lookup")
    job = _add_job(db)
    db.commit()
    artist_id = int(artist.id)
    job_id = int(job.id)

    def hook(name: str, mbid: str | None) -> None:
        del name, mbid
        with session_factory() as other_db:
            link = other_db.scalar(select(Link).where(Link.key == DOWNLOAD_LINK_KEY))
            assert link is not None
            other_db.delete(link)
            other_db.commit()

    source = RecordingSource(
        artists=[{"id": "1001", "name": "Unlinked Mid Lookup"}], hook=hook
    )
    _install_source(monkeypatch, source)
    artist_match.handle(db, job, settings)

    assert source.closed is True
    assert _reload(db, Artist, artist_id).tidal_id is None
    job_row = _reload(db, Job, job_id)
    assert job_row.extra.get("cursor") is None
    assert job_row.extra["total"] == 1


def test_artist_match_provider_error_is_isolated_and_counted(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    first = _add_artist(db, "First Good")
    failed = _add_artist(db, "Provider Fails")
    third = _add_artist(db, "Second Good")
    job = _add_job(db)
    db.commit()
    first_id, failed_id, third_id = int(first.id), int(failed.id), int(third.id)
    job_id = int(job.id)

    source = ErrorSource(
        artists=[
            {"id": "1001", "name": "First Good"},
            {"id": "1002", "name": "Provider Fails"},
            {"id": "1003", "name": "Second Good"},
        ],
        errors={"Provider Fails": TidalProviderError("upstream failure")},
    )
    _install_source(monkeypatch, source)
    artist_match.handle(db, job, settings)

    assert source.closed is True
    assert [name for name, _ in source.calls] == [
        "First Good",
        "Provider Fails",
        "Second Good",
    ]
    assert _reload(db, Artist, first_id).tidal_id == "1001"
    assert _reload(db, Artist, failed_id).tidal_id is None
    assert _reload(db, Artist, third_id).tidal_id == "1003"
    job_row = _reload(db, Job, job_id)
    assert job_row.extra["checked"] == 3
    assert job_row.extra["matched"] == 2
    assert job_row.extra["skipped"] == {"lookup_error": 1}
    assert job_row.extra["cursor"] == third_id
    assert job_row.extra["warnings"] == ["1 artist still needs Match on TIDAL"]


def test_artist_match_not_linked_error_stops_cleanly(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    _add_link(db)
    first = _add_artist(db, "First Good")
    gone = _add_artist(db, "Account Gone")
    third = _add_artist(db, "Never Checked")
    job = _add_job(db)
    db.commit()
    first_id, gone_id, third_id = int(first.id), int(gone.id), int(third.id)
    job_id = int(job.id)

    source = ErrorSource(
        artists=[
            {"id": "1001", "name": "First Good"},
            {"id": "1002", "name": "Account Gone"},
            {"id": "1003", "name": "Never Checked"},
        ],
        errors={"Account Gone": TidalNotLinkedError("account unlinked")},
    )
    _install_source(monkeypatch, source)
    artist_match.handle(db, job, settings)

    assert source.closed is True
    assert _reload(db, Artist, first_id).tidal_id == "1001"
    assert _reload(db, Artist, gone_id).tidal_id is None
    assert _reload(db, Artist, third_id).tidal_id is None
    assert [name for name, _ in source.calls] == ["First Good", "Account Gone"]
    job_row = _reload(db, Job, job_id)
    assert job_row.extra["cursor"] == first_id
    assert job_row.extra["checked"] == 1
    assert job_row.extra["matched"] == 1


def test_scheduler_tick_queues_artist_match_and_dispatch_runs_it(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    settings_store.update(db, {"schedules": {}})
    _add_link(db)
    artist = _add_artist(db, "Scheduled Artist", monitored=False)
    db.commit()
    artist_id = int(artist.id)

    scheduler.tick(db, settings, datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    jobs = db.scalars(select(Job).where(Job.kind == "artist_match")).all()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.status == "queued"
    assert job.user_id is None
    assert job.payload == {}
    assert job.extra == {}

    source = RecordingSource(artists=[{"id": "5555", "name": "Scheduled Artist"}])
    _install_source(monkeypatch, source)
    assert dispatch.run_next(settings) is True

    db.expire_all()
    assert db.get(Artist, artist_id).tidal_id == "5555"
    job_row = db.get(Job, job.id)
    assert job_row is not None
    assert job_row.status == "done"
    assert job_row.progress == 100
    assert source.closed is True


def test_jobs_api_titles_for_artist_match_jobs(
    client: TestClient, app: Any
) -> None:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    with app.state.session_factory() as db:
        plain = Job(
            kind="artist_match",
            user_id=None,
            status="queued",
            payload={},
            extra={},
        )
        counted = Job(
            kind="artist_match",
            user_id=None,
            status="done",
            payload={},
            extra={"matched": 3, "checked": 10},
        )
        other = Job(
            kind="import",
            user_id=None,
            status="queued",
            payload={},
            extra={},
        )
        db.add_all([plain, counted, other])
        db.commit()
        plain_id, counted_id, other_id = int(plain.id), int(counted.id), int(other.id)

    jobs = client.get("/api/jobs").json()["jobs"]
    by_id = {item["id"]: item for item in jobs}
    assert by_id[plain_id]["title"] == "Match artists on TIDAL"
    assert by_id[counted_id]["title"] == (
        "Match artists on TIDAL (3 matched / 10 checked)"
    )
    assert by_id[other_id]["title"] == "Library import"
