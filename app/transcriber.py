"""faster-whisper wrapper (CLAUDE.md §7.5).

The model is loaded **once** per :class:`Transcriber` (one per worker process)
and reused for every file. The same options are used by the Phase 2 benchmark
and by the production worker, so benchmark numbers match real behaviour:
``vad_filter=True``, ``beam_size=5``, language from ``WHISPER_LANGUAGE``
(empty = auto-detect).

Transcript text must never be logged (§13) — only metrics.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.config import Settings

log = logging.getLogger(__name__)

NO_SPEECH = "(no speech detected)"
SEPARATOR = "-" * 40


class TranscriptionCancelled(Exception):
    """Stopped on request (worker shutting down); the call is released, not failed."""


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    text: str


@dataclass
class TranscriptionResult:
    """Output of one transcription run (``task`` = transcribe or translate)."""

    language: str
    language_probability: float
    duration: float  # audio length in seconds
    duration_after_vad: float  # speech left after the voice-activity filter
    elapsed_seconds: float  # wall-clock time spent transcribing
    task: str = "transcribe"
    segments: list[Segment] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(s.text for s in self.segments).strip()

    @property
    def is_empty(self) -> bool:
        return not self.text

    @property
    def speed(self) -> float:
        """Audio seconds per wall-clock second (2.0 = twice as fast as real time)."""
        return self.duration / self.elapsed_seconds if self.elapsed_seconds > 0 else 0.0


class Transcriber:
    """Holds one loaded Whisper model. Create once per process and reuse."""

    def __init__(
        self,
        settings: Settings,
        model_name: str | None = None,
        *,
        device: str | None = None,
        compute_type: str | None = None,
        cpu_threads: int | None = None,
    ) -> None:
        from faster_whisper import WhisperModel  # heavy import: only in worker/benchmark processes

        self.settings = settings
        self.model_name = model_name or settings.whisper_model
        self.device = device or settings.whisper_device
        self.compute_type = compute_type or settings.whisper_compute_type
        self.cpu_threads = cpu_threads or settings.whisper_cpu_threads
        settings.whisper_model_dir.mkdir(parents=True, exist_ok=True)
        started = time.perf_counter()
        self.model: Any = WhisperModel(
            self.model_name,
            device=self.device,
            compute_type=self.compute_type,
            cpu_threads=self.cpu_threads,
            download_root=str(settings.whisper_model_dir),
        )
        self.load_seconds = time.perf_counter() - started
        log.info(
            "Loaded Whisper model %s (device=%s, compute=%s, threads=%s) in %.1f s",
            self.model_name, self.device, self.compute_type, self.cpu_threads, self.load_seconds,
        )

    def transcribe(
        self,
        audio_path: str | Path,
        *,
        language: str | None = None,
        task: str = "transcribe",
        beam_size: int = 5,
        should_stop: Callable[[], bool] | None = None,
    ) -> TranscriptionResult:
        """Transcribe (or translate to English) one audio file.

        ``language=None`` uses ``WHISPER_LANGUAGE``; empty means auto-detect.
        ``should_stop`` is checked between segments; when it returns True the
        run is abandoned with :class:`TranscriptionCancelled`.
        """
        if language is None:
            language = self.settings.whisper_language or None
        started = time.perf_counter()
        segments_iter, info = self.model.transcribe(
            str(audio_path),
            language=language or None,
            task=task,
            vad_filter=True,
            beam_size=beam_size,
        )
        # the generator does the actual work — consume it inside the timer
        segments = []
        for s in segments_iter:
            if should_stop is not None and should_stop():
                raise TranscriptionCancelled("stopped before the transcription finished")
            segments.append(Segment(float(s.start), float(s.end), s.text.strip()))
        elapsed = time.perf_counter() - started
        return TranscriptionResult(
            language=info.language,
            language_probability=float(info.language_probability or 0.0),
            duration=float(info.duration or 0.0),
            duration_after_vad=float(getattr(info, "duration_after_vad", info.duration) or 0.0),
            elapsed_seconds=elapsed,
            task=task,
            segments=[s for s in segments if s.text],
        )


def format_timestamp(seconds: float) -> str:
    """``63.4`` → ``[00:01:03]``."""
    total = int(seconds)
    return f"[{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}]"


def format_transcript(header: str, result: TranscriptionResult) -> str:
    """Transcript file body in the §7.5 layout::

        <header line>
        Language: hi
        ----------------------------------------
        [00:00:03] text...
    """
    lines = [header, f"Language: {result.language}", SEPARATOR]
    if result.is_empty:
        lines.append(NO_SPEECH)
    else:
        lines.extend(f"{format_timestamp(s.start)} {s.text}" for s in result.segments)
    return "\n".join(lines) + "\n"
