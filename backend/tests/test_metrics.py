from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from musicbuddy.core import metrics as metrics_module
from musicbuddy.core.config import Settings
from musicbuddy.core.metrics import MetricsCache, collect_metrics, render_metrics
from musicbuddy.db.listening import Listen, RelayOutbox
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    Job,
    JobRun,
    Link,
    Notification,
    ProviderState,
    UsageDaily,
)
from musicbuddy.main import create_app

SAMPLE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? (\S+)$"
)
LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def _parse_metrics(body: str) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    try:
        from prometheus_client.parser import text_string_to_metric_families
    except ImportError:
        text_string_to_metric_families = None
    if text_string_to_metric_families is not None:
        families = list(text_string_to_metric_families(body))
        assert families
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        match = SAMPLE_RE.match(line)
        assert match is not None, line
        name = match.group(1)
        labels_raw = match.group(2) or ""
        labels = {
            key: value.replace('\\"', '"').replace("\\\\", "\\")
            for key, value in LABEL_RE.findall(labels_raw)
        }
        samples[(name, tuple(sorted(labels.items())))] = float(match.group(3))
    return samples


def _value(
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float],
    name: str,
    **labels: str,
) -> float:
    return samples[(name, tuple(sorted(labels.items())))]


def test_metrics_exposes_database_families_and_values(app: Any) -> None:
    now = datetime.now(UTC)
    today = now.date()
    with app.state.session_factory() as db:
        user = User(
            name="Metrics Member",
            role="member",
            theme="system",
            auth_source="bootstrap",
            username="metrics-member",
        )
        db.add(user)
        db.flush()

        download_done = Job(
            kind="download",
            user_id=user.id,
            status="done",
            started_at=now - timedelta(hours=2),
            finished_at=now - timedelta(hours=1),
        )
        import_running = Job(
            kind="import",
            user_id=user.id,
            status="running",
            started_at=now - timedelta(minutes=5),
        )
        db.add_all(
            [
                download_done,
                import_running,
                Job(kind="download", user_id=user.id, status="queued"),
                Job(kind="import", user_id=user.id, status="queued"),
            ]
        )
        db.flush()
        db.add_all(
            [
                JobRun(
                    job_id=download_done.id,
                    attempt=1,
                    claim_token="token-1",
                    status="done",
                    started_at=now - timedelta(hours=2),
                    finished_at=now - timedelta(hours=2) + timedelta(seconds=10),
                ),
                JobRun(
                    job_id=download_done.id,
                    attempt=2,
                    claim_token="token-2",
                    status="failed",
                    started_at=now - timedelta(hours=3),
                    finished_at=now - timedelta(hours=3) + timedelta(milliseconds=500),
                ),
                JobRun(
                    job_id=download_done.id,
                    attempt=3,
                    claim_token="token-old",
                    status="failed",
                    started_at=now - timedelta(hours=30),
                    finished_at=now - timedelta(hours=30) + timedelta(seconds=1),
                ),
                JobRun(
                    job_id=import_running.id,
                    attempt=1,
                    claim_token="token-3",
                    status="done",
                    started_at=now - timedelta(hours=1),
                    finished_at=now - timedelta(hours=1) + timedelta(seconds=4000),
                ),
            ]
        )
        db.add(
            UsageDaily(day=today, provider="tidal", tracks=4, bytes=987654)
        )
        db.add(
            ProviderState(
                provider="tidal",
                consecutive_429=2,
                backoff_until=now + timedelta(seconds=120),
                paused_until=now + timedelta(seconds=60),
            )
        )
        db.add_all(
            [
                Link(key="tidal:download", user_id=user.id, secret="1"),
                Link(key="plex_webhook", user_id=None, secret="2"),
                Link(
                    key=f"tidal:personal:{user.id}",
                    user_id=user.id,
                    secret="3",
                ),
                Link(
                    key=f"relay:lastfm:{user.id}",
                    user_id=user.id,
                    secret="4",
                ),
                Link(
                    key=f"relay:listenbrainz:{user.id}",
                    user_id=user.id,
                    secret="5",
                ),
            ]
        )
        listen = Listen(
            user_id=user.id,
            listened_at=now,
            source="plex_webhook",
            client="plex",
            artist_name="Artist",
            track_name="Track",
        )
        db.add(listen)
        db.flush()
        db.add_all(
            [
                RelayOutbox(
                    listen_id=listen.id,
                    user_id=user.id,
                    target="listenbrainz",
                    state="pending",
                ),
                RelayOutbox(
                    listen_id=listen.id,
                    user_id=user.id,
                    target="lastfm",
                    state="sent",
                ),
            ]
        )
        db.add(
            Notification(
                user_id=user.id,
                kind="new_release",
                title="New release",
                body="Body",
                state="pending",
            )
        )
        db.add(
            Notification(
                user_id=user.id,
                kind="new_release",
                title="Delivered",
                body="Body",
                state="delivered",
            )
        )

        db.execute(text("DELETE FROM review_items"))
        db.execute(
            text(
                "INSERT INTO review_items (kind, status, dedupe_key) VALUES "
                "('drift', 'open', 'metrics-drift-open-1'), "
                "('drift', 'open', 'metrics-drift-open-2'), "
                "('drift', 'applied', 'metrics-drift-applied'), "
                "('duplicate', 'open', 'metrics-duplicate-open')"
            )
        )
        db.commit()

    with TestClient(app) as client:
        response = client.get("/metrics")
    assert response.status_code == 200, response.text
    body = response.text
    assert body.endswith("\n")
    assert "process_uptime_seconds" in body
    assert "musicbuddy_build_info" in body
    samples = _parse_metrics(body)

    for family in (
        "musicbuddy_metrics_scrape_error",
        "musicbuddy_jobs",
        "musicbuddy_job_duration_seconds_bucket",
        "musicbuddy_job_duration_seconds_sum",
        "musicbuddy_job_duration_seconds_count",
        "musicbuddy_job_failures_24h",
        "musicbuddy_downloads_completed_24h",
        "musicbuddy_tracks_downloaded_today",
        "musicbuddy_bytes_downloaded_today",
        "musicbuddy_provider_consecutive_429",
        "musicbuddy_provider_blocked",
        "musicbuddy_provider_blocked_until_seconds",
        "musicbuddy_link_up",
        "musicbuddy_relay_outbox",
        "musicbuddy_notifications_pending",
        "musicbuddy_review_items_open",
    ):
        base = family.removesuffix("_bucket").removesuffix("_sum").removesuffix(
            "_count"
        )
        assert f"# TYPE {base} " in body
        assert any(name == family for name, _ in samples), family

    assert _value(samples, "musicbuddy_metrics_scrape_error") == 0
    assert _value(
        samples, "musicbuddy_jobs", kind="download", status="queued"
    ) == 1
    assert _value(
        samples, "musicbuddy_jobs", kind="download", status="running"
    ) == 0
    assert _value(
        samples, "musicbuddy_jobs", kind="import", status="running"
    ) == 1
    assert _value(
        samples,
        "musicbuddy_job_duration_seconds_bucket",
        kind="download",
        le="1",
    ) == 1
    assert _value(
        samples,
        "musicbuddy_job_duration_seconds_bucket",
        kind="download",
        le="30",
    ) == 2
    assert _value(
        samples,
        "musicbuddy_job_duration_seconds_bucket",
        kind="download",
        le="+Inf",
    ) == 2
    assert _value(
        samples,
        "musicbuddy_job_duration_seconds_count",
        kind="download",
    ) == 2
    assert _value(
        samples,
        "musicbuddy_job_duration_seconds_sum",
        kind="download",
    ) == pytest.approx(10.5)
    assert _value(
        samples,
        "musicbuddy_job_duration_seconds_bucket",
        kind="import",
        le="3600",
    ) == 0
    assert _value(
        samples,
        "musicbuddy_job_duration_seconds_bucket",
        kind="import",
        le="+Inf",
    ) == 1
    assert _value(
        samples, "musicbuddy_job_failures_24h", kind="download"
    ) == 1
    assert _value(
        samples, "musicbuddy_job_failures_24h", kind="import"
    ) == 0
    assert _value(samples, "musicbuddy_downloads_completed_24h") == 1
    assert _value(
        samples, "musicbuddy_tracks_downloaded_today", provider="tidal"
    ) == 4
    assert _value(
        samples, "musicbuddy_bytes_downloaded_today", provider="tidal"
    ) == 987654
    assert _value(
        samples, "musicbuddy_provider_consecutive_429", provider="tidal"
    ) == 2
    assert _value(
        samples, "musicbuddy_provider_blocked", provider="tidal"
    ) == 1
    assert _value(
        samples,
        "musicbuddy_provider_blocked_until_seconds",
        provider="tidal",
    ) == pytest.approx(120.0, abs=2.0)
    assert _value(
        samples, "musicbuddy_link_up", link="tidal_download"
    ) == 1
    assert _value(samples, "musicbuddy_link_up", link="plex") == 1
    assert _value(
        samples, "musicbuddy_link_up", link="tidal_personal", status="linked"
    ) == 1
    assert _value(
        samples, "musicbuddy_link_up", link="lastfm", status="linked"
    ) == 1
    assert _value(
        samples, "musicbuddy_link_up", link="listenbrainz", status="linked"
    ) == 1
    assert _value(
        samples,
        "musicbuddy_relay_outbox",
        target="listenbrainz",
        state="pending",
    ) == 1
    assert _value(
        samples, "musicbuddy_relay_outbox", target="lastfm", state="sent"
    ) == 1
    assert _value(samples, "musicbuddy_notifications_pending") == 1
    assert _value(
        samples, "musicbuddy_review_items_open", kind="drift"
    ) == 2
    assert _value(
        samples, "musicbuddy_review_items_open", kind="duplicate"
    ) == 1


