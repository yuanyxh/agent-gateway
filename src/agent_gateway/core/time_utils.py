"""ISO timestamp parsing shared by gateway services."""

from __future__ import annotations

from datetime import datetime, timezone


def parse_iso_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "")
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def parse_iso_utc(value: object) -> datetime | None:
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return None
    return parsed.astimezone(timezone.utc)
