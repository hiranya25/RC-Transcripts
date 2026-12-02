"""Download recordings of selected calls (CLAUDE.md §7.3).

Picks ``selected`` calls and ``failed`` calls whose ``failed_step`` is
``download``, due now, newest first. Outcomes:

* success → ``downloaded`` (attempt count reset, failure notification resolved);
* 404 / empty body and the call ended < 2 h ago → try again in 5 min, **not** counted;
* 404 and the call is older than ``RC_RECORDING_RETENTION_DAYS − 1`` days → ``expired``;
* 429 → wait for Retry-After, not counted, rest of the batch postponed;
* anything else → ``failed`` with the §9 retry schedule.

Calls not downloaded within the retention period are expired up front.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app import retry
from app.config import Settings
from app.db import Call
from app.http import AuthError, NotFound, RateLimited
from app.phone import mask
from app.ringcentral_client import EmptyRecording, RingCentralClient
from app.storage import audio_path, file_base
from app.timeutil import utcnow

log = logging.getLogger(__name__)

NOT_READY_WINDOW = timedelta(hours=2)
NOT_READY_RETRY = timedelta(minutes=5)
DEFAULT_BATCH = 20


@dataclass
class DownloadStats:
    downloaded: int = 0
    deferred: int = 0
    failed: int = 0
    expired: int = 0
    rate_limited: bool = False
    auth_failed: bool = False
    errors: list[str] = field(default_factory=list)


def due_calls_query(now: datetime, limit: int):  # type: ignore[no-untyped-def]
    """Selected calls (or failed at download) that are due, newest first."""
    return (
        select(Call)
        .where(
            or_(Call.status == "selected", and_(Call.status == "failed", Call.failed_step == "download")),
            Call.next_attempt_at <= now,
        )
        .order_by(Call.start_time.desc())
        .limit(limit)
    )


def expire_overdue(session: Session, settings: Settings, now: datetime | None = None) -> int:
    """Expire calls that were never downloaded and are past the retention period (§9)."""
    now = now or utcnow()
    cutoff = now - timedelta(days=settings.rc_recording_retention_days)
    stale = session.scalars(
        select(Call).where(
            or_(Call.status == "selected", and_(Call.status == "failed", Call.failed_step == "download")),
            Call.start_time < cutoff,
        )
    ).all()
    for call in stale:
        retry.expire(session, call, f"Not downloaded within {settings.rc_recording_retention_days} days", now=now)
    return len(stale)


def download_one(session: Session, settings: Settings, client: RingCentralClient, call: Call,
                 now: datetime | None = None) -> str:
    """Download one call's recording. Returns an outcome keyword. Caller commits."""
    now = now or utcnow()
    existing = audio_path(settings, call)
    if existing is not None:  # already on disk (e.g. crash after download, before commit)
        retry.record_success(session, call, "downloaded", "download", f"Recording already on disk ({existing.name})", now)
        return "downloaded"
    if not call.recording_content_uri:
        retry.record_failure(session, call, "download", "No recording link in the call log record", now)
        return "failed"
    ended = (call.start_time or now) + timedelta(seconds=call.duration_sec or 0)
    try:
        path = client.download_recording(call.recording_content_uri, settings.audio_dir, file_base(call))
    except (NotFound, EmptyRecording) as exc:
        if now - ended < NOT_READY_WINDOW:
            retry.defer(session, call, now + NOT_READY_RETRY, "Recording not ready yet; trying again in 5 minutes",
                        step="download", now=now)
            return "deferred"
        if isinstance(exc, NotFound) and retry.past_retention(call, settings.rc_recording_retention_days, now, 1):
            retry.expire(session, call, "Recording not found (HTTP 404) — older than the RingCentral retention period",
                         now=now)
            return "expired"
        retry.record_failure(session, call, "download", exc, now)
        return "failed"
    except RateLimited as exc:
        retry.defer(session, call, now + timedelta(seconds=max(exc.retry_after, 1)),
                    f"RingCentral rate limit; waiting {exc.retry_after:.0f} s", step="download", now=now)
        raise
    except AuthError:
        raise
    except Exception as exc:  # noqa: BLE001 — every other error is retried on schedule
        retry.record_failure(session, call, "download", exc, now)
        return "failed"
    size_kb = path.stat().st_size // 1024
    retry.record_success(session, call, "downloaded", "download", f"Recording downloaded ({size_kb} KB)", now)
    log.info("Downloaded recording for call %s (%s, %d KB)", call.id, mask(call.customer_number), size_kb)
    return "downloaded"


def run_downloads(session: Session, settings: Settings, client: RingCentralClient, *, limit: int = DEFAULT_BATCH,
                  now: datetime | None = None) -> DownloadStats:
    """Expire overdue calls, then download up to ``limit`` due recordings."""
    now = now or utcnow()
    stats = DownloadStats(expired=expire_overdue(session, settings, now))
    session.commit()
    for call in session.scalars(due_calls_query(now, limit)).all():
        try:
            outcome = download_one(session, settings, client, call, now)
        except RateLimited:
            session.commit()
            stats.rate_limited = True
            log.info("RingCentral rate limit while downloading; remaining downloads wait for the next run")
            break
        except AuthError as exc:
            session.rollback()
            stats.auth_failed = True
            stats.errors.append(str(exc))
            break
        session.commit()
        if outcome == "downloaded":
            stats.downloaded += 1
        elif outcome == "deferred":
            stats.deferred += 1
        elif outcome == "expired":
            stats.expired += 1
        else:
            stats.failed += 1
    return stats
