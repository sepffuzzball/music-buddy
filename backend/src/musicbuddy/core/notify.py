"""In-app notifications with an outbox and best-effort Apprise delivery (CAL-06)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from musicbuddy.core.config import load_settings
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings, resolve_apprise_urls
from musicbuddy.db.music import Notification

KINDS = frozenset(
    {
        "new_release",
        "downloaded",
        "download_failed",
        "provider_paused",
        "link_failed",
        "tidal_unlinked",
        "plex_account_zero",
    }
)

Sender = Callable[[str, str, str], object]

MAX_DELIVERY_ATTEMPTS = 10
_BACKOFF_BASE_SECONDS = 60
_BACKOFF_MAX_SECONDS = 6 * 60 * 60
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")


class InvalidDestination(Exception):
    """Raised when an Apprise destination URL cannot be added to its client."""


def _apprise_send(url: str, title: str, body: str) -> bool:
    import apprise

    client = apprise.Apprise()
    if not client.add(url):
        raise InvalidDestination(url)
    return bool(client.notify(body=body, title=title))


def _sanitize_error(message: str, urls: list[str]) -> str:
    cleaned = message
    for url in sorted(urls, key=len, reverse=True):
        if url:
            cleaned = cleaned.replace(url, "[url]")
    cleaned = _URL_RE.sub("[url]", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:200] if cleaned else "delivery failed"


def _destination_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _load_deliveries(notification: Notification) -> dict[str, dict[str, Any]]:
    deliveries: dict[str, dict[str, Any]] = {}
    raw = notification.deliveries
    if not isinstance(raw, dict):
        return deliveries
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        raw_attempts = value.get("attempts")
        attempts = int(raw_attempts) if isinstance(raw_attempts, int) else 0
        deliveries[key] = {"ok": bool(value.get("ok")), "attempts": attempts}
    return deliveries


def _record_failure(notification: Notification, error: str, now: datetime) -> None:
    attempts = int(notification.attempts or 0) + 1
    notification.attempts = attempts
    if attempts >= MAX_DELIVERY_ATTEMPTS:
        notification.state = "failed"
        notification.next_attempt_at = None
        notification.last_error = "gave up"
        return
    delay = min(_BACKOFF_BASE_SECONDS * (2**attempts), _BACKOFF_MAX_SECONDS)
    notification.next_attempt_at = now + timedelta(seconds=delay)
    notification.last_error = error[:200]


def notify(
    db: Session,
    *,
    kind: str,
    title: str,
    body: str,
    user_id: int | None = None,
    settings: AppSettings | None = None,
    dedupe_key: str | None = None,
    sender: Sender | None = None,
) -> Notification | None:
    """Insert a notification into the outbox. Never sends inline."""
    del settings, sender
    statement = pg_insert(Notification).values(
        user_id=user_id,
        kind=kind,
        title=title,
        body=body,
        dedupe_key=dedupe_key,
    )
    if dedupe_key is not None:
        statement = statement.on_conflict_do_nothing(
            index_elements=[Notification.dedupe_key]
        )
    notification_id = db.execute(statement.returning(Notification.id)).scalar_one_or_none()
    if notification_id is None:
        return None
    return db.get(Notification, int(notification_id))


def deliver_pending(
    db: Session,
    *,
    sender: Sender | None = None,
    limit: int = 50,
    app_key: str | None = None,
) -> int:
    """Deliver due outbox rows to each destination independently."""
    now = utcnow()
    rows = db.scalars(
        select(Notification)
        .where(
            Notification.state.not_in(("failed", "skipped", "delivered")),
            Notification.delivered_at.is_(None),
            or_(
                Notification.next_attempt_at.is_(None),
                Notification.next_attempt_at <= now,
            ),
        )
        .order_by(Notification.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    if not rows:
        return 0

    key = app_key
    if key is None:
        try:
            key = load_settings().app_key
        except Exception:
            key = None
    configuration_error = False
    try:
        urls = resolve_apprise_urls(db, key)
    except ValueError:
        configuration_error = True
        urls = []

    deliver = sender or _apprise_send
    for notification in rows:
        if configuration_error:
            _record_failure(notification, "configuration error", now)
            continue
        if not urls:
            notification.state = "skipped"
            notification.next_attempt_at = None
            notification.last_error = None
            continue

        deliveries = _load_deliveries(notification)
        last_error: str | None = None
        for url in urls:
            destination_key = _destination_key(url)
            entry = deliveries.get(destination_key, {"ok": False, "attempts": 0})
            if entry["ok"] or int(entry["attempts"]) >= MAX_DELIVERY_ATTEMPTS:
                continue
            attempts = int(entry["attempts"]) + 1
            try:
                result = deliver(url, notification.title, notification.body)
            except InvalidDestination:
                deliveries[destination_key] = {
                    "ok": False,
                    "attempts": MAX_DELIVERY_ATTEMPTS,
                }
                last_error = "invalid destination"
                continue
            except Exception as exc:
                deliveries[destination_key] = {"ok": False, "attempts": attempts}
                last_error = _sanitize_error(str(exc) or "delivery failed", urls)
                continue
            if result is True:
                deliveries[destination_key] = {"ok": True, "attempts": attempts}
            else:
                deliveries[destination_key] = {"ok": False, "attempts": attempts}
                last_error = "delivery failed"
        notification.deliveries = deliveries

        if urls and all(deliveries.get(_destination_key(url), {}).get("ok") for url in urls):
            notification.state = "delivered"
            notification.delivered_at = now
            notification.next_attempt_at = None
            notification.last_error = None
        else:
            if last_error is None:
                last_error = notification.last_error or "delivery failed"
            _record_failure(notification, last_error, now)
    db.commit()
    return len(rows)


__all__ = ["InvalidDestination", "KINDS", "Sender", "deliver_pending", "notify"]
