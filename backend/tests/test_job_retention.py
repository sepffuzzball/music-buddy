"""Tests for terminal job history retention (scheduler)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings
from musicbuddy.db.music import Job, JobRun, SchedulerRun, UsageLedger
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import scheduler

BASE = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _reset_prune_cadence() -> Iterator[None]:
    scheduler.reset_job_history_prune_cadence()
    yield
    scheduler.reset_job_history_prune_cadence()


def _job(
    *,
    status: str = "done",
    when: datetime = BASE,
    kind: str = "import",
    extra: dict[str, Any] | None = None,
) -> Job:
    return Job(
        kind=kind,
        status=status,
        priority=0,
        payload={},
        extra=extra or {},
        progress=100,
        attempts=1,
        started_at=when,
        finished_at=when if status in ("done", "cancelled", "failed") else None,
        next_run=when,
        created_at=when,
    )


def _add_bulk(
    db: Session,
    count: int,
    *,
    start: datetime,
    step: timedelta = timedelta(minutes=1),
    factory: Callable[[int, datetime], Job] | None = None,
) -> list[Job]:
    jobs: list[Job] = []
    for index in range(count):
        when = start + step * index
        if factory is None:
            status = "done" if index % 2 == 0 else "cancelled"
            jobs.append(_job(status=status, when=when))
        else:
            jobs.append(factory(index, when))
    db.add_all(jobs)
    db.flush()
    return jobs


def _baseline(db: Session, start: datetime, count: int = 1000) -> list[Job]:
    jobs = [_job(when=start) for _ in range(count)]
    db.add_all(jobs)
    return jobs


def test_prune_keeps_newest_1000_mixed_done_and_cancelled(db: Session) -> None:
    jobs = _add_bulk(db, 1005, start=BASE)
    db.commit()
    ids = [int(job.id) for job in jobs]

    assert scheduler.prune_job_history(db) == 5
    assert set(db.scalars(select(Job.id)).all()) == set(ids[5:])
    kept = db.scalars(select(Job).where(Job.id.in_(ids[5:]))).all()
    assert {job.status for job in kept} == {"done", "cancelled"}


def test_prune_tie_breaks_by_id_and_uses_created_at_when_not_finished(
    db: Session,
) -> None:
    same_time = [
        _job(status="done" if index % 2 == 0 else "cancelled", when=BASE)
        for index in range(1002)
    ]
    unfinished = _job(status="done", when=BASE)
    unfinished.finished_at = None
    unfinished.created_at = BASE + timedelta(hours=1)
    jobs = [*same_time, unfinished]
    db.add_all(jobs)
    db.flush()
    ids = [int(job.id) for job in jobs]
    db.commit()

    assert scheduler.prune_job_history(db) == 3
    remaining = set(db.scalars(select(Job.id)).all())
    assert remaining == set(ids[3:])
    assert int(unfinished.id) in remaining


def test_prune_protects_recovery_records_and_leaves_other_statuses(
    db: Session,
) -> None:
    old = BASE
    old_jobs: dict[str, Job] = {
        "unfinished_run": _job(when=old),
        "finished_run": _job(when=old),
        "claim_token": _job(when=old),
        "heartbeat_only": _job(when=old),
        "manifest_conflict": _job(
            when=old, extra={"upgrade_manifest_conflict": True}
        ),
        "published_cancelled_download": _job(
            status="cancelled",
            kind="download",
            when=old,
            extra={"phase": "published"},
        ),
        "published_done_download": _job(
            status="done",
            kind="download",
            when=old,
            extra={"phase": "published"},
        ),
        "confirmed_done_download": _job(
            status="done",
            kind="download",
            when=old,
            extra={"phase": "confirmed"},
        ),
        "staging_cancelled_download": _job(
            status="cancelled",
            kind="download",
            when=old,
            extra={"phase": "staging"},
        ),
        "published_import": _job(
            status="cancelled",
            kind="import",
            when=old,
            extra={"phase": "published"},
        ),
    }
    old_jobs["claim_token"].claim_token = "active-token"
    old_jobs["heartbeat_only"].heartbeat_at = old
    for status in (
        "failed",
        "rejected",
        "paused",
        "pending_approval",
        "running",
        "queued",
    ):
        old_jobs[f"status_{status}"] = _job(status=status, when=old)
    db.add_all(list(old_jobs.values()))
    db.flush()
    ids = {name: int(job.id) for name, job in old_jobs.items()}
    db.add_all(
        [
            JobRun(
                job_id=ids["unfinished_run"],
                attempt=1,
                claim_token="run-1",
                status="running",
                started_at=old,
            ),
            JobRun(
                job_id=ids["finished_run"],
                attempt=1,
                claim_token="run-2",
                status="done",
                started_at=old,
                finished_at=old,
            ),
        ]
    )
    ledger = UsageLedger(
        user_id=None, kind="download_bytes", amount=42, job_id=ids["finished_run"]
    )
    db.add(ledger)
    _baseline(db, old + timedelta(hours=1))
    db.commit()
    ledger_id = int(ledger.id)

    assert scheduler.prune_job_history(db) == 4

    remaining = set(db.scalars(select(Job.id)).all())
    protected = {
        "unfinished_run",
        "claim_token",
        "manifest_conflict",
        "published_cancelled_download",
        "published_done_download",
        "staging_cancelled_download",
    }
    for name in protected:
        assert ids[name] in remaining
    for name in (
        "failed",
        "rejected",
        "paused",
        "pending_approval",
        "running",
        "queued",
    ):
        assert ids[f"status_{name}"] in remaining
    assert len(remaining) == 1012
    for name in (
        "finished_run",
        "heartbeat_only",
        "confirmed_done_download",
        "published_import",
    ):
        assert ids[name] not in remaining

    runs = db.scalars(select(JobRun)).all()
    assert {int(run.job_id) for run in runs} == {ids["unfinished_run"]}
    ledger_row = db.get(UsageLedger, ledger_id)
    assert ledger_row is not None
    assert ledger_row.job_id == ids["finished_run"]
    assert ledger_row.amount == 42


def test_prune_cascades_runs_and_preserves_usage_ledger(db: Session) -> None:
    target = _job(when=BASE)
    db.add(target)
    db.flush()
    target_id = int(target.id)
    db.add_all(
        [
            JobRun(
                job_id=target_id,
                attempt=1,
                claim_token="attempt-1",
                status="failed",
                started_at=BASE,
                finished_at=BASE,
            ),
            JobRun(
                job_id=target_id,
                attempt=2,
                claim_token="attempt-2",
                status="done",
                started_at=BASE,
                finished_at=BASE,
            ),
        ]
    )
    ledger = UsageLedger(
        user_id=None, kind="download_bytes", amount=99, job_id=target_id
    )
    db.add(ledger)
    _baseline(db, BASE + timedelta(hours=1))
    db.commit()
    ledger_id = int(ledger.id)

    assert scheduler.prune_job_history(db) == 1
    assert db.get(Job, target_id) is None
    assert db.scalars(select(JobRun).where(JobRun.job_id == target_id)).all() == []
    ledger_row = db.get(UsageLedger, ledger_id)
    assert ledger_row is not None
    assert ledger_row.job_id == target_id
    assert ledger_row.amount == 99


def test_prune_is_bounded_and_idempotent(db: Session) -> None:
    jobs = _add_bulk(db, 1605, start=BASE)
    db.commit()
    ids = [int(job.id) for job in jobs]

    assert scheduler.prune_job_history(db) == 500
    assert set(db.scalars(select(Job.id)).all()) == set(ids[500:])
    assert scheduler.prune_job_history(db) == 105
    assert set(db.scalars(select(Job.id)).all()) == set(ids[605:])
    assert scheduler.prune_job_history(db) == 0
    assert set(db.scalars(select(Job.id)).all()) == set(ids[605:])


def test_prune_skips_locked_rows_and_does_not_delete_retried_jobs(
    db: Session, database_url: str
) -> None:
    locked = _job(status="cancelled", when=BASE)
    retried = _job(status="cancelled", when=BASE)
    db.add_all([locked, retried])
    db.flush()
    locked_id = int(locked.id)
    retried_id = int(retried.id)
    _baseline(db, BASE + timedelta(hours=1))
    db.commit()

    engine = create_engine_from_url(database_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                select(Job.id).where(Job.id == locked_id).with_for_update()
            ).scalar_one()
            assert scheduler.prune_job_history(db) == 1
            assert db.get(Job, locked_id) is not None
            assert db.get(Job, retried_id) is None
            conn.execute(
                update(Job).where(Job.id == locked_id).values(status="queued")
            )
    finally:
        engine.dispose()

    assert scheduler.prune_job_history(db) == 0
    db.expire_all()
    row = db.get(Job, locked_id)
    assert row is not None
    assert row.status == "queued"


def test_tick_prunes_job_history_after_schedule_work(
    db: Session, settings_factory: Any
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {"release_check": "0 * * * *"}})
    init_now = datetime(2026, 1, 7, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init_now) == []

    jobs = [
        _job(
            status="done" if index % 2 == 0 else "cancelled",
            when=BASE + timedelta(minutes=index),
        )
        for index in range(1005)
    ]
    db.add_all(jobs)
    db.commit()
    ids = [int(job.id) for job in jobs]

    scheduler.reset_job_history_prune_cadence()
    due = datetime(2026, 1, 7, 2, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, due) == ["release_check"]
    queued = db.scalars(select(Job).where(Job.kind == "release_check")).all()
    assert len(queued) == 1
    assert queued[0].status == "queued"
    remaining = set(
        db.scalars(
            select(Job.id).where(Job.status.in_(("done", "cancelled")))
        ).all()
    )
    assert remaining == set(ids[5:])


def test_tick_keeps_schedule_work_when_prune_fails(
    db: Session,
    settings_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {"release_check": "0 * * * *"}})
    init_now = datetime(2026, 1, 7, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, init_now) == []

    calls: list[Session] = []

    def fail_prune(session: Session) -> int:
        calls.append(session)
        raise RuntimeError("prune failed")

    monkeypatch.setattr(scheduler, "prune_job_history", fail_prune)
    scheduler.reset_job_history_prune_cadence()
    due = datetime(2026, 1, 7, 2, 0, tzinfo=UTC)
    with caplog.at_level(logging.ERROR):
        assert scheduler.tick(db, settings, due) == ["release_check"]
    assert len(calls) == 1
    assert "Failed to prune job history" in caplog.text
    assert any(record.exc_info is not None for record in caplog.records)
    jobs = db.scalars(select(Job).where(Job.kind == "release_check")).all()
    assert len(jobs) == 1
    row = db.get(SchedulerRun, "release_check")
    assert row is not None
    assert row.last_run is not None
    assert row.occurrence == due


def test_tick_prunes_job_history_at_most_every_ten_minutes(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings: Settings = settings_factory()
    settings_store.update(db, {"schedules": {}})
    clock = [100.0]
    calls: list[float] = []

    def record_prune(session: Session) -> int:
        del session
        calls.append(clock[0])
        return 0

    monkeypatch.setattr(scheduler, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler, "prune_job_history", record_prune)
    now = datetime(2026, 1, 7, 1, 0, tzinfo=UTC)
    assert scheduler.tick(db, settings, now) == []
    assert calls == [100.0]

    clock[0] += 599
    assert scheduler.tick(db, settings, now + timedelta(minutes=5)) == []
    assert calls == [100.0]

    clock[0] += 1
    assert scheduler.tick(db, settings, now + timedelta(minutes=10)) == []
    assert calls == [100.0, 700.0]
