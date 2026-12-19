"""In-memory Last.fm fake for tests and DEMO_MODE."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from musicbuddy.listening.rules import normalize_text
from musicbuddy.providers.lastfm import (
    LastfmInvalidSession,
    ScrobbleAck,
    ScrobbleResult,
)


class FakeLastfmProvider:
    """Deterministic Last.fm provider with recorded scrobble batches."""

    def __init__(
        self,
        *,
        api_key: str = "",
        sessions: Mapping[str, tuple[str, str]] | None = None,
        default_session: tuple[str, str] | None = None,
        scrobble_error: Exception | None = None,
        fail_after: int | None = None,
        ignored_codes: Sequence[str | None] | Mapping[int, str] | None = None,
        similar: Mapping[str, list[dict[str, Any]]] | None = None,
        tags: Mapping[str, list[str]] | None = None,
        listeners: Mapping[str, int | None] | None = None,
    ) -> None:
        self.api_key = api_key
        self.sessions = dict(sessions) if sessions is not None else None
        self.default_session = default_session
        self.scrobble_error = scrobble_error
        self.fail_after = fail_after
        self.ignored_codes = ignored_codes
        self._similar = {str(key): copy.deepcopy(value) for key, value in (similar or {}).items()}
        self._tags = {str(key): list(value) for key, value in (tags or {}).items()}
        self._listeners = {str(key): value for key, value in (listeners or {}).items()}
        self._ignored_cursor = 0
        self.batches: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    def get_session(self, token: str) -> tuple[str, str]:
        stripped = token.strip()
        self.calls.append({"method": "auth.getSession", "token": stripped})
        if self.sessions is not None:
            if stripped in self.sessions:
                return self.sessions[stripped]
            raise LastfmInvalidSession("Invalid token")
        if self.default_session is not None:
            return self.default_session
        if not stripped:
            raise LastfmInvalidSession("Invalid token")
        return f"session-{stripped}", f"user-{stripped}"

    def _ignored_code(self, index: int) -> str | None:
        codes = self.ignored_codes
        if codes is None:
            return None
        if isinstance(codes, Mapping):
            value = codes.get(index)
        elif index < len(codes):
            value = codes[index]
        else:
            value = None
        if value is None:
            return None
        text = str(value).strip()
        if not text or text == "0":
            return None
        return text

    def scrobble(self, session_key: str, tracks: Sequence[Mapping[str, Any]]) -> ScrobbleResult:
        batch = copy.deepcopy([dict(track) for track in tracks])
        self.calls.append({"method": "track.scrobble", "session_key": session_key})
        if self.fail_after is not None and len(self.batches) >= self.fail_after:
            if self.scrobble_error is not None:
                raise self.scrobble_error
            raise RuntimeError("scrobble failed")
        if self.scrobble_error is not None:
            raise self.scrobble_error
        if len(batch) > 50:
            raise RuntimeError("batch too large")
        self.batches.append({"session_key": session_key, "tracks": batch})
        acks: list[ScrobbleAck] = []
        for _track in batch:
            code = self._ignored_code(self._ignored_cursor)
            self._ignored_cursor += 1
            if code is None:
                acks.append(ScrobbleAck("accepted"))
            else:
                acks.append(ScrobbleAck("ignored", code=code))
        return ScrobbleResult(tuple(acks))

    @staticmethod
    def _lookup(mapping: Mapping[str, Any], name: str, mbid: str | None) -> Any:
        keys: list[str] = []
        if mbid and mbid.strip():
            keys.extend([mbid.strip(), mbid.strip().lower()])
        if name.strip():
            normalized = normalize_text(name)
            keys.extend(
                [
                    name.strip(),
                    name.strip().lower(),
                    normalized,
                    f"name:{normalized}",
                ]
            )
        for key in keys:
            if key in mapping:
                return mapping[key]
        return None

    def similar_artists(
        self,
        *,
        name: str = "",
        mbid: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        found = self._lookup(self._similar, name, mbid)
        return [copy.deepcopy(row) for row in (found or [])[: max(0, limit)]]

    def top_tags(self, name: str, *, limit: int = 5, min_count: int = 10) -> list[str]:
        del min_count
        found = self._lookup(self._tags, name, None)
        return list(found or [])[: max(0, limit)]

    def artist_listeners(self, name: str = "", *, mbid: str | None = None) -> int | None:
        found = self._lookup(self._listeners, name, mbid)
        return found if isinstance(found, int) and not isinstance(found, bool) else None


__all__ = ["FakeLastfmProvider"]