def test_metrics_are_cached_for_15_seconds(app: Any) -> None:
    with TestClient(app) as client:
        first = client.get("/metrics")
        assert first.status_code == 200
        first_samples = _parse_metrics(first.text)
        assert _value(
            first_samples, "musicbuddy_jobs", kind="download", status="queued"
        ) == 0

        with app.state.session_factory() as db:
            db.add(Job(kind="download", status="queued"))
            db.commit()

        cached = client.get("/metrics")
        assert cached.status_code == 200
        cached_samples = _parse_metrics(cached.text)
        assert _value(
            cached_samples, "musicbuddy_jobs", kind="download", status="queued"
        ) == 0

        cache = app.state.metrics_cache
        assert isinstance(cache, MetricsCache)
        cache.clear()
        fresh = client.get("/metrics")
        assert fresh.status_code == 200
        fresh_samples = _parse_metrics(fresh.text)
        assert _value(
            fresh_samples, "musicbuddy_jobs", kind="download", status="queued"
        ) == 1


def test_metrics_cache_ttl_expires() -> None:
    cache = MetricsCache(ttl=15.0)
    settings = Settings(demo_mode=True)
    first = cache.get(None, settings, now=1000.0)
    assert first.scrape_error is False
    assert cache.get(None, settings, now=1014.9) is first
    second = cache.get(None, settings, now=1015.0)
    assert second is not first


