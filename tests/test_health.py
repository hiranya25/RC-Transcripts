"""Health checks and the system notifications they raise and resolve (§10, §11)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.calls import record_event
from app.db import Call, Checkpoint, HealthSnapshot, Notification, RcExtension, Run, SelectionRule
from app.health import run_health_checks
from app.timeutil import UTC

MONDAY = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)
SUNDAY = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)


def _note(db: Session, key: str) -> Notification | None:
    return db.scalar(select(Notification).where(Notification.dedupe_key == key))


def test_snapshot_contents(db: Session, settings: Any) -> None:
    db.add(Checkpoint(name="worker_heartbeat", value=MONDAY - timedelta(seconds=20)))
    db.commit()
    snap = run_health_checks(db, settings, poll_ok=True, rc_token_ok=True, new_calls=3, now=MONDAY)
    db.commit()
    names = {c["name"]: c for c in snap.data["checks"]}
    assert {"ringcentral_token", "zoho_token", "last_poll", "worker_heartbeat", "backlog", "disk", "load",
            "transcription_speed"} <= set(names)
    assert names["worker_heartbeat"]["status"] == "ok"
    assert "queue" in snap.data["metrics"] and "disk_free_gb" in snap.data["metrics"]
    assert snap.overall in ("green", "amber")


def test_poller_stale(db: Session, settings: Any) -> None:
    db.add(Run(job="poll", started_at=MONDAY - timedelta(minutes=45), finished_at=MONDAY - timedelta(minutes=45), ok=True))
    db.commit()
    run_health_checks(db, settings, poll_ok=False, now=MONDAY)
    db.commit()
    assert _note(db, "poller_stale").resolved_at is None
    snap = db.scalar(select(HealthSnapshot))
    assert snap.overall == "red"
    run_health_checks(db, settings, poll_ok=True, new_calls=1, now=MONDAY + timedelta(minutes=5))
    db.commit()
    assert _note(db, "poller_stale").resolved_at is not None


def test_recent_failure_is_not_stale_yet(db: Session, settings: Any) -> None:
    db.add(Run(job="poll", started_at=MONDAY - timedelta(minutes=10), finished_at=MONDAY - timedelta(minutes=10), ok=True))
    db.commit()
    run_health_checks(db, settings, poll_ok=False, now=MONDAY)
    assert _note(db, "poller_stale") is None


def test_backlog_old(db: Session, settings: Any) -> None:
    call = Call(rc_call_id="B1", status="failed", failed_step="download", start_time=MONDAY - timedelta(days=1))
    db.add(call)
    db.flush()
    record_event(db, call, from_status="discovered", to_status="selected", at=MONDAY - timedelta(hours=13))
    db.commit()
    run_health_checks(db, settings, poll_ok=True, new_calls=1, now=MONDAY)
    assert _note(db, "backlog_old").resolved_at is None
    call.status = "synced"
    db.commit()
    run_health_checks(db, settings, poll_ok=True, new_calls=1, now=MONDAY)
    assert _note(db, "backlog_old").resolved_at is not None


def test_disk_low(db: Session, settings: Any) -> None:
    run_health_checks(db, replace(settings, min_free_disk_gb=10**9), poll_ok=True, new_calls=1, now=MONDAY)
    assert _note(db, "disk_low").resolved_at is None
    run_health_checks(db, replace(settings, min_free_disk_gb=0), poll_ok=True, new_calls=1, now=MONDAY)
    assert _note(db, "disk_low").resolved_at is not None


def test_no_calls_only_on_working_days(db: Session, settings: Any) -> None:
    db.add(Call(rc_call_id="OLD", status="synced", created_at=MONDAY - timedelta(days=2)))
    db.commit()
    run_health_checks(db, settings, poll_ok=True, new_calls=0, now=SUNDAY + timedelta(hours=10))
    assert _note(db, "no_calls") is None  # Sunday in IST
    run_health_checks(db, settings, poll_ok=True, new_calls=0, now=MONDAY)
    assert _note(db, "no_calls").resolved_at is None
    run_health_checks(db, settings, poll_ok=True, new_calls=2, now=MONDAY + timedelta(minutes=5))
    assert _note(db, "no_calls").resolved_at is not None


@pytest.mark.parametrize("status, expect", [("Disabled", True), ("Enabled", False)])
def test_rule_inactive_for_disabled_extension(db: Session, settings: Any, status: str, expect: bool) -> None:
    db.add(RcExtension(extension_id="1009", name="Meera", status=status))
    rule = SelectionRule(type="agent", value="1009", label="Meera", direction="both", active=True,
                         created_at=MONDAY - timedelta(days=2))
    db.add(rule)
    db.commit()
    run_health_checks(db, settings, poll_ok=True, new_calls=1, now=MONDAY)
    note = _note(db, f"rule_inactive:{rule.id}")
    assert (note is not None and note.resolved_at is None) is expect


def test_rule_idle_for_30_days(db: Session, settings: Any) -> None:
    rule = SelectionRule(type="number", value="+919000011111", direction="both", active=True,
                         created_at=MONDAY - timedelta(days=40))
    db.add(rule)
    db.commit()
    run_health_checks(db, settings, poll_ok=True, new_calls=1, now=MONDAY)
    assert "30 days" in _note(db, f"rule_inactive:{rule.id}").message
    db.add(Call(rc_call_id="M1", status="selected", selected_by=rule.selected_by_tag, start_time=MONDAY - timedelta(days=1)))
    db.commit()
    run_health_checks(db, settings, poll_ok=True, new_calls=1, now=MONDAY)
    assert _note(db, f"rule_inactive:{rule.id}").resolved_at is not None


def test_transcription_speed(db: Session, settings: Any) -> None:
    call = Call(rc_call_id="T1", status="transcribed", duration_sec=600, transcribe_seconds=300)
    db.add(call)
    db.flush()
    record_event(db, call, from_status="downloaded", to_status="transcribed", at=MONDAY - timedelta(hours=1))
    db.commit()
    snap = run_health_checks(db, settings, poll_ok=True, new_calls=1, now=MONDAY)
    assert snap.data["metrics"]["transcription_speed"] == 2.0
