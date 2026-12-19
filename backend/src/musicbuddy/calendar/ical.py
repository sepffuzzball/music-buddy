"""RFC 5545 iCal rendering for the release calendar (CAL-02)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from musicbuddy.core.security import utcnow

PRODID = "-//MusicBuddy//Release Calendar//EN"
MAX_OCTETS = 75


def _escape_text(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\", "\\\\")
    text = text.replace(";", "\\;").replace(",", "\\,")
    return text.replace("\n", "\\n")


def _fold_line(line: str, limit: int = MAX_OCTETS) -> list[str]:
    if len(line.encode("utf-8")) <= limit:
        return [line]
    chunks: list[str] = []
    current = ""
    current_bytes = 0
    for char in line:
        char_bytes = len(char.encode("utf-8"))
        if current_bytes + char_bytes > limit and current:
            chunks.append(current)
            current = " " + char
            current_bytes = 1 + char_bytes
        else:
            current += char
            current_bytes += char_bytes
    if current:
        chunks.append(current)
    return chunks


def _event_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _format_date(value: date) -> str:
    return value.strftime("%Y%m%d")


def render(events: list[dict[str, Any]], *, calendar_name: str) -> str:
    """Render all-day release events as an RFC 5545 calendar string."""
    stamp = utcnow().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    logical: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape_text(calendar_name)}",
    ]
    for event in events:
        event_date = _event_date(event.get("date"))
        if event_date is None:
            continue
        event_id = str(event.get("id", ""))
        title = str(event.get("title") or "")
        artist = str(event.get("artist") or "")
        kind = str(event.get("kind") or "")
        summary = f"{artist} - {title}" if artist else title
        description = f"Release type: {kind}" if kind else ""
        logical.extend(
            [
                "BEGIN:VEVENT",
                f"UID:release-{event_id}@musicbuddy",
                f"DTSTAMP:{stamp}",
                f"DTSTART;VALUE=DATE:{_format_date(event_date)}",
                f"DTEND;VALUE=DATE:{_format_date(event_date + timedelta(days=1))}",
                f"SUMMARY:{_escape_text(summary)}",
                f"DESCRIPTION:{_escape_text(description)}",
                "END:VEVENT",
            ]
        )
    logical.append("END:VCALENDAR")

    physical: list[str] = []
    for line in logical:
        physical.extend(_fold_line(line))
    return "\r\n".join(physical) + "\r\n"


__all__ = ["render"]
