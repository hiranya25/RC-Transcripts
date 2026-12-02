"""The always-on worker loop (CLAUDE.md §7.4).

* Claims the next due call with ``SELECT … FOR UPDATE SKIP LOCKED`` and a lease
  (``locked_by`` / ``locked_at``, stale after 2 h), so several workers never
  process the same call.
* Priority: calls from the last 24 h first (newest first), then older/backfill calls.
* Runs the next step for the call's status: ``downloaded`` → transcribe;
  ``transcribed`` → Zoho sync (then cleanup inline); a failed call resumes at its
  ``failed_step`` (transcribe / zoho_sync / attachment / cleanup).
* Loads the Whisper model once per process (lazily, on the first call).
* Heartbeat (checkpoint ``worker_heartbeat``) every 30 s from a background thread,
  so a long transcription never looks like a dead worker.
* SIGTERM / Ctrl+C: stop between segments, release the call (not counted as a
  failure) and exit.
* Start-up: clear leases older than 2 h, and leases left by dead workers on this host.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app import retry
from app.calls import record_event
from app.config import Settings
from app.db import Call, Checkpoint
from app.pipeline.transcribe import transcribe_call
from app.pipeline.zoho_sync import cleanup_call, sync_call
from app.timeutil import utcnow
from app.transcriber import TranscriptionCancelled

log = logging.getLogger(__name__)

LEASE = timedelta(hours=2)
RECENT = timedelta(hours=24)
IDLE_SLEEP = 10.0
HEARTBEAT_EVERY = 30.0
HEARTBEAT = "worker_heartbeat"


ZOHO_STEPS = ("zoho_sync", "attachment")


def transcribe_due_condition():  # type: ignore[no-untyped-def]
    """Calls whose next step is transcription."""
    return or_(Call.status == "downloaded", and_(Call.status == "failed", Call.failed_step == "transcribe"))


def zoho_due_condition():  # type: ignore[no-untyped-def]
    """Calls whose next step is Zoho sync, attachment retry or cleanup."""
    return or_(
        Call.status == "transcribed",
        and_(Call.status == "failed", Call.failed_step.in_(ZOHO_STEPS + ("cleanup",))),
    )


def next_step(call: Call) -> str | None:
    """transcribe | zoho | cleanup | None for the call's current state."""
    if call.status == "downloaded" or (call.status == "failed" and call.failed_step == "transcribe"):
        return "transcribe"
    if call.status == "transcribed" or (call.status == "failed" and call.failed_step in ZOHO_STEPS):
        return "zoho"
    if call.status == "failed" and call.failed_step == "cleanup":
        return "cleanup"
    return None


