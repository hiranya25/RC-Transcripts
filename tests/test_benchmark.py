"""Whisper benchmark and transcriber helpers (Phase 2).

Fast tests use a fake model. Tests marked ``slow`` load the real Whisper
``tiny`` model (downloaded on first use) and run only with ``--run-slow``.
"""

from __future__ import annotations

import json
import struct
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

import pytest

from app import benchmark as bm
from app import transcriber as tx_mod
from app.config import PROJECT_ROOT, WHISPER, ConfigError, load_settings
from app.transcriber import NO_SPEECH, Segment, TranscriptionResult, format_timestamp, format_transcript


@pytest.fixture
def wsettings(tmp_path: Path) -> Any:
    return load_settings({WHISPER}, environ={"WHISPER_MODEL_DIR": str(tmp_path / "models")})


def _result(text: str = "hello there", language: str = "en", duration: float = 60.0, elapsed: float = 20.0,
            task: str = "transcribe") -> TranscriptionResult:
    segs = [Segment(3.2, 5.0, text), Segment(40.0, 42.0, "second part")] if text else []
    return TranscriptionResult(language=language, language_probability=0.93, duration=duration,
                               duration_after_vad=duration - 5, elapsed_seconds=elapsed, task=task, segments=segs)


class FakeTranscriber:
    """Stands in for app.transcriber.Transcriber (no model download)."""

    calls: list[tuple[str, str]] = []

    def __init__(self, settings: Any, model_name: str | None = None, **kw: Any) -> None:
        if model_name == "broken":
            raise RuntimeError("cannot load")
        self.load_seconds = 1.5

    def transcribe(self, path: Path, *, language: str | None = None, task: str = "transcribe",
                   beam_size: int = 5) -> TranscriptionResult:
        FakeTranscriber.calls.append((Path(path).name, task))
        name = Path(path).name
        if name.startswith("corrupt"):
            raise ValueError("Invalid data found when processing input")
        if name.startswith("silence"):
            return _result(text="", language="en", duration=5, elapsed=0.5)
        if name.startswith("hindi"):
            return _result(text="नमस्ते <b>जी</b>", language="hi", task=task)
        return _result(task=task)


