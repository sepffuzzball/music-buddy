"""FastAPI application factory, health checks, metrics and static serving."""

from __future__ import annotations

import asyncio
import hmac
import logging
import resource
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from musicbuddy.api import (
    accounts,
    admin,
    artists,
    avatars,
    discover,
    ingest,
    library,
    monitor,
    relay,
    review,
    stats,
    tidal,
)
from musicbuddy.api.auth import DemoState, router
from musicbuddy.api.avatars import AvatarFetcher
from musicbuddy.core.config import Settings, load_settings
from musicbuddy.core.metrics import MetricsCache, render_metrics
from musicbuddy.db.session import (
    check_ready,
    create_engine_from_url,
    create_readiness_engine_from_url,
    make_session_factory,
    run_migrations,
    seed_bootstrap_admin,
)
from musicbuddy.providers.plex import (
    FakePlexImageProvider,
    FakePlexProvider,
    PlexImageProvider,
    PlexProvider,
    image_provider_for,
)

READINESS_CHECK_TIMEOUT_SECONDS = 3.0
READYZ_WARNING_INTERVAL_SECONDS = 60.0
_READINESS_EXECUTOR: ThreadPoolExecutor | None = None
_READINESS_EXECUTOR_LOCK = threading.Lock()
_READYZ_WARNING_TIMES: dict[str, float] = {}
_READYZ_WARNING_LOCK = threading.Lock()

logger = logging.getLogger(__name__)


def _warn_readyz_once(key: str, message: str) -> None:
    now = time.monotonic()
    with _READYZ_WARNING_LOCK:
        last = _READYZ_WARNING_TIMES.get(key)
        if last is not None and now - last < READYZ_WARNING_INTERVAL_SECONDS:
            return
        _READYZ_WARNING_TIMES[key] = now
    logger.warning(message)


def _readiness_executor() -> ThreadPoolExecutor:
    global _READINESS_EXECUTOR
    if _READINESS_EXECUTOR is None:
        with _READINESS_EXECUTOR_LOCK:
            if _READINESS_EXECUTOR is None:
                _READINESS_EXECUTOR = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="musicbuddy-readyz"
                )
    return _READINESS_EXECUTOR


def _static_root(settings: Settings) -> Path:
    root = Path(settings.static_dir).expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    return root.resolve()


def _is_canonical_path(raw_path: str) -> bool:
    if not raw_path.startswith("/"):
        return False
    lowered = raw_path.lower()
    if (
        "//" in raw_path
        or "\\" in raw_path
        or "/./" in raw_path
        or "/../" in raw_path
        or raw_path.endswith("/.")
        or raw_path.endswith("/..")
        or "%2f" in lowered
        or "%5c" in lowered
        or "%2e" in lowered
        or "%00" in lowered
    ):
        return False
    decoded = unquote(raw_path)
    if "\\" in decoded or "//" in decoded or "/./" in decoded or "/../" in decoded:
        return False
    if decoded.endswith("/.") or decoded.endswith("/.."):
        return False
    return True


