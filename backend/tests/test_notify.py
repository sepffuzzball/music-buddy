"""Tests for notification outbox persistence and delivery (CAL-06)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace

import pytest
from conftest import TEST_APP_KEY
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core import notify as notify_module
from musicbuddy.core import settings_store
from musicbuddy.core.notify import (
    KINDS,
    MAX_DELIVERY_ATTEMPTS,
    InvalidDestination,
    deliver_pending,
    notify,
)
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.db.music import AppSetting, Notification
from musicbuddy.db.session import create_engine_from_url, make_session_factory


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def _key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def test_notify_stores_row_and_never_sends_inline(db: Session) -> None:
    seen: list[tuple[str, str, str]] = []
    settings = AppSettings(apprise_urls=["ntfy://user:secret@host/topic"])
    notification = notify(
        db,
        kind="new_release",
        title="New release: Artist - Album",
        body="Album expected 2026-06-01",
        user_id=None,
        settings=settings,
        sender=lambda url, title, body: seen.append((url, title, body)),
    )
    assert notification is not None
    assert notification.id is not None
    assert notification.kind == "new_release"
    assert notification.delivered_at is None
    assert notification.state == "pending"
    assert notification.deliveries == {}
    assert "secret" not in notification.title
    assert "secret" not in notification.body
    assert seen == []
    db.commit()
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.kind == "new_release"
    assert stored.title == "New release: Artist - Album"
    assert stored.state == "pending"
    assert stored.deliveries == {}


def test_notify_dedupe_key_inserts_once(db: Session) -> None:
    first = notify(
        db,
        kind="new_release",
        title="First",
        body="Body",
        dedupe_key="release:1:2",
    )
    duplicate = notify(
        db,
        kind="new_release",
        title="Second",
        body="Body",
        dedupe_key="release:1:2",
    )
    assert first is not None
    assert first.id is not None
    assert duplicate is None
    db.commit()
    count = db.scalar(
        select(func.count(Notification.id)).where(
            Notification.dedupe_key == "release:1:2"
        )
    )
    assert count == 1

    # Rows without a dedupe key are never considered duplicates.
    assert notify(db, kind="downloaded", title="A", body="B") is not None
    assert notify(db, kind="downloaded", title="A", body="B") is not None
    db.commit()


def test_notify_kinds_and_no_urls_do_not_send(db: Session) -> None:
    assert KINDS == {
        "new_release",
        "downloaded",
        "download_failed",
        "provider_paused",
        "link_failed",
        "tidal_unlinked",
        "plex_account_zero",
    }
    calls: list[tuple[str, str, str]] = []
    notification = notify(
        db,
        kind="downloaded",
        title="Downloaded",
        body="Artist - Album",
        settings=AppSettings(),
        sender=lambda url, title, body: calls.append((url, title, body)),
    )
    assert notification is not None
    assert calls == []


def test_deliver_pending_sends_to_decrypted_urls_and_marks_delivered(db: Session) -> None:
    raw_urls = ["ntfy://user:secret@host/topic", "discord://webhook/token-secret"]
    settings_store.update(db, {"apprise_urls": raw_urls}, app_key=TEST_APP_KEY)
    notify(db, kind="new_release", title="One", body="Body one")
    notify(db, kind="new_release", title="Two", body="Body two")
    db.commit()

    seen: list[tuple[str, str, str]] = []

    def recording_sender(url: str, title: str, body: str) -> bool:
        seen.append((url, title, body))
        return True

    count = deliver_pending(
        db,
        sender=recording_sender,
        app_key=TEST_APP_KEY,
    )
    assert count == 2
    assert seen == [
        (raw_urls[0], "One", "Body one"),
        (raw_urls[1], "One", "Body one"),
        (raw_urls[0], "Two", "Body two"),
        (raw_urls[1], "Two", "Body two"),
    ]
    rows = db.scalars(select(Notification).order_by(Notification.id)).all()
    assert len(rows) == 2
    for row in rows:
        assert row.state == "delivered"
        assert row.delivered_at is not None
        assert row.next_attempt_at is None
        assert row.deliveries == {
            _key(raw_urls[0]): {"ok": True, "attempts": 1},
            _key(raw_urls[1]): {"ok": True, "attempts": 1},
        }

    assert deliver_pending(db, sender=recording_sender, app_key=TEST_APP_KEY) == 0
    assert len(seen) == 4


def test_deliver_pending_schedules_retry_on_sender_failure_without_leaking_urls(
    db: Session,
) -> None:
    url = "https://apprise.test/notify?token=secret-token"
    settings_store.update(db, {"apprise_urls": [url]}, app_key=TEST_APP_KEY)
    notification = notify(
        db,
        kind="download_failed",
        title="Download failed",
        body="Artist - Album",
    )
    assert notification is not None
    db.commit()

    def failing_sender(url_arg: str, title: str, body: str) -> bool:
        raise RuntimeError(f"Apprise failed for {url_arg}")

    before = utcnow()
    count = deliver_pending(db, sender=failing_sender, app_key=TEST_APP_KEY)
    assert count == 1
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.state == "pending"
    assert stored.delivered_at is None
    assert stored.attempts == 1
    assert stored.next_attempt_at is not None
    assert stored.next_attempt_at > before
    assert stored.next_attempt_at <= utcnow() + timedelta(hours=6)
    assert stored.last_error is not None
    assert "https://" not in stored.last_error
    assert "secret-token" not in stored.last_error
    assert len(stored.last_error) <= 200
    assert stored.deliveries == {_key(url): {"ok": False, "attempts": 1}}

    # The retry is scheduled for the future, so an immediate pass skips it.
    assert deliver_pending(db, sender=lambda url, title, body: True, app_key=TEST_APP_KEY) == 0


def test_deliver_pending_false_result_is_not_delivered(db: Session) -> None:
    settings_store.update(
        db, {"apprise_urls": ["ntfy://host/topic"]}, app_key=TEST_APP_KEY
    )
    notification = notify(db, kind="downloaded", title="Done", body="Album")
    assert notification is not None
    db.commit()

    count = deliver_pending(
        db, sender=lambda url, title, body: False, app_key=TEST_APP_KEY
    )
    assert count == 1
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.state == "pending"
    assert stored.delivered_at is None
    assert stored.attempts == 1
    assert stored.last_error is not None
    assert stored.next_attempt_at is not None
    assert stored.deliveries == {
        _key("ntfy://host/topic"): {"ok": False, "attempts": 1}
    }


def test_deliver_pending_retries_only_unsuccessful_destinations(db: Session) -> None:
    urls = ["ntfy://host/first", "ntfy://host/second"]
    settings_store.update(db, {"apprise_urls": urls}, app_key=TEST_APP_KEY)
    notification = notify(db, kind="downloaded", title="Done", body="Album")
    assert notification is not None
    db.commit()

    seen: list[str] = []

    def sender(url: str, title: str, body: str) -> bool:
        seen.append(url)
        return url == urls[0]

    count = deliver_pending(db, sender=sender, app_key=TEST_APP_KEY)
    assert count == 1
    assert seen == urls
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.state == "pending"
    assert stored.delivered_at is None
    assert stored.attempts == 1
    assert stored.deliveries == {
        _key(urls[0]): {"ok": True, "attempts": 1},
        _key(urls[1]): {"ok": False, "attempts": 1},
    }

    stored.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    seen.clear()
    assert deliver_pending(
        db, sender=lambda url, title, body: seen.append(url) or True, app_key=TEST_APP_KEY
    ) == 1
    # The already-successful destination is never sent to again.
    assert seen == [urls[1]]
    delivered = db.get(Notification, notification.id)
    assert delivered is not None
    assert delivered.state == "delivered"
    assert delivered.delivered_at is not None
    assert delivered.deliveries == {
        _key(urls[0]): {"ok": True, "attempts": 1},
        _key(urls[1]): {"ok": True, "attempts": 2},
    }


def test_deliver_pending_invalid_destination_is_recorded_without_retry(db: Session) -> None:
    url = "invalid://host/topic"
    settings_store.update(db, {"apprise_urls": [url]}, app_key=TEST_APP_KEY)
    notification = notify(db, kind="downloaded", title="Done", body="Album")
    assert notification is not None
    db.commit()

    def invalid_sender(url_arg: str, title: str, body: str) -> bool:
        raise InvalidDestination(url_arg)

    assert deliver_pending(db, sender=invalid_sender, app_key=TEST_APP_KEY) == 1
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.state == "pending"
    assert stored.attempts == 1
    assert stored.last_error == "invalid destination"
    assert stored.deliveries == {
        _key(url): {"ok": False, "attempts": MAX_DELIVERY_ATTEMPTS}
    }

    stored.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    seen: list[str] = []
    assert deliver_pending(
        db, sender=lambda url, title, body: seen.append(url) or True, app_key=TEST_APP_KEY
    ) == 1
    assert seen == []
    skipped_retry = db.get(Notification, notification.id)
    assert skipped_retry is not None
    assert skipped_retry.attempts == 2
    assert skipped_retry.last_error == "invalid destination"


def test_deliver_pending_gives_up_after_ten_attempts(db: Session) -> None:
    settings_store.update(
        db, {"apprise_urls": ["ntfy://host/topic"]}, app_key=TEST_APP_KEY
    )
    notification = notify(db, kind="downloaded", title="Done", body="Album")
    assert notification is not None
    db.commit()
    row = db.get(Notification, notification.id)
    assert row is not None
    row.attempts = 9
    db.commit()

    count = deliver_pending(
        db, sender=lambda url, title, body: False, app_key=TEST_APP_KEY
    )
    assert count == 1
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.attempts == 10
    assert stored.state == "failed"
    assert stored.delivered_at is None
    assert stored.next_attempt_at is None
    assert stored.last_error == "gave up"
    assert deliver_pending(db, sender=lambda url, title, body: True, app_key=TEST_APP_KEY) == 0


def test_deliver_pending_configuration_error_is_not_delivered(db: Session) -> None:
    db.add(AppSetting(key="apprise_urls", value="not-an-encrypted-token"))
    notification = notify(db, kind="link_failed", title="Plex", body="Down")
    assert notification is not None
    db.commit()
    calls: list[str] = []

    def sender(url: str, title: str, body: str) -> bool:
        calls.append(url)
        return True

    count = deliver_pending(db, sender=sender, app_key=TEST_APP_KEY)
    assert count == 1
    assert calls == []
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.state == "pending"
    assert stored.delivered_at is None
    assert stored.last_error == "configuration error"
    assert stored.attempts == 1
    assert stored.next_attempt_at is not None
    assert deliver_pending(db, sender=sender, app_key=TEST_APP_KEY) == 0


def test_deliver_pending_no_urls_marks_skipped_without_sending(db: Session) -> None:
    notification = notify(db, kind="link_failed", title="Plex", body="Down")
    assert notification is not None
    db.commit()
    seen: list[str] = []
    count = deliver_pending(
        db,
        sender=lambda url, title, body: seen.append(url) or True,
        app_key=TEST_APP_KEY,
    )
    assert count == 1
    assert seen == []
    stored = db.get(Notification, notification.id)
    assert stored is not None
    assert stored.state == "skipped"
    assert stored.delivered_at is None
    assert stored.next_attempt_at is None
    assert deliver_pending(
        db, sender=lambda url, title, body: seen.append(url) or True, app_key=TEST_APP_KEY
    ) == 0


def test_deliver_pending_loads_app_key_from_environment_settings(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_urls = ["ntfy://host/topic"]
    settings_store.update(db, {"apprise_urls": raw_urls}, app_key=TEST_APP_KEY)
    notify(db, kind="downloaded", title="Done", body="Album")
    db.commit()
    monkeypatch.setattr(
        notify_module,
        "load_settings",
        lambda: SimpleNamespace(app_key=TEST_APP_KEY),
    )
    seen: list[str] = []

    def sender(url: str, title: str, body: str) -> bool:
        seen.append(url)
        return True

    assert deliver_pending(db, sender=sender) == 1
    assert seen == raw_urls
