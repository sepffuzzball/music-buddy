"""Job kind registry and priority constants (RATE-06, JOB-01..04)."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Any, cast

from sqlalchemy.orm import Session

from musicbuddy.core.config import Settings
from musicbuddy.db.music import Job

PRIORITY = {
    "manual": 0,
    "new_release": 10,
    "discovery": 20,
    "backfill": 30,
    "upgrade": 40,
}

DOWNLOAD_KINDS = frozenset({"download"})

_LIBRARY_KINDS = frozenset({"import", "download"})
_RESYNC_KINDS = frozenset({"artist_resync"})
_MONITOR_KINDS = frozenset(
    {
        "release_check",
        "discography_sync",
        "availability_check",
        "recycle_purge",
        "link_health",
    }
)
_LISTENING_KINDS = frozenset(
    {
        "plex_poll",
        "plex_accounts_sync",
        "plex_library_map",
        "listen_match",
    }
)
_RELAY_KINDS = frozenset({"relay_listens", "listen_import"})
_ARTIST_MATCH_KINDS = frozenset({"artist_match"})
_DISCOVERY_KINDS = frozenset({"discovery_refresh"})
_METADATA_KINDS = frozenset({"metadata_verify"})
_QUALITY_KINDS = frozenset({"quality_scan", "duplicate_scan"})


def handler_for(kind: str) -> Callable[[Session, Job, Settings], None]:
    """Return the handler for a job kind, importing its module lazily."""
    normalized = str(kind or "").strip().lower()
    if normalized in _LIBRARY_KINDS:
        module_name = "musicbuddy.jobs.library"
    elif normalized in _RESYNC_KINDS:
        module_name = "musicbuddy.jobs.resync"
    elif normalized in _MONITOR_KINDS:
        module_name = "musicbuddy.jobs.monitor"
    elif normalized in _LISTENING_KINDS:
        module_name = "musicbuddy.jobs.listening"
    elif normalized in _RELAY_KINDS:
        module_name = "musicbuddy.jobs.relay"
    elif normalized in _ARTIST_MATCH_KINDS:
        module_name = "musicbuddy.jobs.artist_match"
    elif normalized in _DISCOVERY_KINDS:
        module_name = "musicbuddy.jobs.discovery"
    elif normalized in _METADATA_KINDS:
        module_name = "musicbuddy.jobs.metadata"
    elif normalized in _QUALITY_KINDS:
        module_name = "musicbuddy.jobs.quality"
    else:
        raise ValueError(f"Unknown job kind: {kind!r}")
    module: Any = importlib.import_module(module_name)
    handler = getattr(module, "handle", None)
    if not callable(handler):
        raise ValueError(f"Job module {module_name!r} has no handle()")
    return cast(Callable[[Session, Job, Settings], None], handler)


__all__ = ["DOWNLOAD_KINDS", "PRIORITY", "handler_for"]
