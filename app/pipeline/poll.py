"""Discover new recorded calls and apply selection rules (CLAUDE.md §7.1, §7.2).

One run:
 1. advisory lock (the systemd unit also uses ``flock``) — exit quietly if held;
 2. refresh the ``rc_extensions`` cache if it is older than a day;
 3. read checkpoint ``rc_poll``; ``dateFrom = checkpoint − RC_POLL_OVERLAP_MINUTES``
    (first run: now − 1 day);
 4. fetch every page of the call log; ``INSERT … ON CONFLICT (rc_call_id) DO NOTHING``;
 5. run selection on **newly inserted** rows only;
 6. save the checkpoint only after all pages were stored;
 7. download due recordings (batch); 8. health checks; 9. a ``runs`` row.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app import notifications
from app.calllog import ExtensionInfo, parse_record
from app.config import Settings
from app.db import Call, Checkpoint, RcExtension, Run, SelectionRule
from app.health import run_health_checks
from app.http import ApiError, AuthError, RateLimited
from app.locks import POLL_LOCK, advisory_lock
from app.pipeline.download import DEFAULT_BATCH, DownloadStats, run_downloads
from app.retry import short_error
from app.ringcentral_client import RingCentralClient
from app.selection import classify_new_call
from app.timeutil import utcnow

log = logging.getLogger(__name__)

CHECKPOINT = "rc_poll"
EXTENSIONS_MAX_AGE = timedelta(hours=24)
FIRST_RUN_LOOKBACK = timedelta(days=1)


@dataclass
class PollResult:
    ok: bool = False
    locked_out: bool = False
    pages: int = 0
    fetched: int = 0
    inserted: int = 0
    selected: int = 0
    skipped: int = 0
    not_selected: int = 0
    extensions_synced: int | None = None
    downloads: DownloadStats = field(default_factory=DownloadStats)
    error: str | None = None


# ---------------------------------------------------------------------------
# extensions
# ---------------------------------------------------------------------------
def extensions_stale(session: Session, now: datetime) -> bool:
    last = session.scalar(select(func.max(RcExtension.synced_at)))
    return last is None or now - last > EXTENSIONS_MAX_AGE


def sync_extensions(session: Session, client: RingCentralClient, now: datetime | None = None) -> int:
    """Refresh ``rc_extensions``. Extensions that disappeared are kept with status ``Deleted``."""
    now = now or utcnow()
    seen: set[str] = set()
    for item in client.list_extensions():
        ext_id = str(item.get("id") or "")
        if not ext_id:
            continue
        seen.add(ext_id)
        contact = item.get("contact") or {}
        name = item.get("name") or " ".join(p for p in (contact.get("firstName"), contact.get("lastName")) if p)
        row = session.get(RcExtension, ext_id) or RcExtension(extension_id=ext_id)
        row.name = name or None
        row.email = contact.get("email")
        row.extension_number = str(item.get("extensionNumber") or "") or None
        row.status = item.get("status")
        row.synced_at = now
        session.add(row)
    if not seen:  # an empty answer is suspicious — never mark everything deleted because of it
        return 0
    for row in session.scalars(select(RcExtension).where(RcExtension.extension_id.not_in(seen))):
        if row.status != "Deleted":
            row.status = "Deleted"
            row.synced_at = now
    return len(seen)


def extension_index(session: Session) -> dict[str, ExtensionInfo]:
    return {e.extension_id: ExtensionInfo(e.name, e.email) for e in session.scalars(select(RcExtension))}


# ---------------------------------------------------------------------------
# storing calls
# ---------------------------------------------------------------------------
def insert_ignore(session: Session, values: dict[str, Any]) -> int | None:
    """INSERT … ON CONFLICT (rc_call_id) DO NOTHING; returns the new id or None if it existed."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover
        raise RuntimeError(f"unsupported database: {dialect}")
    now = utcnow()
    row = {**values, "created_at": now, "updated_at": now, "next_attempt_at": now, "attempt_count": 0}
    stmt = insert(Call).values(**row).on_conflict_do_nothing(index_elements=["rc_call_id"]).returning(Call.id)
    return session.execute(stmt).scalar_one_or_none()


def store_records(session: Session, settings: Settings, records: Iterable[dict[str, Any]],
                  extensions: dict[str, ExtensionInfo], rules: list[SelectionRule], result: PollResult,
                  now: datetime) -> None:
    """Insert one page of call-log records and classify the new ones. Caller commits."""
    for record in records:
        result.fetched += 1
        if not record.get("id"):
            continue
        parsed = parse_record(record, extensions)
        new_id = insert_ignore(session, parsed.values)
        if new_id is None:
            continue  # already stored by an earlier run (overlap window)
        result.inserted += 1
        call = session.get(Call, new_id)
        from app.calls import record_event

        record_event(session, call, from_status=None, to_status="discovered", message="Found in RingCentral call log", at=now)
        status = classify_new_call(session, call, rules, is_internal=parsed.is_internal,
                                   has_recording=parsed.has_recording, min_seconds=settings.rc_min_call_seconds, now=now)
        if status == "selected":
            result.selected += 1
        elif status == "skipped":
            result.skipped += 1
        else:
            result.not_selected += 1


