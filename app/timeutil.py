"""Time helpers. Everything is stored as timezone-aware UTC; IST is for display only."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc


def utcnow() -> datetime:
    """Current time as an aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(value: datetime | None) -> datetime | None:
    """Return ``value`` as aware UTC (naive values are assumed to be UTC)."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def local_day_start(day: date, tz: ZoneInfo) -> datetime:
    """UTC instant at which ``day`` starts in ``tz``."""
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)


def local_today(tz: ZoneInfo, now: datetime | None = None) -> date:
    """Today's date in ``tz``."""
    return (now or utcnow()).astimezone(tz).date()


def format_local(value: datetime | None, tz: ZoneInfo, fmt: str = "%d %b %Y, %H:%M") -> str:
    """Format a UTC datetime in ``tz`` with the zone abbreviation, e.g. ``30 Nov 2026, 14:05 IST``."""
    if value is None:
        return "—"
    local = ensure_utc(value).astimezone(tz)
    return f"{local.strftime(fmt)} {local.strftime('%Z')}"


def format_duration(seconds: int | float | None) -> str:
    """``272`` → ``04:32``; hours shown when needed (``1:02:03``)."""
    if seconds is None:
        return "—"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def humanize_ago(value: datetime | None, now: datetime | None = None) -> str:
    """Short relative time such as ``3 min ago`` or ``2 d ago``."""
    if value is None:
        return "never"
    delta = (now or utcnow()) - ensure_utc(value)
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "in the future"
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def age(value: datetime | None, now: datetime | None = None) -> timedelta | None:
    """Time elapsed since ``value``."""
    if value is None:
        return None
    return (now or utcnow()) - ensure_utc(value)
