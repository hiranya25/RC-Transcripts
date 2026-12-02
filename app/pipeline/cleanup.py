"""Daily cleanup (CLAUDE.md §7.7), run by the catch-up job.

* transcript files older than TRANSCRIPT_LOCAL_RETENTION_DAYS (the copy in Zoho stays) —
  except for calls not yet synced to Zoho, whose transcript is still needed;
* audio files of calls that no longer need them (synced / expired / unknown), and
  leftover ``.part`` downloads, older than a day;
* ``runs`` older than 90 days; resolved notifications older than 30 days.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Call, Notification, Run
from app.storage import _UNSAFE
from app.timeutil import UTC, utcnow

log = logging.getLogger(__name__)

RUNS_KEEP = timedelta(days=90)
RESOLVED_NOTIFICATIONS_KEEP = timedelta(days=30)
STRAY_AUDIO_AGE = timedelta(days=1)
#: statuses whose audio is still needed by a later step
AUDIO_NEEDED = ("selected", "downloaded", "failed", "discovered")


@dataclass
class CleanupStats:
    transcripts_deleted: int = 0
    audio_deleted: int = 0
    runs_deleted: int = 0
    notifications_deleted: int = 0


def _base(rc_call_id: str) -> str:
    return _UNSAFE.sub("_", rc_call_id)[:120]  # same naming as app.storage.file_base


def _mtime(path) -> datetime:  # type: ignore[no-untyped-def]
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def daily_cleanup(session: Session, settings: Settings, now: datetime | None = None) -> CleanupStats:
    """Delete old local files and old rows. Caller commits."""
    now = now or utcnow()
    stats = CleanupStats()

    folder = settings.transcript_dir
    cutoff = now - timedelta(days=settings.transcript_local_retention_days)
    unsynced = {_base(c) for (c,) in session.execute(
        select(Call.rc_call_id).where(Call.status.in_(("transcribed", "failed"))))}
    if folder.is_dir():
        for path in folder.glob("*.txt"):
            try:
                if path.name.split(".", 1)[0] in unsynced:
                    continue
                if _mtime(path) < cutoff:
                    path.unlink()
                    stats.transcripts_deleted += 1
            except OSError:
                log.warning("Could not delete old transcript %s", path.name)

    audio = settings.audio_dir
    if audio.is_dir():
        needed_bases = {_base(c) for (c,) in session.execute(
            select(Call.rc_call_id).where(Call.status.in_(AUDIO_NEEDED)))}
        for path in audio.iterdir():
            try:
                if not path.is_file() or now - _mtime(path) < STRAY_AUDIO_AGE:
                    continue
                if path.suffix == ".part" or path.stem not in needed_bases:
                    path.unlink()
                    stats.audio_deleted += 1
            except OSError:
                log.warning("Could not delete old audio %s", path.name)

    stats.runs_deleted = int(session.execute(delete(Run).where(Run.started_at < now - RUNS_KEEP)).rowcount or 0)
    stats.notifications_deleted = int(session.execute(
        delete(Notification).where(Notification.resolved_at.is_not(None),
                                   Notification.resolved_at < now - RESOLVED_NOTIFICATIONS_KEEP)
    ).rowcount or 0)
    return stats
