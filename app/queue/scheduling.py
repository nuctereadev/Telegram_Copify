"""Publishing window and weekday helpers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models import Destination


def _parse_weekdays(value: str | None) -> set[int] | None:
    if not value:
        return None
    result: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if part.isdigit():
            day = int(part)
            if 0 <= day <= 6:
                result.add(day)
    return result or None


def next_eligible_publish_time(destination: Destination, now: datetime | None = None) -> datetime | None:
    """Return the next eligible time, or None if publishing is allowed now."""
    if now is None:
        now = datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)

    weekdays = _parse_weekdays(destination.allowed_weekdays)
    if weekdays is not None and now.weekday() not in weekdays:
        # Move to midnight of the next allowed day.
        candidate = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        while candidate.weekday() not in weekdays:
            candidate += timedelta(days=1)
        return candidate

    start = destination.publish_window_start_minute
    end = destination.publish_window_end_minute
    if start is None or end is None:
        return None

    current_minute = now.hour * 60 + now.minute
    if start <= end:
        if start <= current_minute < end:
            return None
        if current_minute < start:
            return now.replace(hour=start // 60, minute=start % 60, second=0, microsecond=0)
        # after end -> next day start
        return (now + timedelta(days=1)).replace(hour=start // 60, minute=start % 60, second=0, microsecond=0)
    # overnight window
    if current_minute >= start or current_minute < end:
        return None
    return now.replace(hour=start // 60, minute=start % 60, second=0, microsecond=0)