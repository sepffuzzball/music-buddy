"""PERF-01 benchmark: UI API endpoints on a 100,000-track seeded library."""

from __future__ import annotations

import calendar
import math
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

import psycopg
import pytest
from conftest import PUBLIC_BASE_URL, TEST_APP_KEY
from fastapi.testclient import TestClient
from seed import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    LONG_HISTORY_BENCH_DATABASE,
    LONG_HISTORY_LISTEN_SPAN_SECONDS,
    SeedResult,
    admin_database_url,
    create_bench_database,
    drop_bench_database,
    seed_bench,
)

from musicbuddy.core.config import Settings
from musicbuddy.main import create_app
from musicbuddy.providers.plex import FakePlexProvider

WARMUP_REQUESTS = 3
MEASURED_REQUESTS = 30
P95_BUDGET_MS = 350.0
# Stats cases with a non-UTC tz param use the PERF-01 requirement limit: the
# UTC-ordered expression index cannot serve local-time buckets, and rollup
# tables are the follow-up.
NON_UTC_STATS_BUDGET_MS = 500.0
BOTH_ROLES = ("admin", "member")
ADMIN_ONLY = ("admin",)


@dataclass(frozen=True)
class BenchContext:
    admin_client: TestClient
    member_client: TestClient
    seed: SeedResult


@dataclass(frozen=True)
class EndpointCase:
    label: str
    path: str
    roles: tuple[str, ...]


@dataclass(frozen=True)
class BenchmarkResult:
    label: str
    path: str
    role: str
    p50_ms: float
    p95_ms: float
    max_ms: float


@pytest.fixture(scope="session")
def bench() -> Iterator[BenchContext]:
    admin_url = admin_database_url()
    url = create_bench_database(admin_url)
    try:
        seed = seed_bench(url)
        settings = Settings(
            database_url=url,
            app_key=TEST_APP_KEY,
            public_base_url=PUBLIC_BASE_URL,
            bootstrap_username=ADMIN_USERNAME,
            bootstrap_password=ADMIN_PASSWORD,
            plex_admin_ids="111",
            plex_member_ids="222,333",
            version="9.9.9",
            demo_mode=False,
        )
        app = create_app(settings, plex_provider=FakePlexProvider())
        with TestClient(app) as admin_client, TestClient(app) as member_client:
            admin_client.cookies.set("mb_session", seed.admin_token)
            member_client.cookies.set("mb_session", seed.member_token)
            yield BenchContext(
                admin_client=admin_client,
                member_client=member_client,
                seed=seed,
            )
    finally:
        drop_bench_database(admin_url)


@pytest.fixture(scope="session")
def long_history_bench() -> Iterator[BenchContext]:
    admin_url = admin_database_url()
    url = create_bench_database(admin_url, LONG_HISTORY_BENCH_DATABASE)
    try:
        seed = seed_bench(
            url,
            listen_span_seconds=LONG_HISTORY_LISTEN_SPAN_SECONDS,
        )
        settings = Settings(
            database_url=url,
            app_key=TEST_APP_KEY,
            public_base_url=PUBLIC_BASE_URL,
            bootstrap_username=ADMIN_USERNAME,
            bootstrap_password=ADMIN_PASSWORD,
            plex_admin_ids="111",
            plex_member_ids="222,333",
            version="9.9.9",
            demo_mode=False,
        )
        app = create_app(settings, plex_provider=FakePlexProvider())
        with TestClient(app) as admin_client, TestClient(app) as member_client:
            admin_client.cookies.set("mb_session", seed.admin_token)
            member_client.cookies.set("mb_session", seed.member_token)
            yield BenchContext(
                admin_client=admin_client,
                member_client=member_client,
                seed=seed,
            )
    finally:
        drop_bench_database(admin_url, LONG_HISTORY_BENCH_DATABASE)


def _month_bounds() -> tuple[str, str]:
    today = date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    return (
        date(today.year, today.month, 1).isoformat(),
        date(today.year, today.month, last_day).isoformat(),
    )


def _endpoint_cases() -> list[EndpointCase]:
    month_start, month_end = _month_bounds()
    cases = [
        EndpointCase("GET /api/now-playing (home now-playing)", "/api/now-playing", BOTH_ROLES),
        EndpointCase(
            "GET /api/library (home recent adds, library first page sorted)",
            "/api/library?offset=0&limit=100",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/library (library later page)",
            "/api/library?offset=5000&limit=100",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/library?q=Artist 0123 (library search)",
            "/api/library?q=Artist%200123&offset=0&limit=100",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/library?q=Album 00042 (filtered/album detail lookup)",
            "/api/library?q=Album%2000042&offset=0&limit=100",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/wanted",
            "/api/wanted?offset=0&limit=100",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/review?kind=drift (review list)",
            "/api/review?kind=drift&status=open&limit=50",
            ADMIN_ONLY,
        ),
        EndpointCase(
            "GET /api/review?kind=duplicate (review list)",
            "/api/review?kind=duplicate&status=open&limit=50",
            ADMIN_ONLY,
        ),
        EndpointCase("GET /api/review/counts (review counts)", "/api/review/counts", ADMIN_ONLY),
        EndpointCase(
            "GET /api/jobs (home queue, downloads queue/history/failed, jobs list)",
            "/api/jobs",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/calendar (calendar month)",
            f"/api/calendar?start={month_start}&end={month_end}",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/listens/recent?scope=household (recent listens)",
            "/api/listens/recent?scope=household&limit=50",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/discover?scope=me (discover me)",
            "/api/discover?scope=me",
            BOTH_ROLES,
        ),
        EndpointCase(
            "GET /api/discover?scope=household (discover household)",
            "/api/discover?scope=household",
            BOTH_ROLES,
        ),
        EndpointCase("GET /api/settings", "/api/settings", ADMIN_ONLY),
        EndpointCase("GET /api/users", "/api/users", ADMIN_ONLY),
    ]
    for role in BOTH_ROLES:
        for scope in ("me", "household"):
            for range_ in ("week", "month", "year", "all"):
                cases.append(
                    EndpointCase(
                        f"GET /api/stats?scope={scope}&range={range_}",
                        f"/api/stats?scope={scope}&range={range_}",
                        (role,),
                    )
                )
        for range_ in ("year", "all"):
            cases.append(
                EndpointCase(
                    f"GET /api/stats?scope=household&range={range_}"
                    "&tz=America/New_York",
                    f"/api/stats?scope=household&range={range_}"
                    "&tz=America/New_York",
                    (role,),
                )
            )
    return cases