def _pid_alive(pid: int) -> bool:
    if os.name != "posix":
        return True  # cannot check cheaply; rely on the 2-hour lease
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Worker:
    """Processes due calls one at a time until asked to stop."""

    def __init__(
        self,
        settings: Settings,
        engine: Engine,
        session_factory: sessionmaker[Session],
        *,
        transcriber_factory: Callable[[Settings], Any] | None = None,
        zoho_client: Any = None,
        worker_id: str | None = None,
        idle_sleep: float = IDLE_SLEEP,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.session_factory = session_factory
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.idle_sleep = idle_sleep
        self.clock = clock
        self.stop_event = threading.Event()
        self._transcriber: Any = None
        self._transcriber_factory = transcriber_factory
        self.model_loads = 0
        self._heartbeat_thread: threading.Thread | None = None
        if zoho_client is None and "zoho" in settings.components:
            from app.zoho_client import ZohoClient

            zoho_client = ZohoClient(settings, session_factory)
        self.zoho = zoho_client  # None → Zoho steps are not claimed

    # ------------------------------------------------------------- control --
    def request_stop(self, *_args: Any) -> None:
        if not self.stop_event.is_set():
            log.info("Stop requested; finishing up")
        self.stop_event.set()

    def should_stop(self) -> bool:
        return self.stop_event.is_set()

    def install_signal_handlers(self) -> None:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)

    # -------------------------------------------------------------- leases --
    def clear_stale_locks(self) -> int:
        """Release leases older than 2 h, and leases of dead workers on this host."""
        now = self.clock()
        cleared = 0
        with self.session_factory() as s:
            result = s.execute(
                update(Call).where(Call.locked_by.is_not(None), Call.locked_at < now - LEASE)
                .values(locked_by=None, locked_at=None)
            )
            cleared += int(result.rowcount or 0)
            host = socket.gethostname()
            for call in s.scalars(select(Call).where(Call.locked_by.like(f"{host}:%"))):
                pid_text = (call.locked_by or "").rsplit(":", 1)[-1]
                if call.locked_by != self.worker_id and pid_text.isdigit() and not _pid_alive(int(pid_text)):
                    call.locked_by = None
                    call.locked_at = None
                    cleared += 1
            s.commit()
        if cleared:
            log.info("Released %d stale call lease(s)", cleared)
        return cleared

    def claim(self) -> int | None:
        """Lease the next due call; returns its id (or None when nothing is due)."""
        now = self.clock()
        with self.session_factory() as s:
            stmt = (
                select(Call)
                .where(
                    or_(transcribe_due_condition(), zoho_due_condition()) if self.zoho is not None
                    else transcribe_due_condition(),
                    Call.next_attempt_at <= now,
                    or_(Call.locked_by.is_(None), Call.locked_at < now - LEASE),
                )
                .order_by(case((Call.start_time >= now - RECENT, 0), else_=1), Call.start_time.desc(), Call.id.desc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            call = s.scalar(stmt)
            if call is None:
                s.rollback()
                return None
            call.locked_by = self.worker_id
            call.locked_at = now
            s.commit()
            return call.id

    def release(self, session: Session, call: Call) -> None:
        if call.locked_by == self.worker_id:
            call.locked_by = None
            call.locked_at = None

    # ----------------------------------------------------------- heartbeat --
    def heartbeat(self) -> None:
        with self.session_factory() as s:
            row = s.get(Checkpoint, HEARTBEAT) or Checkpoint(name=HEARTBEAT)
            row.value = self.clock()
            s.add(row)
            s.commit()

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.heartbeat()
            except Exception:  # noqa: BLE001 — a DB hiccup must not kill the worker
                log.exception("Heartbeat failed")
            self.stop_event.wait(HEARTBEAT_EVERY)

    def start_heartbeat(self) -> None:
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, name="heartbeat", daemon=True)
        self._heartbeat_thread.start()

    # ---------------------------------------------------------- processing --
    def transcriber(self) -> Any:
        """The Whisper model, loaded once per process."""
        if self._transcriber is None:
            if self._transcriber_factory is None:
                from app.transcriber import Transcriber

                self._transcriber_factory = Transcriber
            self.model_loads += 1
            self._transcriber = self._transcriber_factory(self.settings)
        return self._transcriber

    def process(self, call_id: int) -> str:
        """Run the next step for a leased call, then release the lease."""
        with self.session_factory() as s:
            call = s.get(Call, call_id)
            if call is None:
                return "missing"
            step = next_step(call)
            try:
                if step == "zoho" and self.zoho is not None:
                    outcome = sync_call(s, self.settings, self.zoho, call, now=self.clock)
                    call = s.get(Call, call_id)
                elif step == "cleanup":
                    outcome = cleanup_call(s, self.settings, call, self.clock())
                elif step != "transcribe":
                    outcome = "skipped"  # changed since it was claimed
                else:
                    try:
                        tx = self.transcriber()
                    except Exception as exc:  # noqa: BLE001 — e.g. model download failed / out of memory
                        retry.record_failure(s, call, "transcribe", f"Whisper model failed to load: {retry.short_error(exc)}",
                                             self.clock())
                        outcome = "failed"
                    else:
                        outcome = transcribe_call(s, self.settings, tx, call, should_stop=self.should_stop, now=self.clock)
            except TranscriptionCancelled:
                s.rollback()
                call = s.get(Call, call_id)
                record_event(s, call, from_status=call.status, to_status=call.status, step="transcribe",
                             message="Worker stopped during transcription; the call will be picked up again",
                             at=self.clock())
                outcome = "cancelled"
            self.release(s, call)
            s.commit()
            return outcome

    def run_once(self, max_calls: int | None = None) -> int:
        """Process due calls until the queue is empty (or ``max_calls``). Returns how many were processed."""
        done = 0
        while not self.should_stop() and (max_calls is None or done < max_calls):
            call_id = self.claim()
            if call_id is None:
                break
            outcome = self.process(call_id)
            done += 1
            if outcome == "cancelled":
                break
        return done

    def run_forever(self) -> None:
        """Main loop for the systemd service."""
        log.info("Worker %s starting (model %s, device %s, %s threads)", self.worker_id, self.settings.whisper_model,
                 self.settings.whisper_device, self.settings.whisper_cpu_threads)
        self.clear_stale_locks()
        self.start_heartbeat()
        try:
            while not self.should_stop():
                try:
                    processed = self.run_once()
                except Exception:  # noqa: BLE001 — keep the service alive; the error is logged
                    log.exception("Worker loop error")
                    processed = 0
                if not processed:
                    self.stop_event.wait(self.idle_sleep)
        finally:
            self.stop_event.set()
            if self._heartbeat_thread is not None:
                self._heartbeat_thread.join(timeout=5)
            log.info("Worker %s stopped", self.worker_id)
