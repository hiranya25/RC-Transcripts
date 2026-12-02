"""Health checks, stored in the ``health`` table for the dashboard (CLAUDE.md §10, §11).

Run by the poller after every poll. Also raises / auto-resolves the system
notifications: ``poller_stale``, ``backlog_old``, ``disk_low``, ``no_calls`` and
``rule_inactive:<rule_id>``.
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import notifications
from app.config import Settings
from app.db import (
    PENDING_STATUSES,
    STATUSES,
    Call,
    CallEvent,
    Checkpoint,
    HealthSnapshot,
    OAuthToken,
    RcExtension,
    Run,
    SelectionRule,
)
from app.timeutil import humanize_ago, utcnow

POLLER_STALE_AFTER = timedelta(minutes=30)
WORKER_STALE_AFTER = timedelta(minutes=10)
BACKLOG_LIMIT = timedelta(hours=12)
NO_CALLS_AFTER = timedelta(hours=24)
RULE_IDLE_AFTER = timedelta(days=30)
KEEP_SNAPSHOTS = 500
ACTIVE_EXTENSION_STATUSES = {"Enabled"}


def _check(name: str, label: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "label": label, "status": status, "detail": detail}


def _checkpoint(session: Session, name: str) -> datetime | None:
    row = session.get(Checkpoint, name)
    return row.value if row else None


def last_successful_poll(session: Session) -> datetime | None:
    return session.scalar(select(func.max(Run.finished_at)).where(Run.job == "poll", Run.ok.is_(True)))


def oldest_pending_selection(session: Session) -> datetime | None:
    """When the longest-waiting pending call was selected (first 'selected' event)."""
    return session.scalar(
        select(func.min(CallEvent.at))
        .join(Call, Call.id == CallEvent.call_id)
        .where(Call.status.in_(("selected", "downloaded", "transcribed", "failed")), CallEvent.to_status == "selected")
    )


def transcription_speed(session: Session, now: datetime) -> float | None:
    """Audio minutes per wall-clock minute over calls transcribed in the last 24 h."""
    since = now - timedelta(hours=24)
    transcribed_ids = select(CallEvent.call_id).where(CallEvent.to_status == "transcribed", CallEvent.at >= since)
    audio, spent = session.execute(
        select(func.sum(Call.duration_sec), func.sum(Call.transcribe_seconds)).where(
            Call.id.in_(transcribed_ids), Call.transcribe_seconds.is_not(None)
        )
    ).one()
    if not audio or not spent:
        return None
    return float(audio) / float(spent)


def _token_check(session: Session, provider: str, label: str, now: datetime, ok: bool | None) -> dict[str, str]:
    if ok is False:
        return _check(f"{provider}_token", label, "fail", "Sign-in failed — see notifications")
    row = session.get(OAuthToken, provider)
    if row is None or row.expires_at is None:
        return _check(f"{provider}_token", label, "ok" if ok else "unknown",
                      "Signed in this run" if ok else "Not used yet")
    left = row.expires_at - now
    if left.total_seconds() <= 0:
        return _check(f"{provider}_token", label, "ok" if ok else "unknown", "Cached token expired; renewed when needed")
    return _check(f"{provider}_token", label, "ok", f"Valid, expires in {int(left.total_seconds() // 60)} min")


def _rule_checks(session: Session, now: datetime) -> list[dict[str, Any]]:
    """Raise/resolve ``rule_inactive:<id>`` notifications; returns problems found."""
    problems = []
    rules = session.scalars(select(SelectionRule)).all()
    for rule in rules:
        key = f"rule_inactive:{rule.id}"
        reason = None
        if not rule.active:
            notifications.resolve(session, key, now=now)
            continue
        if rule.type == "agent":
            ext = session.get(RcExtension, rule.value)
            if ext is None and session.scalar(select(func.count()).select_from(RcExtension)):
                reason = "the extension no longer exists in RingCentral"
            elif ext is not None and ext.status and ext.status not in ACTIVE_EXTENSION_STATUSES:
                reason = f"the extension is {ext.status.lower()} in RingCentral"
        if reason is None and rule.created_at and now - rule.created_at > RULE_IDLE_AFTER:
            last = session.scalar(select(func.max(Call.start_time)).where(Call.selected_by == rule.selected_by_tag))
            if last is None or now - last > RULE_IDLE_AFTER:
                reason = "it matched no calls in the last 30 days"
        name = rule.label or rule.value
        if reason:
            notifications.notify(session, "info", "rule_inactive", key, f"Rule #{rule.id} ({name}): {reason}.", now=now)
            problems.append({"rule_id": rule.id, "reason": reason})
        else:
            notifications.resolve(session, key, now=now)
    return problems


def run_health_checks(
    session: Session,
    settings: Settings,
    *,
    poll_ok: bool | None = None,
    rc_token_ok: bool | None = None,
    new_calls: int | None = None,
    now: datetime | None = None,
) -> HealthSnapshot:
    """Compute every check, update notifications and store a snapshot. Caller commits."""
    now = now or utcnow()
    checks: list[dict[str, str]] = []

    # --- tokens ---------------------------------------------------------------
    checks.append(_token_check(session, "ringcentral", "RingCentral token", now, rc_token_ok))
    checks.append(_token_check(session, "zoho", "Zoho token", now, None))

    # --- poller -----------------------------------------------------------------
    last_poll = now if poll_ok else last_successful_poll(session)
    if poll_ok:
        notifications.resolve(session, "poller_stale", now=now)
        checks.append(_check("last_poll", "Last poll", "ok", "just now"))
    else:
        stale = last_poll is None or now - last_poll > POLLER_STALE_AFTER
        if stale:
            notifications.notify(session, "warning", "poller_stale", "poller_stale",
                                 f"No successful RingCentral poll since {humanize_ago(last_poll, now)}.", now=now)
        checks.append(_check("last_poll", "Last poll", "fail" if stale else "warn",
                             f"Last success {humanize_ago(last_poll, now)}"))

    # --- worker -----------------------------------------------------------------
    heartbeat = _checkpoint(session, "worker_heartbeat")
    if heartbeat is None:
        checks.append(_check("worker_heartbeat", "Worker heartbeat", "unknown", "Worker has not run yet"))
    else:
        late = now - heartbeat > WORKER_STALE_AFTER
        checks.append(_check("worker_heartbeat", "Worker heartbeat", "warn" if late else "ok", humanize_ago(heartbeat, now)))

    # --- queue / backlog --------------------------------------------------------
    queue = {s: 0 for s in STATUSES}
    for status, count in session.execute(select(Call.status, func.count()).group_by(Call.status)):
        queue[status] = int(count)
    oldest = oldest_pending_selection(session)
    if oldest is not None and now - oldest > BACKLOG_LIMIT:
        hours = int((now - oldest).total_seconds() // 3600)
        notifications.notify(session, "warning", "backlog_old", "backlog_old",
                             f"Oldest pending selected call has been waiting {hours} h (limit 12 h).", now=now)
        checks.append(_check("backlog", "Oldest pending call", "warn", f"waiting {hours} h (warning after 12 h)"))
    else:
        notifications.resolve(session, "backlog_old", now=now)
        detail = f"waiting {humanize_ago(oldest, now).replace(' ago', '')}" if oldest else "queue is empty"
        checks.append(_check("backlog", "Oldest pending call", "ok", detail))

    # --- disk ---------------------------------------------------------------------
    disk_free = disk_total = None
    try:
        probe = settings.audio_dir if settings.audio_dir.exists() else settings.project_root
        usage = shutil.disk_usage(probe)
        disk_free, disk_total = usage.free / 1024**3, usage.total / 1024**3
    except OSError:
        pass
    if disk_free is None:
        checks.append(_check("disk", "Free disk", "unknown", "could not read disk usage"))
    elif disk_free < settings.min_free_disk_gb:
        notifications.notify(session, "warning", "disk_low", "disk_low",
                             f"Free disk space is {disk_free:.1f} GB (minimum {settings.min_free_disk_gb} GB).", now=now)
        checks.append(_check("disk", "Free disk", "warn", f"{disk_free:.1f} GB free (minimum {settings.min_free_disk_gb} GB)"))
    else:
        notifications.resolve(session, "disk_low", now=now)
        checks.append(_check("disk", "Free disk", "ok", f"{disk_free:.1f} GB free"))

    # --- load -----------------------------------------------------------------------
    load = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    cpus = os.cpu_count() or 1
    if load:
        status = "warn" if load[1] > cpus * 1.5 else "ok"
        checks.append(_check("load", "CPU load", status, f"{load[0]:.2f} on {cpus} cores"))
    else:
        checks.append(_check("load", "CPU load", "unknown", "not available on this OS"))

    # --- transcription speed ------------------------------------------------------
    speed = transcription_speed(session, now)
    checks.append(_check("transcription_speed", "Transcription speed",
                         "ok" if speed is None or speed >= 1 else "warn",
                         f"{speed:.1f}× real time (24 h)" if speed else "no transcriptions in the last 24 h"))

    # --- no new calls on a working day -----------------------------------------------
    last_new = session.scalar(select(func.max(Call.created_at)))
    weekday = now.astimezone(settings.tz).weekday()  # Mon=0 … Sun=6
    if new_calls:
        notifications.resolve(session, "no_calls", now=now)
    elif weekday != 6 and (last_new is None or now - last_new > NO_CALLS_AFTER) and poll_ok:
        notifications.notify(session, "warning", "no_calls", "no_calls",
                             "No new recorded calls found for 24 hours on a working day.", now=now)

    # --- rules ------------------------------------------------------------------------
    _rule_checks(session, now)

    statuses = [c["status"] for c in checks]
    overall = "red" if "fail" in statuses else ("amber" if "warn" in statuses else "green")
    snapshot = HealthSnapshot(
        checked_at=now,
        overall=overall,
        data={
            "checks": checks,
            "metrics": {
                "queue": queue,
                "pending": {s: queue[s] for s in PENDING_STATUSES},
                "oldest_pending_selected_at": oldest.isoformat() if oldest else None,
                "disk_free_gb": round(disk_free, 1) if disk_free is not None else None,
                "disk_total_gb": round(disk_total, 1) if disk_total is not None else None,
                "load_avg": [round(x, 2) for x in load] if load else None,
                "cpu_count": cpus,
                "transcription_speed": round(speed, 2) if speed else None,
                "whisper_model": settings.whisper_model,
                "last_poll": last_poll.isoformat() if last_poll else None,
                "worker_heartbeat": heartbeat.isoformat() if heartbeat else None,
            },
        },
    )
    session.add(snapshot)
    _prune_snapshots(session)
    return snapshot


def _prune_snapshots(session: Session) -> None:
    cutoff_id = session.scalar(
        select(HealthSnapshot.id).order_by(HealthSnapshot.id.desc()).offset(KEEP_SNAPSHOTS).limit(1)
    )
    if cutoff_id is not None:
        session.query(HealthSnapshot).filter(HealthSnapshot.id <= cutoff_id).delete(synchronize_session=False)