def create_app(
    settings: Settings | None = None,
    *,
    plex_provider: PlexProvider | None = None,
    plex_image_provider: PlexImageProvider | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    started_at = time.time()

    if settings.demo_mode:
        engine = None
        readiness_engine = None
        session_factory = None
        demo_state: DemoState | None = DemoState()
        provider: PlexProvider = plex_provider or FakePlexProvider()
        image_provider: PlexImageProvider | None = (
            plex_image_provider or FakePlexImageProvider()
        )
    else:
        engine = create_engine_from_url(settings.database_url)
        readiness_engine = create_readiness_engine_from_url(settings.database_url)
        session_factory = make_session_factory(engine)
        run_migrations(settings.database_url)
        seed_bootstrap_admin(session_factory, settings)
        demo_state = None
        provider = plex_provider or _default_provider()
        image_provider = plex_image_provider or image_provider_for(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if engine is not None:
                engine.dispose()
            if readiness_engine is not None:
                readiness_engine.dispose()

    app = FastAPI(
        title="MusicBuddy",
        version=settings.version,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.readiness_engine = readiness_engine
    app.state.session_factory = session_factory
    app.state.demo_state = demo_state
    app.state.plex_provider = provider
    app.state.plex_image_provider = image_provider
    app.state.avatar_fetcher = AvatarFetcher()
    app.state.started_at = started_at
    app.state.static_root = _static_root(settings)

    @app.middleware("http")
    async def canonical_paths(request: Request, call_next: Any) -> Any:
        raw = request.scope.get("raw_path")
        if isinstance(raw, bytes):
            raw_text = raw.decode("latin-1")
        else:
            raw_text = request.url.path
        if not _is_canonical_path(raw_text):
            return JSONResponse({"detail": "Non-canonical path"}, status_code=400)
        return await call_next(request)

    app.include_router(router)
    app.include_router(avatars.router)
    app.include_router(monitor.router)
    app.include_router(admin.router)
    app.include_router(library.router)
    app.include_router(artists.router)
    app.include_router(tidal.router)
    app.include_router(ingest.router)
    app.include_router(accounts.router)
    app.include_router(stats.router)
    app.include_router(relay.router)
    app.include_router(discover.router)
    app.include_router(review.router)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request) -> JSONResponse:
        current: Settings = request.app.state.settings
        if current.demo_mode:
            return JSONResponse({"status": "ready", "database": True, "migrations": True})
        current_engine = request.app.state.readiness_engine
        if current_engine is None:
            return JSONResponse(
                {"status": "not ready", "database": False, "migrations": False},
                status_code=503,
            )
        loop = asyncio.get_running_loop()
        try:
            database_ok, migrations_ok = await asyncio.wait_for(
                loop.run_in_executor(
                    _readiness_executor(), check_ready, current_engine
                ),
                timeout=READINESS_CHECK_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            _warn_readyz_once("timeout", "readiness check timed out")
            database_ok, migrations_ok = False, False
        except Exception as exc:
            _warn_readyz_once(
                "error",
                f"readiness check failed: {type(exc).__name__}",
            )
            database_ok, migrations_ok = False, False
        if database_ok and migrations_ok:
            return JSONResponse({"status": "ready", "database": True, "migrations": True})
        return JSONResponse(
            {"status": "not ready", "database": database_ok, "migrations": migrations_ok},
            status_code=503,
        )

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request) -> Response:
        current: Settings = request.app.state.settings
        if current.metrics_token:
            provided = request.headers.get("authorization", "")
            expected = f"Bearer {current.metrics_token}"
            if not hmac.compare_digest(
                provided.encode("utf-8"), expected.encode("utf-8")
            ):
                return JSONResponse(
                    {"detail": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        now = time.time()
        usage = resource.getrusage(resource.RUSAGE_SELF)
        resident_bytes = usage.ru_maxrss * 1024
        version_label = current.version.replace("\\", "\\\\").replace('"', '\\"')
        lines = [
            "# HELP musicbuddy_build_info Build information.",
            "# TYPE musicbuddy_build_info gauge",
            f'musicbuddy_build_info{{version="{version_label}"}} 1',
            "# HELP process_start_time_seconds Start time of the process since unix epoch.",
            "# TYPE process_start_time_seconds gauge",
            f"process_start_time_seconds {started_at:.3f}",
            "# HELP process_uptime_seconds Process uptime in seconds.",
            "# TYPE process_uptime_seconds gauge",
            f"process_uptime_seconds {max(0.0, now - started_at):.3f}",
            "# HELP process_cpu_seconds_total Total user and system CPU time.",
            "# TYPE process_cpu_seconds_total counter",
            f"process_cpu_seconds_total {usage.ru_utime + usage.ru_stime:.3f}",
            "# HELP process_resident_memory_bytes Resident memory size in bytes.",
            "# TYPE process_resident_memory_bytes gauge",
            f"process_resident_memory_bytes {resident_bytes}",
        ]
        cache: MetricsCache | None = getattr(request.app.state, "metrics_cache", None)
        if cache is None:
            cache = MetricsCache()
            request.app.state.metrics_cache = cache
        snapshot = cache.get(request.app.state.engine, current, now)
        lines.append(render_metrics(snapshot).rstrip("\n"))
        lines.append("")
        return PlainTextResponse(
            "\n".join(lines),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_static(full_path: str) -> FileResponse:
        if (
            full_path == "api"
            or full_path.startswith("api/")
            or full_path == "calendar.ics"
            or full_path == "1"
            or full_path.startswith("1/")
            or full_path == "hooks"
            or full_path.startswith("hooks/")
            or full_path == "auth/lastfm/callback"
        ):
            raise HTTPException(status_code=404, detail="Not found")
        root: Path = app.state.static_root
        candidate = (root / full_path).resolve() if full_path else root
        if not candidate.is_relative_to(root):
            raise HTTPException(status_code=404, detail="Not found")
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        index = (root / "index.html").resolve()
        if index.is_relative_to(root) and index.is_file():
            return FileResponse(index, media_type="text/html")
        raise HTTPException(status_code=404, detail="Not found")

    return app


def _default_provider() -> PlexProvider:
    from musicbuddy.providers.plex import PlexHttpProvider

    return PlexHttpProvider()


def __getattr__(name: str) -> Any:
    if name == "app":
        value = create_app()
        globals()["app"] = value
        return value
    raise AttributeError(name)
