"""Retry schedule and failure handling for every pipeline step (CLAUDE.md §9).

| Attempt | Wait      |
|---------|-----------|
| 1       | 5 minutes |
| 2       | 15 minutes|
| 3       | 1 hour    |
| 4       | 3 hours   |
| 5+      | 6 hours, forever |

A failed call resumes from ``failed_step``. Rate limits and "recording not
ready yet" are *deferrals*: they move ``next_attempt_at`` without counting an
attempt. From attempt 3 a ``call_failed:<id>`` notification is raised; it is
resolved when the call later succeeds.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import notifications
from app.calls import record_event, set_status
from app.db import Call
from app.logging_setup import RedactingFormatter
from app.phone import mask
from app.timeutil import utcnow

SCHEDULE = {1: timedelta(minutes=5), 2: timedelta(minutes=15), 3: timedelta(hours=1), 4: timedelta(hours=3)}
LATER = timedelta(hours=6)
NOTIFY_FROM_ATTEMPT = 3
MAX_ERROR_CHARS = 300
STEP_LABELS = {"download": "download", "transcribe": "transcription", "zoho_sync": "Zoho sync",
               "attachment": "Zoho attachment", "cleanup": "cleanup"}

_redactor = RedactingFormatter("%(message)s")


def wait_after(attempt: int) -> timedelta:
    """Delay before the next try after ``attempt`` failures."""
    return SCHEDULE.get(attempt, LATER)


def short_error(exc: BaseException | str) -> str:
    """Short, redacted error text (no tokens, no full phone numbers, no transcript)."""
    from app.http import ApiError

    if isinstance(exc, str):
        text = exc
    elif isinstance(exc, ApiError):
        text = str(exc) or type(exc).__name__
    else:  # unexpected errors: keep the exception type so the cause is clear
        text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    text = _redactor.redact(" ".join(text.split()))
    return text[:MAX_ERROR_CHARS]


def failure_key(call: Call) -> str:
    return f"call_failed:{call.id}"


def record_failure(session: Session, call: Call, step: str, error: BaseException | str,
                   now: datetime | None = None) -> None:
    """Mark ``call`` failed at ``step`` and schedule the next attempt."""
    now = now or utcnow()
    if call.failed_step != step:
        call.attempt_count = 0  # attempt_count counts failures of the *current* step
    call.attempt_count = (call.attempt_count or 0) + 1
    call.failed_step = step
    call.last_error = short_error(error)
    call.next_attempt_at = now + wait_after(call.attempt_count)
    old = call.status
    call.status = "failed"
    record_event(session, call, from_status=old, to_status="failed", step=step,
                 message=f"Attempt {call.attempt_count}: {call.last_error}", at=now)
    if call.attempt_count >= NOTIFY_FROM_ATTEMPT:
        notifications.notify(
            session, "error", "call_failed", failure_key(call),
            f"Call {mask(call.customer_number)} has failed {call.attempt_count} times at "
            f"{STEP_LABELS.get(step, step)}: {call.last_error}",
            call_id=call.id, now=now,
        )


def record_success(session: Session, call: Call, new_status: str, step: str, message: str | None = None,
                   now: datetime | None = None) -> None:
    """Step succeeded: move to ``new_status`` and clear the failure state."""
    now = now or utcnow()
    call.attempt_count = 0
    call.failed_step = None
    call.last_error = None
    call.next_attempt_at = now
    set_status(session, call, new_status, step=step, message=message, at=now)
    notifications.resolve(session, failure_key(call), now=now)


def defer(session: Session, call: Call, until: datetime, reason: str, step: str | None = None,
          now: datetime | None = None) -> None:
    """Try again at ``until`` without counting an attempt (429, recording not ready)."""
    call.next_attempt_at = until
    record_event(session, call, from_status=call.status, to_status=call.status, step=step, message=reason,
                 at=now or utcnow())


def expire(session: Session, call: Call, reason: str, now: datetime | None = None) -> None:
    """The recording no longer exists in RingCentral: stop for good and notify."""
    now = now or utcnow()
    call.last_error = short_error(reason)
    set_status(session, call, "expired", step="download", message=call.last_error, at=now)
    notifications.resolve(session, failure_key(call), now=now)
    notifications.notify(
        session, "error", "call_expired", f"call_expired:{call.id}",
        f"Recording for call {mask(call.customer_number)} "
        f"({call.start_time.date() if call.start_time else 'unknown date'}) no longer exists in RingCentral; "
        "it cannot be transcribed.",
        call_id=call.id, now=now,
    )


def past_retention(call: Call, retention_days: int, now: datetime | None = None, margin_days: int = 0) -> bool:
    """True if the call started more than ``retention_days - margin_days`` days ago."""
    if call.start_time is None:
        return False
    return (now or utcnow()) - call.start_time > timedelta(days=retention_days - margin_days)
