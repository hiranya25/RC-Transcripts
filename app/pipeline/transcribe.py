"""Transcribe a downloaded call (CLAUDE.md §7.5).

Writes ``TRANSCRIPT_DIR/<rc_call_id>.txt``::

    Call: Inbound · +91XXXXXXXX12 · Agent Name · 2026-11-30 14:05 IST · 04:32
    Language: hi
    ----------------------------------------
    [00:00:03] text...

plus ``<rc_call_id>.en.txt`` when WHISPER_TRANSLATE_TO_ENGLISH=true and the call
is not in English. Saves language, transcribe_seconds and transcript_chars and
moves the call to ``transcribed``. Silence is a success ("(no speech detected)").
Transcript text is never logged.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.orm import Session

from app import retry
from app.calls import set_status
from app.config import Settings
from app.db import Call
from app.phone import mask
from app.storage import audio_path, file_base
from app.timeutil import format_duration, format_local, utcnow
from app.transcriber import TranscriptionCancelled, TranscriptionResult, format_transcript

log = logging.getLogger(__name__)


def transcript_header(settings: Settings, call: Call) -> str:
    """``Call: Inbound · +91XXXXXXXX12 · Agent Name · 2026-11-30 14:05 IST · 04:32``"""
    return " · ".join([
        f"Call: {call.direction or 'Unknown'}",
        mask(call.customer_number),
        call.agent_name or "Unknown agent",
        format_local(call.start_time, settings.tz, "%Y-%m-%d %H:%M"),
        format_duration(call.duration_sec),
    ])


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def transcribe_call(
    session: Session,
    settings: Settings,
    transcriber: Any,
    call: Call,
    *,
    should_stop: Callable[[], bool] | None = None,
    now: Callable[[], datetime] = utcnow,
) -> str:
    """Run the transcribe step for one call. Returns an outcome keyword. Caller commits.

    Raises :class:`TranscriptionCancelled` if ``should_stop`` asks to stop.
    """
    audio = audio_path(settings, call)
    if audio is None:
        if retry.past_retention(call, settings.rc_recording_retention_days, now()):
            retry.expire(session, call, "Audio file missing and the recording is past the RingCentral retention period",
                         now=now())
            return "expired"
        call.attempt_count = 0
        call.failed_step = None
        call.next_attempt_at = now()
        set_status(session, call, "selected", step="transcribe",
                   message="Audio file missing on the server; it will be downloaded again", at=now())
        return "requeued"

    try:
        result: TranscriptionResult = transcriber.transcribe(audio, should_stop=should_stop)
        translation: TranscriptionResult | None = None
        if settings.whisper_translate_to_english and not result.is_empty and result.language != "en":
            translation = transcriber.transcribe(audio, task="translate", language=result.language,
                                                 should_stop=should_stop)
        header = transcript_header(settings, call)
        base = settings.transcript_dir / file_base(call)
        transcript_file = base.with_name(base.name + ".txt")
        _write_atomic(transcript_file, format_transcript(header, result))
        translation_file = None
        if translation is not None:
            translation_file = base.with_name(base.name + ".en.txt")
            _write_atomic(translation_file, format_transcript(header + " · English translation", translation))
    except TranscriptionCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 — every error is retried on the §9 schedule
        retry.record_failure(session, call, "transcribe", exc, now())
        log.warning("Transcription failed for call %s: %s", call.id, call.last_error)
        return "failed"

    spent = result.elapsed_seconds + (translation.elapsed_seconds if translation else 0.0)
    call.language = None if result.is_empty else result.language
    call.transcribe_seconds = round(spent, 1)
    call.transcript_chars = len(result.text)
    call.transcript_path = str(transcript_file)
    call.translation_path = str(translation_file) if translation_file else None
    detail = "no speech detected" if result.is_empty else f"{result.language}, {result.speed:.1f}× real time"
    retry.record_success(session, call, "transcribed", "transcribe",
                         f"Transcribed in {spent:.0f} s ({detail})" + (" + English translation" if translation else ""),
                         now())
    log.info("Transcribed call %s (%s): %s audio in %.0f s (%s)", call.id, mask(call.customer_number),
             format_duration(result.duration), spent, detail)
    return "transcribed"
