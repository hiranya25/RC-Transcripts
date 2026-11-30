"""Audit log of dashboard actions."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.db import AuditLog
from app.timeutil import utcnow


def audit(
    session: Session,
    user_id: int | None,
    action: str,
    target: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    """Record an action. ``details`` must never contain secrets or transcript text."""
    entry = AuditLog(user_id=user_id, action=action, target=target, details=details or None, at=utcnow())
    session.add(entry)
    return entry
