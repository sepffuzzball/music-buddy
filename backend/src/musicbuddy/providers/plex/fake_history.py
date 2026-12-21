"""In-memory Plex history provider fake for tests and DEMO_MODE."""

from __future__ import annotations

from datetime import datetime
from typing import Any


class FakePlexHistoryProvider:
    """Deterministic fake matching ``PlexHistoryProvider``."""

    def __init__(
        self,
        *,
        history: list[dict[str, Any]] | None = None,
        accounts: list[dict[str, Any]] | None = None,
        home_users: list[dict[str, Any]] | None = None,
        owner: dict[str, Any] | None = None,
    ) -> None:
        self.history_items: list[dict[str, Any]] = [dict(item) for item in history or []]
        self.accounts: list[dict[str, Any]] = [dict(item) for item in accounts or []]
        self.users: list[dict[str, Any]] = [dict(item) for item in home_users or []]
        self.owner_info: dict[str, Any] | None = (
            dict(owner) if owner is not None else None
        )
        self.history_calls: list[datetime | None] = []

    def add_history(self, **fields: Any) -> dict[str, Any]:
        item = {
            "account_id": 1,
            "viewed_at": datetime.fromisoformat("2026-12-18T12:00:00+00:00"),
            "rating_key": "1",
            "title": "Track",
            "album": "Album",
            "artist": "Artist",
            "duration_ms": 200_000,
            "guids": [],
            "library_section_id": 1,
        }
        item.update(fields)
        if "history_key" not in fields:
            viewed_at = item.get("viewed_at")
            if isinstance(viewed_at, datetime):
                item["history_key"] = (
                    f"{item.get('rating_key')}:{int(viewed_at.timestamp())}"
                )
        self.history_items.append(item)
        return item

    def add_account(self, account_id: int, name: str) -> None:
        self.accounts.append({"id": int(account_id), "name": name})

    def add_home_user(
        self,
        plex_account_id: int,
        name: str,
        *,
        username: str = "",
        thumb: str | None = None,
    ) -> None:
        self.users.append(
            {
                "plex_account_id": int(plex_account_id),
                "name": name,
                "username": username,
                "thumb": thumb,
            }
        )

    def set_owner(
        self,
        plex_account_id: int | None,
        name: str = "",
        *,
        thumb: str | None = None,
    ) -> None:
        if plex_account_id is None:
            self.owner_info = None
            return
        self.owner_info = {
            "plex_account_id": int(plex_account_id),
            "name": name or str(plex_account_id),
            "thumb": thumb,
        }

    def history(self, since: datetime | None) -> list[dict[str, Any]]:
        self.history_calls.append(since)
        selected: list[dict[str, Any]] = []
        for item in self.history_items:
            viewed_at = item.get("viewed_at")
            if not isinstance(viewed_at, datetime):
                continue
            if since is not None and viewed_at <= since:
                continue
            selected.append(dict(item))
        selected.sort(key=lambda item: (item["viewed_at"], str(item.get("rating_key", ""))))
        return selected

    def system_accounts(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.accounts]

    def home_users(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.users]

    def owner(self) -> dict[str, Any] | None:
        return dict(self.owner_info) if self.owner_info is not None else None


__all__ = ["FakePlexHistoryProvider"]