def _p95_budget_ms(path: str) -> float:
    if "/api/stats" in path and "tz=" in path and "tz=UTC" not in path:
        return NON_UTC_STATS_BUDGET_MS
    return P95_BUDGET_MS


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    index = math.ceil(percentile / 100.0 * len(ordered)) - 1
    index = max(0, min(len(ordered) - 1, index))
    return ordered[index]


def _benchmark_case(
    client: TestClient,
    path: str,
    label: str,
    role: str,
) -> BenchmarkResult:
    for _ in range(WARMUP_REQUESTS):
        response = client.get(path)
        assert response.status_code == 200, (
            f"{label} [{role}] warmup returned {response.status_code}: {response.text[:300]}"
        )
    timings_ms: list[float] = []
    for _ in range(MEASURED_REQUESTS):
        started = time.perf_counter()
        response = client.get(path)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert response.status_code == 200, (
            f"{label} [{role}] returned {response.status_code}: {response.text[:300]}"
        )
        timings_ms.append(elapsed_ms)
    return BenchmarkResult(
        label=label,
        path=path,
        role=role,
        p50_ms=_percentile(timings_ms, 50.0),
        p95_ms=_percentile(timings_ms, 95.0),
        max_ms=max(timings_ms),
    )


@pytest.mark.perf
def test_ui_api_endpoints_p95_under_500ms(bench: BenchContext) -> None:
    clients = {
        "admin": bench.admin_client,
        "member": bench.member_client,
    }
    results: list[BenchmarkResult] = []
    for case in _endpoint_cases():
        for role in case.roles:
            results.append(
                _benchmark_case(clients[role], case.path, case.label, role)
            )

    print(f"\nSeeded {len(results)} benchmark cases in {bench.seed.elapsed_seconds:.1f}s")
    print(
        f"{'Endpoint':<74} {'Role':<7} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}"
    )
    for result in results:
        print(
            f"{result.label:<74} {result.role:<7} "
            f"{result.p50_ms:8.1f} {result.p95_ms:8.1f} {result.max_ms:8.1f}"
        )

    misses = [
        (result, _p95_budget_ms(result.path))
        for result in results
        if result.p95_ms >= _p95_budget_ms(result.path)
    ]
    assert not misses, "; ".join(
        f"{result.label} [{result.role}] p95={result.p95_ms:.1f}ms "
        f"over {budget:.0f}ms budget"
        for result, budget in misses
    )


@pytest.mark.perf
def test_long_history_timezone_stats_p95_under_500ms(
    long_history_bench: BenchContext,
) -> None:
    path = "/api/stats?scope=household&range=all&tz=America/New_York"
    label = (
        "GET /api/stats?scope=household&range=all&tz=America/New_York"
        " (2005-2026 history)"
    )
    result = _benchmark_case(
        long_history_bench.admin_client, path, label, "admin"
    )
    print(
        f"\nSeeded long-history benchmark in"
        f" {long_history_bench.seed.elapsed_seconds:.1f}s"
    )
    print(
        f"{'Endpoint':<74} {'Role':<7} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}"
    )
    print(
        f"{result.label:<74} {result.role:<7} "
        f"{result.p50_ms:8.1f} {result.p95_ms:8.1f} {result.max_ms:8.1f}"
    )
    budget = _p95_budget_ms(path)
    assert result.p95_ms < budget, (
        f"{result.label} p95={result.p95_ms:.1f}ms over {budget:.0f}ms budget"
    )


@pytest.mark.perf
def test_plex_rating_key_lookups_use_expression_indexes(bench: BenchContext) -> None:
    with psycopg.connect(bench.seed.database_url) as conn:
        exact_plan = conn.execute(
            "EXPLAIN SELECT id FROM tracks "
            "WHERE (extra ->> 'plex_rating_key') = %s",
            ("rk-12345",),
        ).fetchall()
        alias_plan = conn.execute(
            "EXPLAIN SELECT id FROM tracks "
            "WHERE (extra -> 'plex_rating_key_aliases') "
            "@> %s::jsonb",
            ('["rk-alias-12345"]',),
        ).fetchall()

    exact_text = "\n".join(str(row[0]) for row in exact_plan)
    alias_text = "\n".join(str(row[0]) for row in alias_plan)
    assert "ix_tracks_plex_rating_key" in exact_text
    assert "ix_tracks_plex_rating_key_aliases" in alias_text
