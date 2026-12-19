from __future__ import annotations

import logging
import sys
import threading
import types
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from musicbuddy.core import limiter, settings_store
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import (
    Album,
    Artist,
    Job,
    JobRun,
    Link,
    Notification,
    SchedulerRun,
    Track,
)
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import control, dispatch, registry
from musicbuddy.jobs import relay as relay_jobs
from musicbuddy.jobs.control import JobStopped, ShutdownRequested, checkpoint
from musicbuddy.jobs.dispatch import enqueue, run_next
from musicbuddy.jobs.worker import RUN_NEXT_CRON, create_worker_app


@pytest.fixture
def session_factory(database_url: str) -> Iterator[sessionmaker[Session]]:
    engine = create_engine_from_url(database_url)
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


def install_handler(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[Session, Job, Any], None],
) -> None:
    module = types.ModuleType("musicbuddy.jobs.library")
    module.handle = handler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "musicbuddy.jobs.library", module)


def test_music_models_persist_defaults(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            artist = Artist(name="Artist", tidal_id="t-artist", mbid="mbid-artist")
            db.add(artist)
            db.flush()
            album = Album(artist_id=artist.id, title="Album", tidal_id="t-album")
            db.add(album)
            db.flush()
            track = Track(
                album_id=album.id,
                title="Track",
                path="Artist/Album/01 - Track.flac",
                confidence=0.9,
            )
            link = Link(key="tidal:main", secret="encrypted", user_id=None)
            job = Job(kind="import")
            db.add_all([track, link, job])
            db.commit()
            ids = (artist.id, album.id, track.id, link.id, job.id)

        with factory() as db:
            artist_row = db.get(Artist, ids[0])
            album_row = db.get(Album, ids[1])
            track_row = db.get(Track, ids[2])
            link_row = db.get(Link, ids[3])
            job_row = db.get(Job, ids[4])
            assert artist_row is not None
            assert album_row is not None
            assert track_row is not None
            assert link_row is not None
            assert job_row is not None
            assert artist_row.monitored is False
            assert artist_row.policy == "all"
            assert artist_row.extra == {}
            assert album_row.kind == "album"
            assert album_row.status == "owned"
            assert album_row.release_date is None
            assert album_row.extra == {}
            assert track_row.extra == {}
            assert link_row.extra == {}
            assert job_row.status == "queued"
            assert job_row.priority == 0
            assert job_row.payload == {}
            assert job_row.progress == 0
            assert job_row.attempts == 0
            assert job_row.started_at is None
            assert job_row.finished_at is None
            for row in (artist_row, album_row, track_row, link_row, job_row):
                assert row.created_at.tzinfo is not None
                assert row.created_at.utcoffset() == timedelta(0)
            assert job_row.next_run.tzinfo is not None
            assert job_row.next_run.utcoffset() == timedelta(0)
    finally:
        engine.dispose()


def test_enqueue_flushes_and_dedups_active_jobs(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as db:
        first = enqueue(db, "sync", 1, {"artist": 5})
        db.commit()
        assert first.id is not None

        same = enqueue(db, "sync", 1, {"artist": 5})
        assert same.id == first.id
        assert db.query(Job).count() == 1

        other_payload = enqueue(db, "sync", 1, {"artist": 6})
        other_user = enqueue(db, "sync", 2, {"artist": 5})
        other_kind = enqueue(db, "release_check", 1, {"artist": 5})
        db.commit()
        assert len({first.id, other_payload.id, other_user.id, other_kind.id}) == 4

        first.status = "running"
        db.commit()
        still_active = enqueue(db, "sync", 1, {"artist": 5})
        assert still_active.id == first.id

        first.status = "done"
        db.commit()
        new_job = enqueue(db, "sync", 1, {"artist": 5})
        db.commit()
        assert new_job.id != first.id


def test_request_job_dedupes_pending_approval_without_rewriting_existing(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as db:
        first, created = dispatch.request_job(
            db,
            "download",
            {"tidal_id": "500001"},
            owner_id=7,
            priority=20,
            needs_approval=True,
        )
        db.commit()
        assert created is True
        assert first.id is not None
        first_id = int(first.id)
        assert first.status == "pending_approval"
        assert first.priority == 20

        notes = db.scalars(
            select(Notification).where(Notification.kind == "approval")
        ).all()
        assert len(notes) == 1
        assert notes[0].dedupe_key == f"job:{first_id}:approval"

        repeat, repeated_created = dispatch.request_job(
            db,
            "download",
            {"tidal_id": "500001"},
            owner_id=7,
            priority=0,
            needs_approval=True,
        )
        db.commit()
        assert repeated_created is False
        assert repeat.id == first_id
        assert repeat.status == "pending_approval"
        assert repeat.priority == 20
        assert len(
            db.scalars(select(Notification).where(Notification.kind == "approval")).all()
        ) == 1

        queued, queued_created = dispatch.request_job(
            db,
            "download",
            {"tidal_id": "500002"},
            owner_id=7,
            priority=0,
            needs_approval=False,
        )
        db.commit()
        assert queued_created is True
        queued_id = int(queued.id)
        approved, approved_created = dispatch.request_job(
            db,
            "download",
            {"tidal_id": "500002"},
            owner_id=7,
            priority=20,
            needs_approval=True,
        )
        db.commit()
        assert approved_created is False
        assert approved.id == queued_id
        assert approved.status == "queued"
        assert approved.priority == 0


def test_run_next_claims_priority_order_and_marks_done(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as db:
        late = Job(kind="import", priority=5)
        first_low = Job(kind="import", priority=1)
        second_low = Job(kind="import", priority=1)
        db.add_all([late, first_low, second_low])
        db.commit()
        expected = [first_low.id, second_low.id, late.id]

    observed: list[tuple[int, str, int]] = []

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        with session_factory() as check:
            row = check.get(Job, job.id)
            assert row is not None
            observed.append((row.id, row.status, row.attempts))
        assert job.status == "running"
        assert job.attempts == 1
        assert settings_arg is settings

    install_handler(monkeypatch, handle)

    for _ in expected:
        assert run_next(settings) is True
    assert run_next(settings) is False
    assert [item[0] for item in observed] == expected
    assert [item[1] for item in observed] == ["running", "running", "running"]
    assert [item[2] for item in observed] == [1, 1, 1]

    with session_factory() as db:
        jobs = db.scalars(select(Job).order_by(Job.id.asc())).all()
        assert all(job.status == "done" for job in jobs)
        assert all(job.progress == 100 for job in jobs)
        assert all(job.finished_at is not None for job in jobs)
        assert all(job.error is None for job in jobs)


def test_run_next_skips_future_jobs_and_returns_false(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as db:
        db.add(Job(kind="import", next_run=utcnow() + timedelta(minutes=5)))
        db.commit()
    called: list[int] = []
    install_handler(monkeypatch, lambda db, job, settings: called.append(job.id))
    assert run_next(settings) is False
    assert called == []


def test_run_next_retries_exponentially_sanitizes_error_and_fails_after_three(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(tidal_client_secret="tidal-secret-value")
    with session_factory() as db:
        job = Job(kind="import")
        db.add(job)
        db.commit()
        job_id = job.id

    attempts_seen: list[int] = []

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        attempts_seen.append(job.attempts)
        raise RuntimeError(
            "boom "
            f"{settings_arg.bootstrap_password} {settings_arg.app_key} "
            f"{settings_arg.tidal_client_secret} postgresql://user:pw@db/music"
        )

    install_handler(monkeypatch, handle)

    def make_due() -> None:
        with session_factory() as db:
            row = db.get(Job, job_id)
            assert row is not None
            row.next_run = utcnow() - timedelta(seconds=1)
            db.commit()

    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 1
        assert row.started_at is None
        assert row.finished_at is None
        assert row.error is not None
        assert "RuntimeError" in row.error and "boom" in row.error
        assert settings.bootstrap_password not in row.error
        assert settings.app_key not in row.error
        assert settings.tidal_client_secret not in row.error
        assert "pw" not in row.error
        assert "***" in row.error
        first_delay = (row.next_run - utcnow()).total_seconds()
        assert 20 <= first_delay <= 35

    make_due()
    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 2
        second_delay = (row.next_run - utcnow()).total_seconds()
        assert 50 <= second_delay <= 65
        assert second_delay > first_delay

    make_due()
    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "failed"
        assert row.attempts == 3
        assert row.finished_at is not None
        assert row.error is not None
    assert attempts_seen == [1, 2, 3]
    assert run_next(settings) is False


def test_run_next_recovers_stale_running_jobs(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as db:
        stale = Job(
            kind="import",
            status="running",
            attempts=1,
            started_at=utcnow() - timedelta(hours=1),
            next_run=utcnow() - timedelta(hours=1),
        )
        fresh = Job(
            kind="import",
            status="running",
            attempts=1,
            started_at=utcnow(),
            next_run=utcnow() - timedelta(hours=1),
        )
        exhausted = Job(
            kind="import",
            status="running",
            attempts=3,
            started_at=utcnow() - timedelta(hours=1),
            next_run=utcnow() - timedelta(hours=1),
        )
        db.add_all([stale, fresh, exhausted])
        db.commit()
        stale_id, fresh_id, exhausted_id = stale.id, fresh.id, exhausted.id

    called: list[int] = []
    install_handler(monkeypatch, lambda db, job, settings: called.append(job.id))

    assert run_next(settings) is True
    assert called == [stale_id]
    with session_factory() as db:
        stale_row = db.get(Job, stale_id)
        fresh_row = db.get(Job, fresh_id)
        exhausted_row = db.get(Job, exhausted_id)
        assert stale_row is not None
        assert fresh_row is not None
        assert exhausted_row is not None
        assert stale_row.status == "done"
        assert stale_row.attempts == 2
        assert stale_row.progress == 100
        assert fresh_row.status == "running"
        assert fresh_row.attempts == 1
        assert exhausted_row.status == "failed"
        assert exhausted_row.finished_at is not None


def test_stale_recovery_exhaustion_emits_one_download_failed_notification(
    settings: Any,
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as db:
        stale = Job(
            kind="download",
            payload={"tidal_id": "99"},
            status="running",
            attempts=3,
            started_at=utcnow() - timedelta(hours=1),
            heartbeat_at=utcnow() - timedelta(hours=1),
            next_run=utcnow() - timedelta(hours=1),
        )
        db.add(stale)
        db.commit()
        job_id = int(stale.id)

    assert run_next(settings) is False
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "failed"
        assert row.finished_at is not None
        notes = db.scalars(
            select(Notification).where(Notification.kind == "download_failed")
        ).all()
        assert len(notes) == 1
        assert notes[0].dedupe_key == f"job:{job_id}:failed"
        assert notes[0].title == "Download failed"


def test_run_next_skips_locked_job_with_skip_locked(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as db:
        locked = Job(kind="import")
        available = Job(kind="import")
        db.add_all([locked, available])
        db.commit()
        locked_id, available_id = locked.id, available.id

    called: list[int] = []
    install_handler(monkeypatch, lambda db, job, settings: called.append(job.id))

    with session_factory() as lock_db:
        locked_row = lock_db.execute(
            select(Job).where(Job.id == locked_id).with_for_update()
        ).scalar_one()
        assert locked_row.id == locked_id
        assert run_next(settings) is True
        lock_db.rollback()
    assert called == [available_id]

    with session_factory() as db:
        locked_check = db.get(Job, locked_id)
        available_row = db.get(Job, available_id)
        assert locked_check is not None
        assert available_row is not None
        assert locked_check.status == "queued"
        assert locked_check.attempts == 0
        assert available_row.status == "done"


def test_worker_registers_periodic_single_concurrency_run_next(database_url: str) -> None:
    app = create_worker_app(database_url)
    tasks = list(app.periodic_registry.periodic_tasks.values())
    assert len(tasks) == 1
    periodic = tasks[0]
    assert periodic.task.name == "musicbuddy.run_next"
    assert periodic.periodic_id == "run_next"
    assert periodic.cron == RUN_NEXT_CRON
    assert periodic.cron.split()[-1] == "*/5"
    assert periodic.configure_kwargs["queueing_lock"] == "musicbuddy.run_next"
    assert periodic.configure_kwargs["lock"] == "musicbuddy.run_next"


@pytest.mark.parametrize("target_status", ["paused", "cancelled"])
@pytest.mark.parametrize("fail", [False, True])
def test_run_next_preserves_paused_and_cancelled_jobs(
    target_status: str,
    fail: bool,
    settings: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with session_factory() as db:
        job = Job(kind="import")
        db.add(job)
        db.commit()
        job_id = job.id

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        with session_factory() as other:
            row = other.get(Job, job.id)
            assert row is not None
            row.status = target_status
            if target_status == "cancelled":
                row.finished_at = utcnow()
            other.commit()
        if fail:
            raise RuntimeError("handler failed after state change")

    install_handler(monkeypatch, handle)
    assert run_next(settings) is True

    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == target_status
        assert row.attempts == 1
        assert row.progress == 0
        assert row.error is None
        if target_status == "cancelled":
            assert row.finished_at is not None
        else:
            assert row.finished_at is None


@pytest.mark.parametrize("fail", [False, True])
def test_run_next_tolerates_deleted_job(
    fail: bool,
    settings: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with session_factory() as db:
        job = Job(kind="import")
        db.add(job)
        db.commit()
        job_id = job.id

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        with session_factory() as other:
            row = other.get(Job, job.id)
            assert row is not None
            other.delete(row)
            other.commit()
        if fail:
            raise RuntimeError("handler failed after delete")

    install_handler(monkeypatch, handle)
    assert run_next(settings) is True
    with session_factory() as db:
        assert db.get(Job, job_id) is None


def test_enqueue_serializes_concurrent_duplicates(
    session_factory: sessionmaker[Session],
) -> None:
    barrier = threading.Barrier(2)
    ids: list[int] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()
    payloads = [
        {"nested": {"b": 2, "a": 1}, "name": "same"},
        {"name": "same", "nested": {"a": 1, "b": 2}},
    ]

    def worker(index: int) -> None:
        try:
            with session_factory() as db:
                barrier.wait(timeout=5)
                job = enqueue(db, "sync", 7, payloads[index], priority=3)
                db.commit()
                with results_lock:
                    ids.append(int(job.id))
        except BaseException as exc:  # noqa: BLE001
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert len(ids) == 2
    assert ids[0] == ids[1]
    with session_factory() as db:
        jobs = db.scalars(select(Job).where(Job.kind == "sync")).all()
        assert len(jobs) == 1


def test_run_next_sanitizes_signed_urls_and_bearer_tokens(
    settings: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with session_factory() as db:
        job = Job(kind="import")
        db.add(job)
        db.commit()
        job_id = job.id

    signed_url = (
        "https://storage.example/files/track.flac"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=AKIASECRETCREDENTIAL%2F20261217"
        "&X-Amz-Signature=deadbeefsignedsecret"
    )

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        raise RuntimeError(
            f"GET {signed_url} and /api/download?token=relative-secret-token "
            "Authorization: Bearer super-secret-bearer-token failed"
        )

    install_handler(monkeypatch, handle)
    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        error = row.error
        assert error is not None
        assert "https://storage.example/files/track.flac" in error
        assert "?***" in error
        assert "Bearer ***" in error
        for secret in (
            "AKIASECRETCREDENTIAL",
            "deadbeefsignedsecret",
            "relative-secret-token",
            "super-secret-bearer-token",
        ):
            assert secret not in error


def test_cancel_while_running_raises_job_stopped_and_stays_cancelled(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from musicbuddy.jobs.control import JobStopped, checkpoint

    with session_factory() as db:
        job = Job(kind="import")
        db.add(job)
        db.commit()
        job_id = job.id

    stopped_statuses: list[str] = []

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        with session_factory() as other:
            row = other.get(Job, job.id)
            assert row is not None
            row.status = "cancelled"
            row.finished_at = utcnow()
            other.commit()
        try:
            checkpoint(db, job)
        except JobStopped as stopped:
            stopped_statuses.append(stopped.status)
            raise

    install_handler(monkeypatch, handle)
    assert run_next(settings) is True
    assert stopped_statuses == ["cancelled"]

    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.finished_at is not None
        assert row.progress == 0
        assert row.error is None


def test_stale_claim_cannot_finalize_success_or_failure(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as db:
        ok_job = Job(kind="import")
        failing_job = Job(kind="import")
        db.add_all([ok_job, failing_job])
        db.commit()
        ok_id, failing_id = ok_job.id, failing_job.id

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        with session_factory() as other:
            row = other.get(Job, job.id)
            assert row is not None
            row.claim_token = "someone-else"
            other.commit()
        if job.id == failing_id:
            raise RuntimeError("should not fail another claim")

    install_handler(monkeypatch, handle)
    assert run_next(settings) is True
    assert run_next(settings) is True

    with session_factory() as db:
        ok_row = db.get(Job, ok_id)
        failing_row = db.get(Job, failing_id)
        assert ok_row is not None
        assert ok_row.status == "running"
        assert ok_row.claim_token == "someone-else"
        assert ok_row.progress == 0
        assert ok_row.finished_at is None
        assert failing_row is not None
        assert failing_row.status == "running"
        assert failing_row.claim_token == "someone-else"
        assert failing_row.error is None


def test_checkpoint_heartbeat_prevents_stale_recovery(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from musicbuddy.jobs.control import checkpoint

    with session_factory() as db:
        old_start = utcnow() - timedelta(hours=1)
        stale = Job(
            kind="import",
            status="running",
            attempts=1,
            started_at=old_start,
            heartbeat_at=utcnow() - timedelta(minutes=1),
            next_run=old_start,
        )
        due = Job(kind="import", next_run=utcnow() - timedelta(seconds=1))
        db.add_all([stale, due])
        db.commit()
        stale_id, due_id = stale.id, due.id

    called: list[int] = []

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        called.append(job.id)
        if job.id == due_id:
            checkpoint(db, job)
            with session_factory() as check:
                row = check.get(Job, job.id)
                assert row is not None
                assert row.heartbeat_at is not None
                assert (utcnow() - row.heartbeat_at).total_seconds() < 10

    install_handler(monkeypatch, handle)
    assert run_next(settings) is True
    assert called == [due_id]

    with session_factory() as db:
        stale_row = db.get(Job, stale_id)
        assert stale_row is not None
        assert stale_row.status == "running"
        assert stale_row.attempts == 1


def test_claim_sets_and_finalize_clears_claim_token(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as db:
        job = Job(kind="import")
        db.add(job)
        db.commit()
        job_id = job.id

    seen_tokens: list[str | None] = []

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        seen_tokens.append(job.claim_token)
        with session_factory() as check:
            row = check.get(Job, job.id)
            assert row is not None
            assert row.claim_token == job.claim_token
            assert row.claim_token is not None
            assert len(row.claim_token) == 32
            assert row.heartbeat_at is not None

    install_handler(monkeypatch, handle)
    assert run_next(settings) is True
    assert len(seen_tokens) == 1
    assert seen_tokens[0] is not None
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "done"
        assert row.claim_token is None


def install_monitor_handler(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[Session, Job, Any], None],
) -> None:
    module = types.ModuleType("musicbuddy.jobs.monitor")
    module.handle = handler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "musicbuddy.jobs.monitor", module)


def test_registry_priorities_download_kinds_and_handler_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert registry.PRIORITY == {
        "manual": 0,
        "new_release": 10,
        "discovery": 20,
        "backfill": 30,
        "upgrade": 40,
    }
    assert registry.DOWNLOAD_KINDS == frozenset({"download"})
    install_handler(monkeypatch, lambda db, job, settings: None)
    install_monitor_handler(monkeypatch, lambda db, job, settings: None)
    for kind in ("import", "download"):
        assert registry.handler_for(kind) is sys.modules["musicbuddy.jobs.library"].handle
    for kind in (
        "release_check",
        "discography_sync",
        "availability_check",
        "recycle_purge",
        "link_health",
    ):
        assert registry.handler_for(kind) is sys.modules["musicbuddy.jobs.monitor"].handle
    with pytest.raises(ValueError):
        registry.handler_for("unknown_kind")


def test_run_next_never_claims_pending_approval(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as db:
        approval = Job(kind="import", status="pending_approval", priority=0)
        queued = Job(kind="import", priority=5)
        db.add_all([approval, queued])
        db.commit()
        approval_id, queued_id = approval.id, queued.id
    called: list[int] = []
    install_handler(monkeypatch, lambda db, job, settings: called.append(job.id))
    assert run_next(settings) is True
    assert called == [queued_id]
    assert run_next(settings) is False
    with session_factory() as db:
        approval_row = db.get(Job, approval_id)
        queued_row = db.get(Job, queued_id)
        assert approval_row is not None and approval_row.status == "pending_approval"
        assert queued_row is not None and queued_row.status == "done"


def test_downloads_deferred_while_metadata_jobs_run(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[tuple[str, int]] = []
    install_handler(
        monkeypatch, lambda db, job, settings: called.append((job.kind, job.id))
    )
    install_monitor_handler(
        monkeypatch, lambda db, job, settings: called.append((job.kind, job.id))
    )

    with session_factory() as db:
        download = Job(kind="download", priority=0)
        metadata = Job(kind="release_check", priority=10)
        gate = SchedulerRun(
            name="download_gate", next_run=utcnow() + timedelta(seconds=60)
        )
        db.add_all([download, metadata, gate])
        db.commit()
        download_id, metadata_id = download.id, metadata.id

    assert run_next(settings) is True
    assert called == [("release_check", metadata_id)]
    assert run_next(settings) is False
    with session_factory() as db:
        row = db.get(Job, download_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 0


def test_download_gate_closes_for_quiet_hours_caps_disk_backoff_and_album_pause(
    settings: Any, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []
    install_handler(monkeypatch, lambda db, job, settings: called.append("download"))
    install_monitor_handler(
        monkeypatch, lambda db, job, settings: called.append("metadata")
    )

    def reset_jobs() -> None:
        with session_factory() as db:
            db.query(Job).delete()
            db.add_all(
                [
                    Job(kind="download", priority=0),
                    Job(kind="release_check", priority=10),
                ]
            )
            db.commit()

    # Quiet hours.
    reset_jobs()
    with session_factory() as db:
        settings_store.update(
            db, {"quiet_hours_start": "00:00", "quiet_hours_end": "23:59"}
        )
    called.clear()
    assert run_next(settings) is True
    assert called == ["metadata"]
    assert run_next(settings) is False
    with session_factory() as db:
        settings_store.update(db, {"quiet_hours_start": None, "quiet_hours_end": None})

    # Daily caps.
    reset_jobs()
    with session_factory() as db:
        settings_store.update(db, {"daily_tracks": 1})
        limiter.record_usage(db, "tidal", tracks=1)
    called.clear()
    assert run_next(settings) is True
    assert called == ["metadata"]
    from musicbuddy.db.music import UsageDaily

    with session_factory() as db:
        settings_store.update(db, {"daily_tracks": 500})
        db.query(UsageDaily).delete()
        db.commit()

    # Disk guard.
    reset_jobs()
    monkeypatch.setattr(
        limiter,
        "statvfs",
        lambda path: SimpleNamespace(f_bavail=1, f_blocks=1000, f_frsize=4096),
    )
    called.clear()
    assert run_next(settings) is True
    assert called == ["metadata"]

    # Provider backoff.
    engine = create_engine_from_url(settings.database_url)
    try:
        limiter.record_response(engine, "tidal", 429)
    finally:
        engine.dispose()
    reset_jobs()
    called.clear()
    assert run_next(settings) is True
    assert called == ["metadata"]

    # Album pause gate.
    with session_factory() as db:
        row = db.get(SchedulerRun, "download_gate")
        if row is None:
            db.add(
                SchedulerRun(
                    name="download_gate",
                    next_run=utcnow() + timedelta(seconds=60),
                )
            )
        else:
            row.next_run = utcnow() + timedelta(seconds=60)
        db.commit()
    reset_jobs()
    called.clear()
    assert run_next(settings) is True
    assert called == ["metadata"]


def test_shutdown_requeues_running_job_without_counting_attempt(
    settings: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = threading.Event()
    monkeypatch.setattr(control, "_shutdown_event", event)
    assert control.shutdown_requested() is False
    with session_factory() as db:
        job = Job(kind="import", status="queued", payload={"disc": 1})
        db.add(job)
        db.commit()
        job_id = job.id

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        job.progress = 25
        db.commit()
        checkpoint(db, job)

    install_handler(monkeypatch, handle)
    control.request_shutdown()
    assert control.shutdown_requested() is True
    assert issubclass(ShutdownRequested, JobStopped)

    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 0
        assert row.claim_token is None
        assert row.started_at is None
        assert row.finished_at is None
        assert row.progress == 25
        assert row.error is None
        assert row.next_run <= utcnow() + timedelta(seconds=1)


def test_disabled_downloads_stay_queued_while_metadata_jobs_run(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []
    install_handler(monkeypatch, lambda db, job, settings: called.append(job.kind))
    install_monitor_handler(
        monkeypatch, lambda db, job, settings: called.append(job.kind)
    )
    settings = settings_factory(downloads_enabled=False)
    with session_factory() as db:
        download = Job(kind="download", priority=0)
        metadata = Job(kind="release_check", priority=10)
        db.add_all([download, metadata])
        db.commit()
        download_id = download.id

    assert run_next(settings) is True
    assert called == ["release_check"]
    assert run_next(settings) is False
    with session_factory() as db:
        row = db.get(Job, download_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 0


def test_download_concurrency_setting_controls_parallel_claims(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(downloads_enabled=True)
    entered: list[int] = []
    first_entered = threading.Event()
    both_entered = threading.Event()
    release = threading.Event()

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        entered.append(int(job.id))
        if len(entered) == 1:
            first_entered.set()
        if len(entered) == 2:
            both_entered.set()
        assert release.wait(timeout=5)

    install_handler(monkeypatch, handle)

    def start_run() -> tuple[threading.Thread, list[BaseException]]:
        errors: list[BaseException] = []

        def target() -> None:
            try:
                run_next(settings)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=target)
        thread.start()
        return thread, errors

    with session_factory() as db:
        db.add_all(
            [
                Job(kind="download", payload={"tidal_id": "1"}, priority=0),
                Job(kind="download", payload={"tidal_id": "2"}, priority=0),
            ]
        )
        db.commit()

    thread, errors = start_run()
    assert first_entered.wait(timeout=5)
    # One slot is held, so the second session cannot claim the other download.
    assert run_next(settings) is False
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []

    with session_factory() as db:
        rows = db.scalars(select(Job).order_by(Job.id)).all()
        assert [row.status for row in rows] == ["done", "queued"]
        assert rows[0].attempts == 1
        assert rows[1].attempts == 0
        db.query(Job).delete()
        settings_store.update(db, {"download_concurrency": 2})
        db.add_all(
            [
                Job(kind="download", payload={"tidal_id": "3"}, priority=0),
                Job(kind="download", payload={"tidal_id": "4"}, priority=0),
            ]
        )
        db.commit()
        first_id, second_id = (
            row.id for row in db.scalars(select(Job).order_by(Job.id)).all()
        )

    entered.clear()
    first_entered.clear()
    both_entered.clear()
    release.clear()
    first_thread, first_errors = start_run()
    assert first_entered.wait(timeout=5)
    second_thread, second_errors = start_run()
    assert both_entered.wait(timeout=5)
    release.set()
    first_thread.join(timeout=5)
    second_thread.join(timeout=5)
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert first_errors == [] and second_errors == []
    assert set(entered) == {first_id, second_id}
    with session_factory() as db:
        rows = db.scalars(select(Job).order_by(Job.id)).all()
        assert [row.status for row in rows] == ["done", "done"]
        assert [row.attempts for row in rows] == [1, 1]


def test_provider_blocked_defers_job_without_counting_attempt(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    until = utcnow() + timedelta(minutes=7)
    settings = settings_factory(downloads_enabled=True)

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        raise ProviderBlocked("tidal", until)

    install_handler(monkeypatch, handle)
    with session_factory() as db:
        job = Job(kind="download", payload={"tidal_id": "42"}, status="queued")
        db.add(job)
        db.commit()
        job_id = job.id

    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 0
        assert row.claim_token is None
        assert row.heartbeat_at is None
        assert row.started_at is None
        assert row.finished_at is None
        assert row.error is None
        assert row.next_run == until
        runs = db.scalars(select(JobRun).where(JobRun.job_id == job_id)).all()
        assert len(runs) == 1
        assert runs[0].status == "deferred"
        assert runs[0].attempt == 1
        assert runs[0].finished_at is not None
        assert "ProviderBlocked" in (runs[0].error or "")


def test_job_run_history_is_preserved_across_retries(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory()
    calls = 0

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom https://example.test/a?token=secret")

    install_monitor_handler(monkeypatch, handle)
    with session_factory() as db:
        job = Job(kind="release_check", status="queued")
        db.add(job)
        db.commit()
        job_id = job.id

    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 1
        row.next_run = utcnow()
        db.commit()

    assert run_next(settings) is True
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "done"
        assert row.attempts == 2
        runs = db.scalars(
            select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.id)
        ).all()
        assert len(runs) == 2
        assert [run.attempt for run in runs] == [1, 2]
        assert [run.status for run in runs] == ["failed", "done"]
        assert all(run.started_at is not None for run in runs)
        assert all(run.finished_at is not None for run in runs)
        assert runs[0].error is not None
        assert "RuntimeError: boom" in runs[0].error
        assert "token=secret" not in runs[0].error
        assert runs[1].error is None
        assert runs[0].claim_token != runs[1].claim_token


def test_download_notifications_are_deduped_on_rerun(
    settings_factory: Any,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_factory(downloads_enabled=True)
    should_fail = [False]

    def handle(db: Session, job: Job, settings_arg: Any) -> None:
        if should_fail[0]:
            raise RuntimeError("download exploded")

    install_handler(monkeypatch, handle)
    with session_factory() as db:
        job = Job(kind="download", payload={"tidal_id": "7"}, status="queued")
        db.add(job)
        db.commit()
        job_id = job.id

    assert run_next(settings) is True
    with session_factory() as db:
        notes = db.scalars(
            select(Notification).order_by(Notification.id)
        ).all()
        assert len(notes) == 1
        assert notes[0].kind == "downloaded"
        assert notes[0].dedupe_key == f"job:{job_id}:downloaded"
        row = db.get(Job, job_id)
        assert row is not None
        row.status = "queued"
        row.claim_token = None
        row.finished_at = None
        row.next_run = utcnow()
        db.commit()

    assert run_next(settings) is True
    with session_factory() as db:
        notes = db.scalars(
            select(Notification).order_by(Notification.id)
        ).all()
        assert len(notes) == 1
        assert notes[0].dedupe_key == f"job:{job_id}:downloaded"

    should_fail[0] = True
    with session_factory() as db:
        failing = Job(kind="download", payload={"tidal_id": "8"}, status="queued")
        db.add(failing)
        db.commit()
        failing_id = failing.id

    for _ in range(3):
        assert run_next(settings) is True
        with session_factory() as db:
            row = db.get(Job, failing_id)
            assert row is not None
            if row.status == "queued":
                row.next_run = utcnow()
                db.commit()

    with session_factory() as db:
        row = db.get(Job, failing_id)
        assert row is not None
        assert row.status == "failed"
        failed_notes = db.scalars(
            select(Notification).where(Notification.kind == "download_failed")
        ).all()
        assert len(failed_notes) == 1
        assert failed_notes[0].dedupe_key == f"job:{failing_id}:failed"
        row.status = "queued"
        row.claim_token = None
        row.finished_at = None
        row.next_run = utcnow()
        db.commit()
    assert run_next(settings) is True
    with session_factory() as db:
        failed_notes = db.scalars(
            select(Notification).where(Notification.kind == "download_failed")
        ).all()
        assert len(failed_notes) == 1

def _queued_import_with_file(
    session_factory: sessionmaker[Session],
    path: Path,
    *,
    attempts: int = 0,
) -> int:
    path.write_bytes(b"staged")
    with session_factory() as db:
        job = Job(
            kind="listen_import",
            status="queued",
            priority=0,
            payload={"path": str(path)},
            attempts=attempts,
            next_run=utcnow(),
        )
        db.add(job)
        db.commit()
        return int(job.id)


def test_listen_import_hook_runs_after_done_commit_and_removes_file(
    settings: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "import.csv"
    job_id = _queued_import_with_file(session_factory, path)
    monkeypatch.setattr(relay_jobs, "handle", lambda db, job, settings_arg: None)
    original_cleanup = relay_jobs.cleanup_import_file
    observed: list[tuple[bool, str | None]] = []

    def cleanup_after_done(job: Job) -> None:
        with session_factory() as check:
            row = check.get(Job, int(job.id))
            observed.append((path.exists(), row.status if row is not None else None))
        original_cleanup(job)

    monkeypatch.setattr(relay_jobs, "cleanup_import_file", cleanup_after_done)

    assert run_next(settings) is True

    assert observed == [(True, "done")]
    assert not path.exists()
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "done"
        assert row.error is None


def test_listen_import_file_stays_when_dispatch_crashes_before_done_commit(
    settings: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "crash.csv"
    job_id = _queued_import_with_file(session_factory, path)
    monkeypatch.setattr(relay_jobs, "handle", lambda db, job, settings_arg: None)
    original_lock_job = dispatch._lock_job
    calls = 0

    def crash_once(db: Session, target_id: int) -> Job | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("crash before done commit")
        return original_lock_job(db, target_id)

    monkeypatch.setattr(dispatch, "_lock_job", crash_once)

    with pytest.raises(RuntimeError, match="crash before done commit"):
        run_next(settings)

    assert path.exists()
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "running"
        assert row.attempts == 1
        assert row.claim_token is not None
        stale = utcnow() - timedelta(hours=1)
        row.started_at = stale
        row.heartbeat_at = stale
        db.commit()

    assert run_next(settings) is True

    assert not path.exists()
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "done"
        assert row.attempts == 2


def test_listen_import_final_failure_hook_removes_file_after_failed_commit(
    settings: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "failed.csv"
    job_id = _queued_import_with_file(session_factory, path, attempts=2)

    def fail(db: Session, job: Job, settings_arg: Any) -> None:
        raise RuntimeError("import failed")

    monkeypatch.setattr(relay_jobs, "handle", fail)

    assert run_next(settings) is True

    assert not path.exists()
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "failed"
        assert row.attempts == 3
        assert row.finished_at is not None


def test_listen_import_cancelled_hook_removes_file_after_cancel_commit(
    settings: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "cancelled.csv"
    job_id = _queued_import_with_file(session_factory, path)

    def cancel(db: Session, job: Job, settings_arg: Any) -> None:
        with session_factory() as other:
            row = other.get(Job, int(job.id))
            assert row is not None
            row.status = "cancelled"
            row.finished_at = utcnow()
            other.commit()
        raise control.JobStopped("cancelled")

    monkeypatch.setattr(relay_jobs, "handle", cancel)

    assert run_next(settings) is True

    assert not path.exists()
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.finished_at is not None


def test_listen_import_hook_exception_is_logged_without_changing_state(
    settings: Any,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "hook-error.csv"
    job_id = _queued_import_with_file(session_factory, path)
    monkeypatch.setattr(relay_jobs, "handle", lambda db, job, settings_arg: None)

    def broken_cleanup(job: Job) -> None:
        raise RuntimeError("cleanup exploded")

    monkeypatch.setattr(relay_jobs, "cleanup_import_file", broken_cleanup)
    caplog.set_level(logging.ERROR, logger="musicbuddy.jobs.dispatch")

    assert run_next(settings) is True

    assert path.exists()
    with session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "done"
        assert row.error is None
        assert row.finished_at is not None
    assert "Terminal hook failed for job" in caplog.text
    assert "cleanup exploded" in caplog.text
