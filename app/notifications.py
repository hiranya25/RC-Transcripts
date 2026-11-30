"""Notifications shown in the dashboard's notifications bar (CLAUDE.md §10). No emails."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import LEVELS, Notification
from app.timeutil import utcnow


def notify(
    session: Session,
    level: str,
    kind: str,
    dedupe_key: str,
    message: str,
    call_id: int | None = None,
    now: datetime | None = None,
) -> Notification:
    """Create or update a notification, deduplicated by ``dedupe_key``.

    * new key → insert with ``count=1``;
    * existing and unresolved → ``count += 1``, update ``last_seen`` and ``message``;
    * existing but resolved → reopen it (clear ``resolved_at`` and ``read_at``), ``count += 1``.
    """
    if level not in LEVELS:
        raise ValueError(f"unknown notification level: {level}")
    now = now or utcnow()
    existing = session.scalar(select(Notification).where(Notification.dedupe_key == dedupe_key))
    if existing is None:
        try:
            with session.begin_nested():
                existing = Notification(
                    level=level,
                    kind=kind,
                    dedupe_key=dedupe_key,
                    message=message,
                    call_id=call_id,
                    count=1,
                    first_seen=now,
                    last_seen=now,
                )
                session.add(existing)
            return existing
        except IntegrityError:  # created concurrently — fall through to update
            existing = session.scalar(select(Notification).where(Notification.dedupe_key == dedupe_key))
            assert existing is not None
    existing.count += 1
    existing.last_seen = now
    existing.message = message
    existing.level = level
    if call_id is not None:
        existing.call_id = call_id
    if existing.resolved_at is not None:
        existing.resolved_at = None
        existing.read_at = None
    return existing


def resolve(session: Session, dedupe_key: str, now: datetime | None = None) -> bool:
    """Mark a notification resolved. Returns True if an open one was resolved."""
    result = session.execute(
        update(Notification)
        .where(Notification.dedupe_key == dedupe_key, Notification.resolved_at.is_(None))
        .values(resolved_at=now or utcnow())
    )
    return bool(result.rowcount)


def mark_read(session: Session, notification_id: int, now: datetime | None = None) -> bool:
    """Mark one notification as read. Returns False if it does not exist."""
    item = session.get(Notification, notification_id)
    if item is None:
        return False
    if item.read_at is None:
        item.read_at = now or utcnow()
    return True


def mark_all_read(session: Session, now: datetime | None = None) -> int:
    """Mark every unread notification as read. Returns the number changed."""
    result = session.execute(
        update(Notification).where(Notification.read_at.is_(None)).values(read_at=now or utcnow())
    )
    return int(result.rowcount or 0)


def unread_filter():  # type: ignore[no-untyped-def]
    """SQL condition for the bell count: unread and still open."""
    return (Notification.read_at.is_(None)) & (Notification.resolved_at.is_(None))


def unread_count(session: Session) -> int:
    """Number of unread, unresolved notifications (the bell badge)."""
    return int(session.scalar(select(func.count()).select_from(Notification).where(unread_filter())) or 0)


def latest(session: Session, limit: int = 10) -> list[Notification]:
    """Unresolved notifications first, then recently seen ones."""
    stmt = (
        select(Notification)
        .order_by(Notification.resolved_at.is_not(None), Notification.last_seen.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))
