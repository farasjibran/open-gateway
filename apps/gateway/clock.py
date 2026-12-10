"""Time helpers. Every timestamp crossing the wire is a Unix epoch float."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

SECONDS_PER_DAY = 86400


def now() -> float:
    return time.time()


def to_datetime(epoch: float | int | None) -> datetime | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(float(epoch), tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def to_epoch(value: datetime | None) -> float | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.timestamp()


def parse_epoch(value: str | None) -> float | None:
    """Parse an upstream reset hint: Unix epoch seconds or an RFC 3339 / HTTP date."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(text).timestamp()
    except (TypeError, ValueError):
        return None


def parse_duration_seconds(value: str | None) -> float | None:
    """Parse a Go-style duration (``6m0s``, ``1h2m3s``, ``120ms``, ``45s``) to seconds."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass

    units = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
    total = 0.0
    number = ""
    index = 0
    lowered = text.lower()
    while index < len(lowered):
        char = lowered[index]
        if char.isdigit() or char == ".":
            number += char
            index += 1
            continue
        unit = None
        if lowered.startswith("ms", index):
            unit, index = "ms", index + 2
        elif char in units:
            unit, index = char, index + 1
        if unit is None or not number:
            return None
        try:
            total += float(number) * units[unit]
        except ValueError:
            return None
        number = ""
    if number:
        return None
    return total or None