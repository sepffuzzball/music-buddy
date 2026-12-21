"""Plex play-history and account providers through python-plexapi (INT-08, INT-10, USR-01)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from musicbuddy.core.config import Settings
from musicbuddy.providers.plex import PlexProviderError


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.astimezone(UTC)
    return value.astimezone(UTC)


def _cast_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _thumb(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


@runtime_checkable
class PlexHistoryProvider(Protocol):
    def history(self, since: datetime | None) -> list[dict[str, Any]]: ...

    def system_accounts(self) -> list[dict[str, Any]]: ...

    def home_users(self) -> list[dict[str, Any]]: ...

    def owner(self) -> dict[str, Any] | None: ...


def _account_display_name(account: Any, fallback_id: int | None) -> str:
    return (
        _text(
            getattr(account, "title", None)
            or getattr(account, "username", None)
            or getattr(account, "email", None)
        ).strip()
        or (str(fallback_id) if fallback_id is not None else "Owner")
    )


def _user_has_server_access(user: Any, machine_identifier: str) -> bool:
    if not machine_identifier:
        return False
    servers = getattr(user, "servers", None)
    if callable(servers):
        try:
            servers = servers()
        except Exception:
            return False
    for share in servers or []:
        share_machine = (
            getattr(share, "machineIdentifier", None)
            or getattr(share, "clientIdentifier", None)
        )
        if _text(share_machine).strip() != machine_identifier:
            continue
        if bool(getattr(share, "pending", False)):
            continue
        return True
    return False


class PlexApiHistoryProvider:
    """Plex history, system accounts and home users for one configured server."""

    def __init__(
        self,
        *,
        url: str,
        token: str,
        section: str = "",
        timeout: float = 30.0,
    ) -> None:
        self._url = url
        self._token = token
        self._section = section.strip()
        self._timeout = timeout
        self._server: Any | None = None

    def _get_server(self) -> Any:
        if self._server is None:
            from plexapi.server import PlexServer

            server_factory: Any = PlexServer
            try:
                self._server = server_factory(
                    self._url, self._token, timeout=self._timeout
                )
            except Exception:
                raise PlexProviderError("Unable to connect to Plex server") from None
        return self._server

    def history(self, since: datetime | None) -> list[dict[str, Any]]:
        server = self._get_server()
        kwargs: dict[str, Any] = {}
        if since is not None:
            kwargs["mindate"] = since
        if self._section:
            kwargs["librarySectionID"] = self._section
        try:
            items = server.history(**kwargs)
        except PlexProviderError:
            raise
        except Exception:
            raise PlexProviderError("Plex history request failed") from None

        machine_identifier = _text(getattr(server, "machineIdentifier", None)).strip()
        entries: list[dict[str, Any]] = []
        for item in items or []:
            if str(getattr(item, "type", "") or "").casefold() != "track":
                continue
            raw_viewed_at = getattr(item, "viewedAt", None)
            if not isinstance(raw_viewed_at, datetime):
                continue
            guids: list[str] = []
            for guid in getattr(item, "guids", None) or []:
                value = getattr(guid, "id", None)
                if value is None and isinstance(guid, str):
                    value = guid
                text = _text(value).strip()
                if text and text not in guids:
                    guids.append(text)
            rating_key = getattr(item, "ratingKey", None)
            account_id = _cast_int(getattr(item, "accountID", None))
            history_key = _text(getattr(item, "historyKey", None)).strip()
            entry: dict[str, Any] = {
                "account_id": account_id if account_id is not None else 0,
                "viewed_at": _as_utc(raw_viewed_at),
                "rating_key": _text(rating_key),
                "history_key": history_key,
                "title": _text(getattr(item, "title", None)),
                "album": _text(getattr(item, "parentTitle", None)),
                "artist": _text(
                    getattr(item, "grandparentTitle", None)
                    or getattr(item, "originalTitle", None)
                ),
                "duration_ms": _cast_int(getattr(item, "duration", None)),
                "guids": guids,
                "library_section_id": _cast_int(
                    getattr(item, "librarySectionID", None)
                ),
            }
            if machine_identifier:
                entry["machine_identifier"] = machine_identifier
            entries.append(entry)
        entries.sort(key=lambda entry: (entry["viewed_at"], entry["rating_key"]))
        return entries

    def system_accounts(self) -> list[dict[str, Any]]:
        server = self._get_server()
        try:
            accounts = server.systemAccounts() or []
        except PlexProviderError:
            raise
        except Exception:
            raise PlexProviderError("Unable to read Plex accounts") from None
        result: list[dict[str, Any]] = []
        for account in accounts:
            account_id = _cast_int(getattr(account, "id", None))
            if account_id is None:
                continue
            name = _text(getattr(account, "name", None)).strip() or str(account_id)
            result.append({"id": account_id, "name": name})
        return result

    def owner(self) -> dict[str, Any] | None:
        server = self._get_server()
        try:
            myplex = server.myPlexAccount()
        except PlexProviderError:
            raise
        except Exception:
            raise PlexProviderError("Unable to read Plex owner") from None
        owner_id = _cast_int(getattr(myplex, "id", None))
        if owner_id is None:
            return None
        machine_identifier = _text(getattr(server, "machineIdentifier", None)).strip()
        if not machine_identifier:
            return None
        try:
            resources = myplex.resources() or []
        except PlexProviderError:
            raise
        except Exception:
            raise PlexProviderError("Unable to read Plex resources") from None
        for resource in resources:
            resource_machine = (
                getattr(resource, "machineIdentifier", None)
                or getattr(resource, "clientIdentifier", None)
            )
            if _text(resource_machine).strip() != machine_identifier:
                continue
            if not bool(getattr(resource, "owned", False)):
                return None
            return {
                "plex_account_id": owner_id,
                "name": _account_display_name(myplex, owner_id),
                "thumb": _thumb(getattr(myplex, "thumb", None)),
            }
        return None

    def home_users(self) -> list[dict[str, Any]]:
        server = self._get_server()
        try:
            myplex = server.myPlexAccount()
        except PlexProviderError:
            raise
        except Exception:
            raise PlexProviderError("Unable to read Plex home users") from None
        machine_identifier = _text(getattr(server, "machineIdentifier", None)).strip()
        result: list[dict[str, Any]] = []
        seen: set[int] = set()
        owner_id = _cast_int(getattr(myplex, "id", None))
        owner_name = _account_display_name(myplex, owner_id)
        owner_username = _text(getattr(myplex, "username", None)).strip()
        owner_thumb = _thumb(getattr(myplex, "thumb", None))
        if owner_id is not None:
            seen.add(owner_id)
            result.append(
                {
                    "plex_account_id": owner_id,
                    "name": owner_name,
                    "username": owner_username,
                    "thumb": owner_thumb,
                }
            )
        try:
            users = myplex.users() or []
        except Exception:
            raise PlexProviderError("Unable to read Plex home users") from None
        for user in users:
            user_id = _cast_int(getattr(user, "id", None))
            if user_id is None or user_id in seen:
                continue
            if not bool(getattr(user, "home", True)) and not _user_has_server_access(
                user, machine_identifier
            ):
                continue
            seen.add(user_id)
            username = _text(getattr(user, "username", None)).strip()
            name = (
                _text(getattr(user, "title", None)).strip()
                or username
                or str(user_id)
            )
            result.append(
                {
                    "plex_account_id": user_id,
                    "name": name,
                    "username": username,
                    "thumb": _thumb(getattr(user, "thumb", None)),
                }
            )
        return result


def history_provider_for(settings: Settings) -> PlexHistoryProvider | None:
    """Return a Plex history provider when Plex is configured."""
    url = settings.plex_url.strip()
    token = settings.plex_token.strip()
    if not (url and token):
        return None
    return PlexApiHistoryProvider(
        url=url,
        token=token,
        section=settings.plex_section,
    )


__all__ = [
    "PlexApiHistoryProvider",
    "PlexHistoryProvider",
    "history_provider_for",
]
