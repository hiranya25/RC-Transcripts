"""Daily catch-up (CLAUDE.md §7.8) and one-time backfill (§7.9).

Catch-up (02:00 IST): re-fetch the last 7 days of the call log through the same
code path as the poller (inserting anything missed), refresh the
``rc_extensions`` and ``zoho_users`` caches, run the daily cleanup.

Backfill (manual, once): fetch the last RC_RECORDING_RETENTION_DAYS days, insert
and apply selection rules. Idempotent. Backfilled calls never delay new ones:
downloads and the worker both process the newest calls first.

Both hold the poll lock so they never overlap the 5-minute poller, and neither
moves the poller's checkpoint.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app import notifications
from app.config import Settings
from app.db import Run
from app.http import AuthError
from app.locks import POLL_LOCK, advisory_lock
from app.pipeline.cleanup import CleanupStats, daily_cleanup
from app.pipeline.poll import PollResult, fetch_and_store, sync_extensions
from app.retry import short_error
from app.ringcentral_client import RingCentralClient
from app.timeutil import utcnow

log = logging.getLogger(__name__)

CATCHUP_DAYS = 7
BACKFILL_WINDOW = timedelta(days=7)  # backfill fetches in weekly slices (smaller pages, easier resumption)


@dataclass
class JobResult:
    ok: bool = False
    locked_out: bool = False
    calls: PollResult = field(default_factory=PollResult)
    extensions: int | None = None
    zoho_users: int | None = None
    cleanup: CleanupStats | None = None
    errors: list[str] = field(default_factory=list)


def _finish_run(session: Session, run_id: int, result: JobResult, finished: datetime) -> None:
    run = session.get(Run, run_id)
    run.finished_at = finished
    run.ok = result.ok
    run.items_processed = result.calls.inserted
    run.error = "; ".join(result.errors)[:500] or None
    session.commit()


def run_catchup(engine: Engine, session_factory: sessionmaker[Session], settings: Settings,
                rc: RingCentralClient, zoho: Any = None, *, now: datetime | None = None) -> JobResult:
    """The daily catch-up job. Each part runs even if an earlier one failed."""
    with advisory_lock(engine, POLL_LOCK) as got:
        if not got:
            return JobResult(locked_out=True)
        started = now or utcnow()
        result = JobResult(ok=True)
        with session_factory() as session:
            run = Run(job="catchup", started_at=started)
            session.add(run)
            session.commit()
            try:
                result.extensions = sync_extensions(session, rc, started)
                session.commit()
                fetch_and_store(session, settings, rc, started - timedelta(days=CATCHUP_DAYS), started, result.calls,
                                started)
                notifications.resolve(session, "auth_failed:ringcentral", now=started)
                session.commit()  # no open write transaction while the Zoho client saves its token
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                result.ok = False
                result.errors.append(f"RingCentral: {short_error(exc)}")
                if isinstance(exc, AuthError):
                    notifications.notify(session, "error", "auth_failed", "auth_failed:ringcentral",
                                         f"{short_error(exc)}. Check RC_CLIENT_ID / RC_CLIENT_SECRET / RC_JWT in .env.",
                                         now=started)
                    session.commit()
            if zoho is not None:
                try:
                    from app.pipeline.zoho_sync import sync_zoho_users

                    result.zoho_users = sync_zoho_users(session, zoho, started)
                    session.commit()
                except Exception as exc:  # noqa: BLE001
                    session.rollback()
                    result.ok = False
                    result.errors.append(f"Zoho users: {short_error(exc)}")
            try:
                result.cleanup = daily_cleanup(session, settings, started)
                session.commit()
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                result.ok = False
                result.errors.append(f"cleanup: {short_error(exc)}")
            _finish_run(session, run.id, result, utcnow() if now is None else started)
        return result


def run_backfill(engine: Engine, session_factory: sessionmaker[Session], settings: Settings,
                 rc: RingCentralClient, *, days: int | None = None, now: datetime | None = None) -> JobResult:
    """Fetch and store the last ``days`` (default: retention) days of calls. Safe to run again."""
    days = min(days or settings.rc_recording_retention_days, settings.rc_recording_retention_days)
    with advisory_lock(engine, POLL_LOCK) as got:
        if not got:
            return JobResult(locked_out=True)
        started = now or utcnow()
        result = JobResult(ok=True)
        with session_factory() as session:
            run = Run(job="backfill", started_at=started)
            session.add(run)
            session.commit()
            try:
                result.extensions = sync_extensions(session, rc, started)
                session.commit()
                window_end = started
                oldest = started - timedelta(days=days)
                while window_end > oldest:  # newest week first
                    window_start = max(oldest, window_end - BACKFILL_WINDOW)
                    fetch_and_store(session, settings, rc, window_start, window_end, result.calls, started)
                    log.info("Backfill: %s → %s done (%d new so far)", window_start.date(), window_end.date(),
                             result.calls.inserted)
                    window_end = window_start
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                result.ok = False
                result.errors.append(short_error(exc))
            _finish_run(session, run.id, result, utcnow() if now is None else started)
        return result
