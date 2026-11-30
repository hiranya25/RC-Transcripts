"""Call status transitions. Every change is recorded in ``call_events`` for the history view."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.db import STATUSES, Call, CallEvent
from app.timeutil import utcnow


def record_event(
    session: Session,
    call: Call,
    *,
    from_status: str | None,
    to_status: str | None,
    step: str | None = None,
    message: str | None = None,
    actor: str = "system",
    at: datetime | None = None,
) -> CallEvent:
    """Append a history entry for ``call``."""
    event = CallEvent(
        call_id=call.id,
        at=at or utcnow(),
        from_status=from_status,
        to_status=to_status,
        step=step,
        message=message,
        actor=actor,
    )
    session.add(event)
    return event


def set_status(
    session: Session,
    call: Call,
    new_status: str,
    *,
    step: str | None = None,
    message: str | None = None,
    actor: str = "system",
    at: datetime | None = None,
) -> None:
    """Change ``call.status`` and record the transition."""
    if new_status not in STATUSES:
        raise ValueError(f"unknown status: {new_status}")
    old = call.status
    call.status = new_status
    record_event(
        session, call, from_status=old, to_status=new_status, step=step, message=message, actor=actor, at=at
    )