def test_metrics_database_error_sets_scrape_error(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(metrics_module, "_populate_snapshot", boom)
    with TestClient(app) as client:
        response = client.get("/metrics")
    assert response.status_code == 200
    samples = _parse_metrics(response.text)
    assert _value(samples, "musicbuddy_metrics_scrape_error") == 1
    assert "process_uptime_seconds" in response.text


def test_metrics_token_requires_bearer_auth(settings_factory: Any) -> None:
    app = create_app(settings_factory(metrics_token="scrape-secret"))
    with TestClient(app) as client:
        missing = client.get("/metrics")
        assert missing.status_code == 401
        assert missing.headers.get("www-authenticate") == "Bearer"

        wrong = client.get("/metrics", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401

        allowed = client.get(
            "/metrics", headers={"Authorization": "Bearer scrape-secret"}
        )
        assert allowed.status_code == 200
        assert "musicbuddy_jobs" in allowed.text


def test_metrics_token_handles_non_ascii_and_malformed_headers(
    settings_factory: Any,
) -> None:
    app = create_app(settings_factory(metrics_token="scrape-secret"))
    with TestClient(app) as client:
        malformed = [
            b"",
            b"Bearer",
            b"Basic abc",
            "Bearer s\u00e9cret".encode("utf-8"),
            b"Bearer \xff\xfe",
        ]
        for value in malformed:
            response = client.get("/metrics", headers={b"authorization": value})
            assert response.status_code == 401, value

        allowed = client.get(
            "/metrics", headers={b"authorization": b"Bearer scrape-secret"}
        )
        assert allowed.status_code == 200


def test_metrics_demo_mode_returns_zeroed_families(settings_factory: Any) -> None:
    app = create_app(settings_factory(demo_mode=True))
    with TestClient(app) as client:
        response = client.get("/metrics")
    assert response.status_code == 200
    samples = _parse_metrics(response.text)
    assert _value(samples, "musicbuddy_metrics_scrape_error") == 0
    assert _value(
        samples, "musicbuddy_jobs", kind="download", status="queued"
    ) == 0


def test_collect_metrics_handles_review_table_absence(
    app: Any,
) -> None:
    with app.state.session_factory() as db:
        db.execute(text("ALTER TABLE review_items RENAME TO review_items_absent"))
        db.commit()
    try:
        snapshot = collect_metrics(
            app.state.engine, app.state.settings, datetime.now(UTC)
        )
    finally:
        with app.state.session_factory() as db:
            db.execute(text("ALTER TABLE review_items_absent RENAME TO review_items"))
            db.commit()
    assert snapshot.scrape_error is False
    assert snapshot.review_items_open == {}
    assert "musicbuddy_review_items_open" in render_metrics(snapshot)
