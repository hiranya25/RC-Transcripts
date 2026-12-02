"""Call-log parsing, selection of new calls, poller idempotency/checkpoint, downloader and retries."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import responses
from freezegun import freeze_time
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import retry
from app.calllog import ExtensionInfo, agent_extension_id, is_internal, parse_record
from app.db import Call, CallEvent, Checkpoint, HealthSnapshot, Notification, RcExtension, Run, SelectionRule, make_sessionmaker
from app.pipeline.download import download_one, expire_overdue, run_downloads
from app.pipeline.poll import CHECKPOINT, run_poll, sync_extensions
from app.ringcentral_client import RingCentralClient
from app.timeutil import UTC, utcnow
from tests.rc_helpers import MEDIA, add_call_log, add_extensions, add_recording, add_token, fixture, rc_settings

NOW = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)  # 11:30 IST, a Monday


def _records() -> dict[str, dict[str, Any]]:
    recs = fixture("call_log_page1.json")["records"] + fixture("call_log_page2.json")["records"]
    return {r["id"]: r for r in recs}


@pytest.fixture
def rcs(db_url: str, tmp_path: Path, engine: Any) -> Any:
    return rc_settings(db_url, tmp_path)


@pytest.fixture
def factory(engine: Any) -> Any:
    return make_sessionmaker(engine)


@pytest.fixture
def client(rcs: Any, factory: Any) -> RingCentralClient:
    return RingCentralClient(rcs, factory, sleep=lambda _s: None)


# ---------------------------------------------------------------------------
# parsing (§8)
# ---------------------------------------------------------------------------
def test_parse_inbound() -> None:
    p = parse_record(_records()["CALLINBOUND01"], {"1001": ExtensionInfo("Priya Test", "priya@example.com")})
    v = p.values
    assert v["direction"] == "Inbound" and v["customer_number"] == "+919000011111"
    assert v["agent_extension_id"] == "1001" and v["agent_name"] == "Priya Test" and v["agent_email"] == "priya@example.com"
    assert v["recording_id"] == "700000000001" and v["recording_content_uri"].endswith("/700000000001/content")
    assert v["start_time"] == datetime(2026, 11, 30, 5, 0, tzinfo=UTC) and v["duration_sec"] == 125
    assert v["status"] == "discovered" and v["raw_data"]["id"] == "CALLINBOUND01"
    assert not p.is_internal and p.has_recording


def test_parse_outbound_normalizes_customer() -> None:
    p = parse_record(_records()["CALLOUTBOUND02"])
    assert p.values["customer_number"] == "+919000022222"  # from "09000022222"
    assert p.values["agent_extension_id"] == "1002"
    assert p.values["agent_name"] == "Vikram Test"  # falls back to the party name without the cache
    assert p.values["agent_email"] is None


def test_parse_internal() -> None:
    rec = _records()["CALLINTERNAL03"]
    assert is_internal(rec)
    p = parse_record(rec)
    assert p.is_internal and p.values["customer_number"] is None


def test_parse_multi_leg_uses_legs_for_agent() -> None:
    rec = _records()["CALLMULTILEG04"]
    assert agent_extension_id(rec) == "1000"  # first leg on our side (answered at the front desk)
    p = parse_record(rec)
    assert p.values["customer_number"] == "+919000033333"


def test_parse_missing_recording() -> None:
    p = parse_record(_records()["CALLNOREC05"])
    assert not p.has_recording and p.values["recording_content_uri"] is None and p.values["recording_id"] is None


# ---------------------------------------------------------------------------
# poller
# ---------------------------------------------------------------------------
def _rule(db: Session, **kw: Any) -> SelectionRule:
    rule = SelectionRule(**{"type": "agent", "value": "1001", "direction": "both", "active": True, **kw})
    db.add(rule)
    db.commit()
    return rule


def _poll(engine: Any, factory: Any, rcs: Any, client: RingCentralClient, now: datetime = NOW, **kw: Any) -> Any:
    return run_poll(engine, factory, rcs, client, now=now, **kw)


@responses.activate
def test_poll_stores_and_selects(engine: Any, factory: Any, rcs: Any, client: RingCentralClient, db: Session) -> None:
    priya = _rule(db)  # person rule: Priya, both directions
    kabir = _rule(db, value="1003", direction="inbound")  # via the second leg of the transferred call
    number = _rule(db, type="number", value="+919000022222", direction="inbound")  # outbound call → no match
    _rule(db, type="number", value="+919000022222", direction="outbound", active=False)  # inactive
    add_token(responses)
    add_extensions(responses)
    add_call_log(responses)
    for rec in ("700000000001", "700000000004"):
        add_recording(responses, rec)
    result = _poll(engine, factory, rcs, client, download_limit=0)
    assert result.ok and result.pages == 2 and result.fetched == 6 and result.inserted == 6
    calls = {c.rc_call_id: c for c in db.scalars(select(Call))}
    assert calls["CALLINBOUND01"].status == "selected" and calls["CALLINBOUND01"].selected_by == f"rule:agent:{priya.id}"
    assert calls["CALLINBOUND01"].agent_email == "priya@example.com"  # from the synced extension cache
    assert calls["CALLOUTBOUND02"].status == "not_selected"
    assert calls["CALLINTERNAL03"].status == "skipped"
    assert calls["CALLMULTILEG04"].status == "selected" and calls["CALLMULTILEG04"].selected_by == f"rule:agent:{kabir.id}"
    assert calls["CALLNOREC05"].status == "skipped"
    assert calls["CALLSHORT06"].status == "skipped"
    assert number.id  # exists, simply did not match
    assert db.get(Checkpoint, CHECKPOINT).value == NOW
    assert db.scalar(select(func.count()).select_from(RcExtension)) == 5
    events = db.scalars(select(CallEvent).where(CallEvent.call_id == calls["CALLINTERNAL03"].id)).all()
    assert [e.to_status for e in events] == ["discovered", "skipped"]
    run = db.scalar(select(Run).where(Run.job == "poll"))
    assert run.ok and run.items_processed == 6 and run.finished_at is not None
    assert db.scalar(select(func.count()).select_from(HealthSnapshot)) == 1


@responses.activate
def test_poll_is_idempotent(engine: Any, factory: Any, rcs: Any, client: RingCentralClient, db: Session) -> None:
    _rule(db)
    add_token(responses)
    add_extensions(responses)
    add_call_log(responses)
    first = _poll(engine, factory, rcs, client, download_limit=0)
    add_call_log(responses)
    second = _poll(engine, factory, rcs, client, now=NOW + timedelta(minutes=5), download_limit=0)
    assert first.inserted == 6 and second.inserted == 0 and second.fetched == 6
    assert db.scalar(select(func.count()).select_from(Call)) == 6
    assert db.scalar(select(func.count()).select_from(CallEvent).where(CallEvent.to_status == "discovered")) == 6


@responses.activate
def test_checkpoint_only_after_all_pages(engine: Any, factory: Any, rcs: Any, client: RingCentralClient,
                                         db: Session) -> None:
    db.add(Checkpoint(name=CHECKPOINT, value=NOW - timedelta(hours=1)))
    db.commit()
    add_token(responses)
    add_extensions(responses)
    add_call_log(responses, page2_status=500)
    result = _poll(engine, factory, rcs, client, download_limit=0)
    assert not result.ok and "HTTP 500" in result.error
    db.expire_all()
    assert db.get(Checkpoint, CHECKPOINT).value == NOW - timedelta(hours=1)  # unchanged
    assert db.scalar(select(func.count()).select_from(Call)) == 3  # page 1 kept (idempotent inserts)
    assert not db.scalar(select(Run).where(Run.job == "poll")).ok
    # dateFrom honoured the overlap
    first_get = next(c for c in responses.calls if "call-log" in c.request.url)
    assert "dateFrom=2026-11-30T04%3A30%3A00.000Z" in first_get.request.url


@responses.activate
def test_first_run_looks_back_one_day(engine: Any, factory: Any, rcs: Any, client: RingCentralClient) -> None:
    add_token(responses)
    add_extensions(responses)
    add_call_log(responses)
    _poll(engine, factory, rcs, client, download_limit=0)
    first_get = next(c for c in responses.calls if "call-log" in c.request.url)
    assert "dateFrom=2026-11-29T06%3A00%3A00.000Z" in first_get.request.url


@responses.activate
def test_auth_failure_notifies_and_resolves(engine: Any, factory: Any, rcs: Any, client: RingCentralClient,
                                            db: Session) -> None:
    add_token(responses, status=400)
    result = _poll(engine, factory, rcs, client)
    assert not result.ok
    note = db.scalar(select(Notification).where(Notification.dedupe_key == "auth_failed:ringcentral"))
    assert note.level == "error" and note.resolved_at is None and "RC_JWT" in note.message
    snap = db.scalar(select(HealthSnapshot).order_by(HealthSnapshot.id.desc()))
    assert snap.overall == "red"
    responses.replace(responses.POST, "https://platform.ringcentral.com/restapi/oauth/token",
                      json={"access_token": "OK", "expires_in": 3600})
    add_extensions(responses)
    add_call_log(responses)
    assert _poll(engine, factory, rcs, client, now=NOW + timedelta(minutes=5), download_limit=0).ok
    db.expire_all()
    assert db.scalar(select(Notification).where(Notification.dedupe_key == "auth_failed:ringcentral")).resolved_at


@responses.activate
def test_extension_sync_marks_removed_as_deleted(client: RingCentralClient, db: Session) -> None:
    db.add(RcExtension(extension_id="9999", name="Left the company", status="Enabled"))
    db.commit()
    add_token(responses)
    add_extensions(responses)
    assert sync_extensions(db, client, NOW) == 5
    db.commit()
    assert db.get(RcExtension, "9999").status == "Deleted"
    assert db.get(RcExtension, "1009").status == "Disabled"
    assert db.get(RcExtension, "1001").email == "priya@example.com"


# ---------------------------------------------------------------------------
# downloader (§7.3) and retries (§9)
# ---------------------------------------------------------------------------
def _call(db: Session, rec_id: str = "700000000001", start: datetime | None = None, **kw: Any) -> Call:
    call = Call(rc_call_id=kw.pop("rc_call_id", f"C{rec_id}"), status=kw.pop("status", "selected"),
                direction="Inbound", customer_number="+919000011111", start_time=start or NOW - timedelta(days=1),
                duration_sec=120, recording_content_uri=f"{MEDIA}/{rec_id}/content", next_attempt_at=NOW - timedelta(minutes=1),
                **kw)
    db.add(call)
    db.commit()
    return call


@responses.activate
def test_download_success(rcs: Any, client: RingCentralClient, db: Session) -> None:
    call = _call(db, attempt_count=2, failed_step="download", status="failed")
    add_token(responses)
    add_recording(responses, "700000000001", body=b"audio" * 100)
    stats = run_downloads(db, rcs, client, now=NOW)
    assert stats.downloaded == 1
    db.refresh(call)
    assert call.status == "downloaded" and call.attempt_count == 0 and call.failed_step is None
    assert (rcs.audio_dir / "C700000000001.mp3").read_bytes() == b"audio" * 100


@responses.activate
def test_not_ready_defers_without_counting(rcs: Any, client: RingCentralClient, db: Session) -> None:
    call = _call(db, start=NOW - timedelta(minutes=30))
    add_token(responses)
    add_recording(responses, "700000000001", status=404, body=b"")
    run_downloads(db, rcs, client, now=NOW)
    db.refresh(call)
    assert call.status == "selected" and call.attempt_count == 0
    assert call.next_attempt_at == NOW + timedelta(minutes=5)


@responses.activate
def test_404_old_recording_expires(rcs: Any, client: RingCentralClient, db: Session) -> None:
    call = _call(db, start=NOW - timedelta(days=89, hours=2))
    add_token(responses)
    add_recording(responses, "700000000001", status=404, body=b"")
    stats = run_downloads(db, rcs, client, now=NOW)
    db.refresh(call)
    assert stats.expired == 1 and call.status == "expired"
    note = db.scalar(select(Notification).where(Notification.dedupe_key == f"call_expired:{call.id}"))
    assert note.level == "error" and note.call_id == call.id


@responses.activate
def test_404_mid_age_counts_as_failure(rcs: Any, client: RingCentralClient, db: Session) -> None:
    call = _call(db, start=NOW - timedelta(days=3))
    add_token(responses)
    add_recording(responses, "700000000001", status=404, body=b"")
    run_downloads(db, rcs, client, now=NOW)
    db.refresh(call)
    assert call.status == "failed" and call.failed_step == "download" and call.attempt_count == 1
    assert call.next_attempt_at == NOW + timedelta(minutes=5)


@responses.activate
def test_429_defers_and_stops_batch(rcs: Any, client: RingCentralClient, db: Session) -> None:
    a = _call(db, "1", start=NOW - timedelta(hours=1))
    b = _call(db, "2", start=NOW - timedelta(hours=2))
    add_token(responses)
    add_recording(responses, "1", status=429, body=b"", headers={"Retry-After": "90"})
    stats = run_downloads(db, rcs, client, now=NOW)
    db.refresh(a)
    db.refresh(b)
    assert stats.rate_limited and a.attempt_count == 0 and a.status == "selected"
    assert a.next_attempt_at == NOW + timedelta(seconds=90)
    assert b.next_attempt_at == NOW - timedelta(minutes=1)  # untouched: waits for the next run


@pytest.mark.parametrize("attempt, wait", [(1, timedelta(minutes=5)), (2, timedelta(minutes=15)),
                                            (3, timedelta(hours=1)), (4, timedelta(hours=3)),
                                            (5, timedelta(hours=6)), (12, timedelta(hours=6))])
def test_retry_schedule(attempt: int, wait: timedelta) -> None:
    assert retry.wait_after(attempt) == wait


@responses.activate
def test_failures_follow_schedule_notify_and_resolve(rcs: Any, client: RingCentralClient, db: Session) -> None:
    call = _call(db, start=NOW - timedelta(days=2))
    add_token(responses)
    add_recording(responses, "700000000001", status=503, body=b"")
    with freeze_time(NOW) as frozen:
        for attempt, wait in [(1, 5), (2, 15), (3, 60), (4, 180), (5, 360)]:
            now = utcnow()
            run_downloads(db, rcs, client, now=now)
            db.refresh(call)
            assert call.attempt_count == attempt and call.failed_step == "download"
            assert call.next_attempt_at == now + timedelta(minutes=wait)
            assert "HTTP 503" in call.last_error
            # not due yet → the next batch leaves it alone
            assert run_downloads(db, rcs, client, now=now + timedelta(minutes=1)).failed == 0
            frozen.tick(timedelta(minutes=wait))
        note = db.scalar(select(Notification).where(Notification.dedupe_key == f"call_failed:{call.id}"))
        assert note is not None and note.count == 3 and note.resolved_at is None  # attempts 3, 4, 5
        responses.replace(responses.GET, f"{MEDIA}/700000000001/content", body=b"ok", content_type="audio/mpeg")
        run_downloads(db, rcs, client, now=utcnow())
    db.refresh(call)
    db.refresh(note)
    assert call.status == "downloaded" and call.attempt_count == 0
    assert note.resolved_at is not None


def test_resume_from_failed_step_only(rcs: Any, client: RingCentralClient, db: Session) -> None:
    """A call that failed at Zoho sync is never re-downloaded."""
    _call(db, status="failed", failed_step="zoho_sync", attempt_count=2)
    stats = run_downloads(db, rcs, client, now=NOW)  # no HTTP mocks registered: any request would fail
    assert stats.downloaded == stats.failed == stats.deferred == 0


def test_expire_overdue(rcs: Any, db: Session) -> None:
    old = _call(db, "1", start=NOW - timedelta(days=91))
    old_failed = _call(db, "2", start=NOW - timedelta(days=95), status="failed", failed_step="download")
    transcribing = _call(db, "3", start=NOW - timedelta(days=95), status="downloaded")
    recent = _call(db, "4", start=NOW - timedelta(days=10))
    assert expire_overdue(db, rcs, NOW) == 2
    db.commit()
    assert old.status == old_failed.status == "expired"
    assert transcribing.status == "downloaded" and recent.status == "selected"


@responses.activate
def test_existing_file_is_not_downloaded_again(rcs: Any, client: RingCentralClient, db: Session) -> None:
    call = _call(db)
    rcs.audio_dir.mkdir(parents=True, exist_ok=True)
    (rcs.audio_dir / "C700000000001.mp3").write_bytes(b"already")
    assert download_one(db, rcs, client, call, NOW) == "downloaded"
    assert len(responses.calls) == 0


def test_short_error_redacts() -> None:
    from app.http import ApiError

    msg = retry.short_error(ApiError("Bearer abc.def failed for +91 90000 12345 " + "x" * 400))
    assert "abc.def" not in msg and "90000 12345" not in msg and len(msg) <= 300
    assert retry.short_error(KeyError("k")).startswith("KeyError")


def test_poll_script_refuses_demo_data(tmp_path: Path, db_url: str, engine: Any, db: Session) -> None:
    import subprocess
    import sys

    from app.config import PROJECT_ROOT
    from tests.conftest import fake_env

    db.add(Call(rc_call_id="demo-00001abc", status="synced"))
    db.commit()
    env_file = tmp_path / "t.env"
    env = fake_env(db_url, tmp_path, RC_CLIENT_ID="x", RC_CLIENT_SECRET="y", RC_JWT="z")
    env_file.write_text("\n".join(f"{k}={v}" for k, v in env.items()))
    import os

    run_env = {k: v for k, v in os.environ.items() if k not in env}
    run_env.update({"CALLTX_ENV_FILE": str(env_file), "PYTHONIOENCODING": "utf-8"})
    out = subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "poll.py")], capture_output=True, text=True,
                         encoding="utf-8", env=run_env)
    assert out.returncode == 1 and "demo data" in out.stdout


def test_second_poll_exits_while_first_holds_lock(engine: Any, factory: Any, rcs: Any, client: RingCentralClient,
                                                   db: Session) -> None:
    """PostgreSQL advisory lock (run with --pg-url; SQLite has no cross-process locks)."""
    if engine.dialect.name != "postgresql":
        pytest.skip("advisory locks need PostgreSQL (--pg-url)")
    from app.locks import POLL_LOCK, advisory_lock

    with advisory_lock(engine, POLL_LOCK) as got:
        assert got
        result = _poll(engine, factory, rcs, client)  # no HTTP mocks: it must not even try
    assert result.locked_out and not result.ok
    assert db.scalar(select(func.count()).select_from(Run)) == 0
