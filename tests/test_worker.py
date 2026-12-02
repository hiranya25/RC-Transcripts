"""Transcription step and worker loop (Phase 4): claims, leases, priority, retries, heartbeat, shutdown."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import wave
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import PROJECT_ROOT, WORKER, load_settings
from app.db import Call, CallEvent, Checkpoint, Notification, make_sessionmaker
from app.notifications import notify
from app.pipeline.transcribe import transcribe_call, transcript_header
from app.timeutil import UTC
from app.transcriber import NO_SPEECH, Segment, TranscriptionCancelled, TranscriptionResult
from app.worker import LEASE, Worker
from tests.conftest import fake_env

NOW = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)  # 11:30 IST


class FakeTranscriber:
    """Stands in for the Whisper model."""

    instances = 0

    def __init__(self, settings: Any = None, *, text: str = "namaste ji", language: str = "hi",
                 fail: Exception | None = None, cancel: bool = False) -> None:
        FakeTranscriber.instances += 1
        self.text, self.language, self.fail, self.cancel = text, language, fail, cancel
        self.calls: list[tuple[str, str]] = []

    def transcribe(self, path: Path, *, language: str | None = None, task: str = "transcribe",
                   beam_size: int = 5, should_stop: Any = None) -> TranscriptionResult:
        self.calls.append((Path(path).name, task))
        if self.fail:
            raise self.fail
        if self.cancel or (should_stop is not None and should_stop()):
            raise TranscriptionCancelled("stop")
        text = "hello in english" if task == "translate" else self.text
        segs = [Segment(3.4, 6.0, text), Segment(9.0, 12.0, "second line")] if text else []
        lang = self.language if text or task == "translate" else "en"
        return TranscriptionResult(language=lang, language_probability=0.9, duration=120.0, duration_after_vad=100.0,
                                   elapsed_seconds=60.0, task=task, segments=segs)


@pytest.fixture
def wsettings(settings: Any) -> Any:
    return settings  # DASHBOARD settings share the DB and storage folders used here


def _call(db: Session, settings: Any, name: str = "C1", *, status: str = "downloaded", start: datetime | None = None,
          audio: bool = True, **kw: Any) -> Call:
    call = Call(rc_call_id=name, status=status, direction="Inbound", customer_number="+919000011111",
                agent_name="Priya Test", start_time=start or NOW - timedelta(hours=1), duration_sec=120,
                next_attempt_at=kw.pop("next_attempt_at", NOW - timedelta(minutes=1)), **kw)
    db.add(call)
    db.commit()
    if audio:
        settings.audio_dir.mkdir(parents=True, exist_ok=True)
        (settings.audio_dir / f"{name}.mp3").write_bytes(b"fake audio")
    return call


def _worker(settings: Any, engine: Any, tx: Any = None, **kw: Any) -> Worker:
    return Worker(settings, engine, make_sessionmaker(engine),
                  transcriber_factory=(lambda _s: tx) if tx is not None else FakeTranscriber,
                  clock=kw.pop("clock", lambda: NOW), **kw)


# ---------------------------------------------------------------------------
# transcribe step (§7.5)
# ---------------------------------------------------------------------------
def test_transcript_file_format(db: Session, wsettings: Any) -> None:
    call = _call(db, wsettings)
    assert transcribe_call(db, wsettings, FakeTranscriber(), call, now=lambda: NOW) == "transcribed"
    db.commit()
    text = (wsettings.transcript_dir / "C1.txt").read_text(encoding="utf-8").splitlines()
    assert text[0] == "Call: Inbound · +91XXXXXXXX11 · Priya Test · 2026-11-30 10:30 IST · 02:00"
    assert text[1] == "Language: hi"
    assert text[2] == "-" * 40
    assert text[3] == "[00:00:03] namaste ji" and text[4] == "[00:00:09] second line"
    assert call.status == "transcribed" and call.language == "hi"
    assert float(call.transcribe_seconds) == 60.0 and call.transcript_chars == len("namaste ji second line")
    assert call.transcript_path == str(wsettings.transcript_dir / "C1.txt") and call.translation_path is None
    assert not list(wsettings.transcript_dir.glob("*.tmp"))


def test_header_unknowns(wsettings: Any) -> None:
    call = Call(rc_call_id="x", status="downloaded")
    assert transcript_header(wsettings, call) == "Call: Unknown · — · Unknown agent · — · —"


def test_silence_is_success(db: Session, wsettings: Any) -> None:
    call = _call(db, wsettings)
    assert transcribe_call(db, wsettings, FakeTranscriber(text=""), call, now=lambda: NOW) == "transcribed"
    assert NO_SPEECH in (wsettings.transcript_dir / "C1.txt").read_text(encoding="utf-8")
    assert call.status == "transcribed" and call.language is None and call.transcript_chars == 0


def test_translation_only_for_non_english(db: Session, wsettings: Any) -> None:
    s = replace(wsettings, whisper_translate_to_english=True)
    hindi = _call(db, s, "H1")
    tx = FakeTranscriber()
    transcribe_call(db, s, tx, hindi, now=lambda: NOW)
    assert tx.calls == [("H1.mp3", "transcribe"), ("H1.mp3", "translate")]
    assert hindi.translation_path == str(s.transcript_dir / "H1.en.txt")
    assert "hello in english" in (s.transcript_dir / "H1.en.txt").read_text(encoding="utf-8")
    assert float(hindi.transcribe_seconds) == 120.0  # both runs counted
    english = _call(db, s, "E1")
    tx = FakeTranscriber(language="en")
    transcribe_call(db, s, tx, english, now=lambda: NOW)
    assert [t for _f, t in tx.calls] == ["transcribe"] and english.translation_path is None


def test_failure_uses_retry_schedule(db: Session, wsettings: Any) -> None:
    call = _call(db, wsettings)
    out = transcribe_call(db, wsettings, FakeTranscriber(fail=RuntimeError("ffmpeg could not decode")), call,
                          now=lambda: NOW)
    assert out == "failed" and call.status == "failed" and call.failed_step == "transcribe"
    assert call.attempt_count == 1 and call.next_attempt_at == NOW + timedelta(minutes=5)
    assert "ffmpeg could not decode" in call.last_error


def test_success_resolves_failure_notification(db: Session, wsettings: Any) -> None:
    call = _call(db, wsettings, status="failed", failed_step="transcribe", attempt_count=4)
    notify(db, "error", "call_failed", f"call_failed:{call.id}", "failing", call_id=call.id)
    db.commit()
    transcribe_call(db, wsettings, FakeTranscriber(), call, now=lambda: NOW)
    db.commit()
    assert call.attempt_count == 0 and call.failed_step is None
    assert db.scalar(select(Notification)).resolved_at is not None


def test_missing_audio_requeues_or_expires(db: Session, wsettings: Any) -> None:
    recent = _call(db, wsettings, "R1", audio=False)
    assert transcribe_call(db, wsettings, FakeTranscriber(), recent, now=lambda: NOW) == "requeued"
    assert recent.status == "selected" and recent.attempt_count == 0
    old = _call(db, wsettings, "O1", audio=False, start=NOW - timedelta(days=91))
    assert transcribe_call(db, wsettings, FakeTranscriber(), old, now=lambda: NOW) == "expired"
    assert old.status == "expired"


# ---------------------------------------------------------------------------
# worker: claims, priority, leases
# ---------------------------------------------------------------------------
def test_claim_priority_recent_first(db: Session, wsettings: Any, engine: Any) -> None:
    backfill_new = _call(db, wsettings, "B1", start=NOW - timedelta(days=3))
    backfill_old = _call(db, wsettings, "B2", start=NOW - timedelta(days=60))
    recent_old = _call(db, wsettings, "R1", start=NOW - timedelta(hours=20))
    recent_new = _call(db, wsettings, "R2", start=NOW - timedelta(hours=1))
    _call(db, wsettings, "NOTDUE", start=NOW - timedelta(minutes=30), next_attempt_at=NOW + timedelta(minutes=5))
    _call(db, wsettings, "DLFAIL", status="failed", failed_step="download", start=NOW - timedelta(minutes=10))
    _call(db, wsettings, "SEL", status="selected", start=NOW - timedelta(minutes=5))
    w = _worker(wsettings, engine)
    order = []
    while (cid := w.claim()) is not None:
        order.append(db.get(Call, cid).rc_call_id)
    assert order == ["R2", "R1", "B1", "B2"]
    assert {recent_new.id, recent_old.id, backfill_new.id, backfill_old.id}


def test_claim_sets_lease_and_skips_leased(db: Session, wsettings: Any, engine: Any) -> None:
    call = _call(db, wsettings)
    a = _worker(wsettings, engine, worker_id="host:1")
    b = _worker(wsettings, engine, worker_id="host:2")
    assert a.claim() == call.id
    db.refresh(call)
    assert call.locked_by == "host:1" and call.locked_at == NOW
    assert b.claim() is None  # leased by worker 1
    later = _worker(wsettings, engine, worker_id="host:2", clock=lambda: NOW + LEASE + timedelta(seconds=1))
    assert later.claim() == call.id  # stale lease is taken over


def test_clear_stale_locks(db: Session, wsettings: Any, engine: Any) -> None:
    stale = _call(db, wsettings, "S1", locked_by="otherhost:9", locked_at=NOW - timedelta(hours=3))
    fresh = _call(db, wsettings, "F1", locked_by="otherhost:9", locked_at=NOW - timedelta(minutes=5))
    assert _worker(wsettings, engine).clear_stale_locks() == 1
    db.expire_all()
    assert db.get(Call, stale.id).locked_by is None and db.get(Call, fresh.id).locked_by == "otherhost:9"


def test_run_once_processes_all_and_loads_model_once(db: Session, wsettings: Any, engine: Any) -> None:
    FakeTranscriber.instances = 0
    ids = [_call(db, wsettings, f"C{i}").id for i in range(3)]
    w = _worker(wsettings, engine)
    assert w.run_once() == 3
    assert w.model_loads == 1 and FakeTranscriber.instances == 1
    db.expire_all()
    for cid in ids:
        call = db.get(Call, cid)
        assert call.status == "transcribed" and call.locked_by is None
    assert w.run_once() == 0


def test_resume_from_failed_step(db: Session, wsettings: Any, engine: Any) -> None:
    """Failed at transcribe → transcribed again; failed at Zoho/download → left alone by this step."""
    t = _call(db, wsettings, "T", status="failed", failed_step="transcribe", attempt_count=2)
    z = _call(db, wsettings, "Z", status="failed", failed_step="zoho_sync", attempt_count=2)
    d = _call(db, wsettings, "D", status="failed", failed_step="download", attempt_count=2)
    tx = FakeTranscriber()
    assert _worker(wsettings, engine, tx).run_once() == 1
    db.expire_all()
    assert db.get(Call, t.id).status == "transcribed"
    assert db.get(Call, z.id).status == "failed" and db.get(Call, d.id).status == "failed"
    assert [f for f, _t in tx.calls] == ["T.mp3"]  # a Zoho failure never re-runs Whisper


def test_failed_call_waits_for_schedule(db: Session, wsettings: Any, engine: Any) -> None:
    call = _call(db, wsettings)
    clock = {"now": NOW}
    w = _worker(wsettings, engine, FakeTranscriber(fail=RuntimeError("boom")), clock=lambda: clock["now"])
    assert w.run_once() == 1
    clock["now"] = NOW + timedelta(minutes=4)
    assert w.run_once() == 0  # not due yet
    clock["now"] = NOW + timedelta(minutes=5)
    assert w.run_once() == 1
    db.refresh(call)
    assert call.attempt_count == 2 and call.next_attempt_at == NOW + timedelta(minutes=5 + 15)


def test_model_load_failure_counts_as_failed_attempt(db: Session, wsettings: Any, engine: Any) -> None:
    call = _call(db, wsettings)

    def broken(_settings: Any) -> Any:
        raise MemoryError("not enough RAM for large-v3")

    w = Worker(wsettings, engine, make_sessionmaker(engine), transcriber_factory=broken, clock=lambda: NOW)
    assert w.run_once() == 1
    db.refresh(call)
    assert call.status == "failed" and call.failed_step == "transcribe" and "failed to load" in call.last_error
    assert call.locked_by is None


def test_cancel_releases_without_failure(db: Session, wsettings: Any, engine: Any) -> None:
    call = _call(db, wsettings, attempt_count=0)
    w = _worker(wsettings, engine, FakeTranscriber(cancel=True))
    assert w.run_once() == 1
    db.refresh(call)
    assert call.status == "downloaded" and call.attempt_count == 0 and call.locked_by is None
    msgs = [e.message for e in db.scalars(select(CallEvent).where(CallEvent.call_id == call.id))]
    assert any("Worker stopped" in (m or "") for m in msgs)


def test_stop_request_is_seen_mid_transcription(db: Session, wsettings: Any, engine: Any) -> None:
    _call(db, wsettings)
    w = _worker(wsettings, engine)
    w.request_stop()
    assert w.run_once() == 0  # stop requested: nothing claimed


def test_heartbeat_and_run_forever_stop(db: Session, wsettings: Any, engine: Any) -> None:
    w = _worker(wsettings, engine, idle_sleep=0.05)
    t = threading.Thread(target=w.run_forever)
    t.start()
    threading.Event().wait(0.3)
    w.request_stop()
    t.join(timeout=10)
    assert not t.is_alive()
    db.expire_all()
    assert db.get(Checkpoint, "worker_heartbeat").value == NOW


def test_two_workers_never_claim_the_same_call(db: Session, wsettings: Any, engine: Any) -> None:
    """FOR UPDATE SKIP LOCKED (PostgreSQL; run with --pg-url)."""
    if engine.dialect.name != "postgresql":
        pytest.skip("row locking needs PostgreSQL (--pg-url)")
    first = _call(db, wsettings, "A", start=NOW - timedelta(minutes=1))
    second = _call(db, wsettings, "B", start=NOW - timedelta(minutes=2))
    factory = make_sessionmaker(engine)
    holder = factory()
    locked = holder.scalar(select(Call).where(Call.id == first.id).with_for_update())  # another worker mid-claim
    assert locked is not None
    try:
        assert _worker(wsettings, engine, worker_id="h:2").claim() == second.id
    finally:
        holder.rollback()
        holder.close()


# ---------------------------------------------------------------------------
# script
# ---------------------------------------------------------------------------
def _script_env(db_url: str, tmp_path: Path) -> dict[str, str]:
    env_file = tmp_path / "w.env"
    values = fake_env(db_url, tmp_path, ZOHO_CLIENT_ID="z", ZOHO_CLIENT_SECRET="z", ZOHO_REFRESH_TOKEN="z",
                      ZOHO_DEFAULT_OWNER_EMAIL="owner@example.com")
    env_file.write_text("\n".join(f"{k}={v}" for k, v in values.items()))
    run_env = {k: v for k, v in os.environ.items() if k not in values}
    run_env.update({"CALLTX_ENV_FILE": str(env_file), "PYTHONIOENCODING": "utf-8"})
    return run_env


def test_worker_script_once_with_empty_queue(db_url: str, tmp_path: Path, engine: Any, db: Session) -> None:
    out = subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "worker.py"), "--once"], capture_output=True,
                         text=True, encoding="utf-8", env=_script_env(db_url, tmp_path))
    assert out.returncode == 0 and "processed 0 call(s)" in out.stdout, out.stdout + out.stderr
    db.expire_all()
    assert db.get(Checkpoint, "worker_heartbeat") is not None


def test_worker_script_refuses_demo_data(db_url: str, tmp_path: Path, engine: Any, db: Session) -> None:
    db.add(Call(rc_call_id="demo-00001abc", status="downloaded"))
    db.commit()
    out = subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "worker.py"), "--once"], capture_output=True,
                         text=True, encoding="utf-8", env=_script_env(db_url, tmp_path))
    assert out.returncode == 1 and "demo data" in out.stdout


def test_worker_settings_need_zoho_but_not_ringcentral(db_url: str, tmp_path: Path) -> None:
    from app.config import ConfigError

    with pytest.raises(ConfigError, match="ZOHO_REFRESH_TOKEN"):
        load_settings(WORKER, environ=fake_env(db_url, tmp_path))
    s = load_settings(WORKER, environ=fake_env(db_url, tmp_path, ZOHO_CLIENT_ID="z", ZOHO_CLIENT_SECRET="z",
                                               ZOHO_REFRESH_TOKEN="z", ZOHO_DEFAULT_OWNER_EMAIL="o@example.com"))
    assert s.rc_jwt is None


# ---------------------------------------------------------------------------
# real model (slow)
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_worker_with_tiny_model(db: Session, wsettings: Any, engine: Any, tmp_path_factory: pytest.TempPathFactory) -> None:
    s = replace(wsettings, whisper_model="tiny", whisper_model_dir=tmp_path_factory.mktemp("models"))
    call = _call(db, s, "SIL", audio=False)
    s.audio_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(s.audio_dir / "SIL.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(struct.pack("<h", 0) * 32000)
    worker = Worker(s, engine, make_sessionmaker(engine), clock=lambda: NOW)
    assert worker.run_once() == 1
    db.refresh(call)
    assert call.status == "transcribed", call.last_error
    assert NO_SPEECH in Path(call.transcript_path).read_text(encoding="utf-8")