def fetch_and_store(session: Session, settings: Settings, client: RingCentralClient, date_from: datetime,
                    date_to: datetime, result: PollResult, now: datetime) -> None:
    """Fetch every call-log page in the window, storing and classifying new calls (poll, catch-up, backfill)."""
    extensions = extension_index(session)
    rules = list(session.scalars(select(SelectionRule).where(SelectionRule.active.is_(True))))
    for records in client.iter_call_log(date_from, date_to):
        result.pages += 1
        store_records(session, settings, records, extensions, rules, result, now)
        session.commit()  # each page is safe on its own (inserts are idempotent)


def _set_checkpoint(session: Session, name: str, value: datetime) -> None:
    row = session.get(Checkpoint, name) or Checkpoint(name=name)
    row.value = value
    session.add(row)


# ---------------------------------------------------------------------------
# one poll
# ---------------------------------------------------------------------------
def run_poll(
    engine: Engine,
    session_factory: sessionmaker[Session],
    settings: Settings,
    client: RingCentralClient,
    *,
    download_limit: int = DEFAULT_BATCH,
    force_extension_sync: bool = False,
    now: datetime | None = None,
) -> PollResult:
    """One complete poll. Never raises for API errors: they are recorded and notified."""
    with advisory_lock(engine, POLL_LOCK) as got_lock:
        if not got_lock:
            log.info("Another poll is running; exiting")
            return PollResult(locked_out=True)
        return _poll_locked(session_factory, settings, client, download_limit, force_extension_sync, now)


def _poll_locked(session_factory: sessionmaker[Session], settings: Settings, client: RingCentralClient,
                 download_limit: int, force_extension_sync: bool, now: datetime | None) -> PollResult:
    started = now or utcnow()
    result = PollResult()
    rc_token_ok: bool | None = None
    with session_factory() as session:
        run = Run(job="poll", started_at=started)
        session.add(run)
        session.commit()
        try:
            client.access_token()
            rc_token_ok = True
            if force_extension_sync or extensions_stale(session, started):
                result.extensions_synced = sync_extensions(session, client, started)
                session.commit()
            checkpoint = session.get(Checkpoint, CHECKPOINT)
            if checkpoint is not None and checkpoint.value is not None:
                date_from = checkpoint.value - timedelta(minutes=settings.rc_poll_overlap_minutes)
            else:
                date_from = started - FIRST_RUN_LOOKBACK
            fetch_and_store(session, settings, client, date_from, started, result, started)
            _set_checkpoint(session, CHECKPOINT, started)  # only after every page was stored
            session.commit()
            notifications.resolve(session, "auth_failed:ringcentral", now=started)
            result.ok = True

            result.downloads = run_downloads(session, settings, client, limit=download_limit, now=started)
            if result.downloads.auth_failed:
                raise AuthError(result.downloads.errors[-1] if result.downloads.errors else "RingCentral sign-in failed")
        except AuthError as exc:
            session.rollback()
            rc_token_ok = False
            result.ok = False
            result.error = short_error(exc)
            notifications.notify(session, "error", "auth_failed", "auth_failed:ringcentral",
                                 f"{result.error}. Check RC_CLIENT_ID / RC_CLIENT_SECRET / RC_JWT in .env "
                                 "and that the app has ReadCallLog, ReadCallRecording and ReadAccounts.", now=started)
        except (ApiError, RateLimited) as exc:
            session.rollback()
            result.ok = False
            result.error = short_error(exc)
        except Exception as exc:  # noqa: BLE001 — record any bug as a failed run
            session.rollback()
            log.exception("Poll failed")
            result.ok = False
            result.error = short_error(exc)

        finished = utcnow() if now is None else started
        try:
            run_health_checks(session, settings, poll_ok=result.ok, rc_token_ok=rc_token_ok,
                              new_calls=result.inserted, now=finished)
        except Exception:  # noqa: BLE001 — health problems must not hide the poll result
            session.rollback()
            log.exception("Health checks failed")
        run = session.get(Run, run.id)
        run.finished_at = finished
        run.ok = result.ok
        run.items_processed = result.inserted + result.downloads.downloaded
        run.error = result.error
        session.commit()
    log.info(
        "Poll %s: %d pages, %d records, %d new (%d selected, %d not selected, %d skipped); "
        "downloads: %d ok, %d deferred, %d failed, %d expired%s",
        "ok" if result.ok else "FAILED", result.pages, result.fetched, result.inserted, result.selected,
        result.not_selected, result.skipped, result.downloads.downloaded, result.downloads.deferred,
        result.downloads.failed, result.downloads.expired, f" — {result.error}" if result.error else "",
    )
    return result
