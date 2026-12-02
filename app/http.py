"""Shared HTTP helpers for the RingCentral and Zoho clients (CLAUDE.md §9, §17).

Only the client modules make HTTP calls. Every request has explicit timeouts.
Error messages never contain tokens, credentials or response bodies that
might echo them.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

#: (connect, read) timeouts in seconds
API_TIMEOUT = (10, 120)
DOWNLOAD_TIMEOUT = (10, 600)
MAX_ERROR_CHARS = 200


class ApiError(Exception):
    """An external API call failed. ``status`` is the HTTP status (0 = no response)."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class RateLimited(ApiError):
    """HTTP 429. Wait ``retry_after`` seconds; this never counts as a failed attempt."""

    def __init__(self, retry_after: float, message: str = "rate limited (HTTP 429)") -> None:
        super().__init__(message, 429)
        self.retry_after = retry_after


class AuthError(ApiError):
    """Credentials were rejected (token request failed, or 401 after a fresh token)."""


class NotFound(ApiError):
    """HTTP 404."""


def parse_retry_after(value: str | None, default: float = 60.0, now: datetime | None = None) -> float:
    """Seconds to wait from a ``Retry-After`` header (seconds or HTTP date)."""
    if not value:
        return default
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return default
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


def short_error_text(text: str | None) -> str:
    """Trim an API error description for messages (never include full bodies)."""
    text = " ".join((text or "").split())
    return text[:MAX_ERROR_CHARS]