@pytest.fixture
def fake_model(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeTranscriber.calls = []
    monkeypatch.setattr(tx_mod, "Transcriber", FakeTranscriber)


def _touch(folder: Path, *names: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for n in names:
        (folder / n).write_bytes(b"x")
        paths.append(folder / n)
    return paths


# --- transcriber helpers ---------------------------------------------------------
def test_format_timestamp() -> None:
    assert format_timestamp(0) == "[00:00:00]"
    assert format_timestamp(63.9) == "[00:01:03]"
    assert format_timestamp(3725) == "[01:02:05]"


def test_format_transcript_layout() -> None:
    body = format_transcript("Call: Inbound · +91XXXXXXXX12 · Agent · 2026-11-30 14:05 IST · 04:32", _result())
    lines = body.splitlines()
    assert lines[0].startswith("Call: Inbound")
    assert lines[1] == "Language: en"
    assert lines[2] == "-" * 40
    assert lines[3] == "[00:00:03] hello there"
    assert lines[4] == "[00:00:40] second part"


def test_empty_transcript_is_success() -> None:
    r = _result(text="")
    assert r.is_empty and NO_SPEECH in format_transcript("h", r)


def test_speed() -> None:
    assert _result(duration=60, elapsed=20).speed == pytest.approx(3.0)
    assert _result(elapsed=0).speed == 0.0


def test_whisper_settings_validation(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="WHISPER_DEVICE"):
        load_settings({WHISPER}, environ={"WHISPER_DEVICE": "tpu"})
    with pytest.raises(ConfigError, match="WHISPER_COMPUTE_TYPE"):
        load_settings({WHISPER}, environ={"WHISPER_COMPUTE_TYPE": "int3"})
    s = load_settings({WHISPER}, environ={"WHISPER_DEVICE": "CUDA", "WHISPER_COMPUTE_TYPE": "float16"})
    assert s.whisper_device == "cuda" and s.whisper_compute_type == "float16"


# --- benchmark ----------------------------------------------------------------------
def test_find_audio_files(tmp_path: Path) -> None:
    _touch(tmp_path, "b.mp3", "a.WAV", "notes.txt", "c.m4a")
    _touch(tmp_path / "sub", "d.ogg")
    names = [p.name for p in bm.find_audio_files(tmp_path)]
    assert names == ["a.WAV", "b.mp3", "c.m4a", "d.ogg"]
    assert len(bm.find_audio_files(tmp_path, limit=2)) == 2


def test_run_model_writes_transcripts(fake_model: None, wsettings: Any, tmp_path: Path) -> None:
    files = _touch(tmp_path / "audio", "call1.mp3", "silence.wav", "corrupt.mp3", "hindi.mp3")
    lines: list[str] = []
    out = tmp_path / "out"
    mr = bm.run_model(wsettings, "medium", files, out, translate=True, progress=lines.append)
    assert mr.error is None and mr.load_seconds == 1.5 and len(mr.files) == 4
    by = {f.file: f for f in mr.files}
    assert by["call1.mp3"].speed == pytest.approx(3.0) and by["call1.mp3"].language == "en"
    assert by["silence.wav"].language == "-" and by["silence.wav"].chars == 0
    assert "Invalid data" in by["corrupt.mp3"].error
    assert by["hindi.mp3"].translate_elapsed is not None  # translated because not English
    assert by["call1.mp3"].translate_elapsed is None
    tdir = out / "transcripts" / "medium"
    assert (tdir / "call1.txt").read_text(encoding="utf-8").splitlines()[3] == "[00:00:03] hello there"
    assert NO_SPEECH in (tdir / "silence.txt").read_text(encoding="utf-8")
    assert (tdir / "hindi.en.txt").is_file()
    # progress lines carry metrics only — never transcript text
    joined = "\n".join(lines)
    assert "hello there" not in joined and "नमस्ते" not in joined
    assert "3.00× real time" in joined


def test_run_model_load_failure(fake_model: None, wsettings: Any, tmp_path: Path) -> None:
    mr = bm.run_model(wsettings, "broken", [], tmp_path, progress=lambda _l: None)
    assert mr.error and "cannot load" in mr.error and mr.files == []


def test_model_result_roundtrip(fake_model: None, wsettings: Any, tmp_path: Path) -> None:
    files = _touch(tmp_path / "a", "x.mp3")
    mr = bm.run_model(wsettings, "small", files, tmp_path / "o", progress=lambda _l: None)
    again = bm.ModelResult.from_dict(json.loads(json.dumps(mr.to_dict())))
    assert again == mr


def test_summarize_and_format(fake_model: None, wsettings: Any, tmp_path: Path) -> None:
    files = _touch(tmp_path / "a", "x.mp3", "y.mp3", "corrupt.mp3", "silence.wav")
    good = bm.run_model(wsettings, "medium", files, tmp_path / "o", progress=lambda _l: None)
    good.peak_rss_mb = 2048
    failed = bm.ModelResult(model="large-v3", error="worker exited with code -9 (killed — probably out of memory)")
    rows = bm.summarize([good, failed])
    medium = rows[0]
    assert medium["files_ok"] == 3 and medium["files_failed"] == 1
    assert medium["audio_seconds"] == pytest.approx(125)
    assert medium["speed"] == pytest.approx(125 / 40.5)
    assert medium["audio_hours_per_day"] == pytest.approx(medium["speed"] * 24)
    assert medium["languages"] == {"en": 2}
    text = bm.format_summary(rows)
    assert "medium" in text and "2.0 GB" in text and "(1 failed)" in text
    assert "large-v3" in text and "FAILED" in text and "out of memory" in text


def test_side_by_side_html_escapes_and_aligns(fake_model: None, wsettings: Any, tmp_path: Path) -> None:
    files = _touch(tmp_path / "a", "hindi.mp3", "silence.wav", "corrupt.mp3")
    results = [bm.run_model(wsettings, m, files, tmp_path / "o", progress=lambda _l: None) for m in ("medium", "large-v3")]
    page = tmp_path / "side.html"
    bm.write_side_by_side(page, results, {"summary_line": "CPU X · 8 logical CPUs"})
    html = page.read_text(encoding="utf-8")
    assert "<b>जी</b>" not in html and "&lt;b&gt;जी&lt;/b&gt;" in html  # transcript text is escaped
    assert html.count("<h2>") == 3
    assert "<th>medium</th><th>large-v3</th>" in html
    assert "<td class='t'>00:00</td>" in html and "<td class='t'>00:30</td>" in html  # 30-second windows
    assert "(no speech detected)" in html
    assert "Invalid data" in html
    assert "delete this folder" in html


def test_write_csv(fake_model: None, wsettings: Any, tmp_path: Path) -> None:
    files = _touch(tmp_path / "a", "x.mp3", "corrupt.mp3")
    mr = bm.run_model(wsettings, "medium", files, tmp_path / "o", progress=lambda _l: None)
    path = tmp_path / "r.csv"
    bm.write_csv(path, [mr])
    rows = path.read_text(encoding="utf-8").splitlines()
    assert rows[0].startswith("file,model,audio_seconds")
    assert rows[1].startswith("x.mp3,medium,60.0,55.0,20.0,3.000,en,0.930,")
    assert "Invalid data" in rows[2]


def test_subprocess_runner(tmp_path: Path) -> None:
    script = tmp_path / "fake_worker.py"
    script.write_text(
        "import json, sys\n"
        "job = json.load(open(sys.argv[2], encoding='utf-8'))\n"
        "if job['model'] == 'crash':\n    sys.exit(3)\n"
        "json.dump({'model': job['model'], 'load_seconds': 2.0, 'files': [{'file': 'a.mp3', 'model': job['model'], "
        "'duration': 10.0, 'elapsed': 5.0}]}, open(job['result_file'], 'w', encoding='utf-8'))\n",
        encoding="utf-8",
    )
    ok = bm.run_model_in_subprocess(script, {"model": "medium"}, tmp_path)
    assert ok.error is None and ok.files[0].speed == pytest.approx(2.0)
    crashed = bm.run_model_in_subprocess(script, {"model": "crash"}, tmp_path)
    assert crashed.error == "worker exited with code 3"
    assert not list(tmp_path.glob("_job-*")) and not list(tmp_path.glob("_result-*"))


def test_system_info(wsettings: Any) -> None:
    info = bm.system_info(wsettings)
    for key in ("cpu_model", "logical_cpus", "ram_total_gb", "gpus", "python", "model_dir_free_gb"):
        assert key in info
    text = bm.format_system_info(info, wsettings, threads=4, compute_type="int8", device="cpu")
    assert "CPU" in text and "RAM" in text and "compute_type=int8" in text
    assert bm.peak_rss_mb() is None or bm.peak_rss_mb() > 0


def test_script_help_and_missing_folder(tmp_path: Path) -> None:
    script = PROJECT_ROOT / "scripts" / "benchmark_whisper.py"
    out = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0 and "--models" in out.stdout and "--download-only" in out.stdout
    empty = tmp_path / "empty"
    empty.mkdir()
    out = subprocess.run([sys.executable, str(script), str(empty)], capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 1 and "No audio files" in out.stdout


# --- real model (slow) ----------------------------------------------------------------
def _silent_wav(path: Path, seconds: float = 2.0, rate: int = 16000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", 0) * int(seconds * rate))
    return path


@pytest.fixture(scope="session")
def model_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Where the slow tests download the 'tiny' model (once per test run)."""
    return tmp_path_factory.mktemp("whisper-models")


@pytest.mark.slow
def test_tiny_model_transcribes_silence(tmp_path: Path, model_dir: Path) -> None:
    settings = load_settings({WHISPER}, environ={"WHISPER_MODEL_DIR": str(model_dir), "WHISPER_MODEL": "tiny"})
    t = tx_mod.Transcriber(settings)
    r = t.transcribe(_silent_wav(tmp_path / "silence.wav"))
    assert r.duration == pytest.approx(2.0, abs=0.1)
    assert r.is_empty and NO_SPEECH in format_transcript("h", r)
    assert r.elapsed_seconds > 0


@pytest.mark.slow
def test_benchmark_script_end_to_end(tmp_path: Path, model_dir: Path) -> None:
    audio = tmp_path / "audio"
    audio.mkdir()
    _silent_wav(audio / "silence.wav")
    out = tmp_path / "out"
    env_note = {"WHISPER_MODEL_DIR": str(model_dir)}
    import os

    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "benchmark_whisper.py"), str(audio), "--models", "tiny",
         "--output", str(out)],
        capture_output=True, text=True, encoding="utf-8", env={**os.environ, **env_note, "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for name in ("side_by_side.html", "results.csv", "summary.txt", "summary.json"):
        assert (out / name).is_file()
    assert (out / "transcripts" / "tiny" / "silence.txt").is_file()
    assert "Summary" in proc.stdout and "tiny" in proc.stdout
