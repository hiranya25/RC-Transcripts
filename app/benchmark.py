"""Whisper benchmark (Phase 2 go/no-go): speed, language detection and output per model.

Used by ``scripts/benchmark_whisper.py``. Each model is run in its own child
process so its peak memory is measured cleanly and freed before the next model.
Transcript text is written only to the output folder — never printed or logged.
"""

from __future__ import annotations

import csv
import html
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from app.config import Settings
from app.timeutil import format_duration

AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".webm", ".mp4", ".aac", ".wma", ".amr"}
DEFAULT_MODELS = ("large-v3", "large-v3-turbo", "medium")
BUCKET_SECONDS = 30


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------
@dataclass
class FileResult:
    file: str
    model: str
    duration: float = 0.0
    duration_after_vad: float = 0.0
    elapsed: float = 0.0
    language: str = ""
    language_probability: float = 0.0
    chars: int = 0
    segments: list[dict[str, Any]] = field(default_factory=list)
    translate_elapsed: float | None = None
    error: str | None = None

    @property
    def speed(self) -> float:
        return self.duration / self.elapsed if self.elapsed > 0 else 0.0


@dataclass
class ModelResult:
    model: str
    device: str = ""
    compute_type: str = ""
    threads: int = 0
    load_seconds: float = 0.0
    peak_rss_mb: float | None = None
    files: list[FileResult] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModelResult":
        files = [FileResult(**f) for f in data.get("files", [])]
        return cls(**{**data, "files": files})


def find_audio_files(folder: Path, limit: int | None = None) -> list[Path]:
    """Audio files under ``folder`` (recursive), sorted by name."""
    files = sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS)
    return files[:limit] if limit else files


def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "file"


# ---------------------------------------------------------------------------
# running one model (inside the child process)
# ---------------------------------------------------------------------------
def run_model(
    settings: Settings,
    model: str,
    files: Iterable[Path],
    out_dir: Path,
    *,
    language: str | None = None,
    beam_size: int = 5,
    device: str | None = None,
    compute_type: str | None = None,
    threads: int | None = None,
    translate: bool = False,
    progress: Callable[[str], None] = print,
) -> ModelResult:
    """Load ``model`` once and transcribe every file. Writes ``transcripts/<model>/<file>.txt``."""
    from app.transcriber import Transcriber, format_transcript

    result = ModelResult(
        model=model,
        device=device or settings.whisper_device,
        compute_type=compute_type or settings.whisper_compute_type,
        threads=threads or settings.whisper_cpu_threads,
    )
    try:
        tx = Transcriber(settings, model, device=device, compute_type=compute_type, cpu_threads=threads)
    except Exception as exc:  # noqa: BLE001 — report and let the next model run
        result.error = f"model failed to load: {type(exc).__name__}: {str(exc)[:300]}"
        progress(f"  ✗ {result.error}")
        result.peak_rss_mb = peak_rss_mb()
        return result
    result.load_seconds = tx.load_seconds
    progress(f"  model loaded in {tx.load_seconds:.1f} s")

    tdir = out_dir / "transcripts" / safe_name(model)
    tdir.mkdir(parents=True, exist_ok=True)
    for path in files:
        fr = FileResult(file=path.name, model=model)
        try:
            r = tx.transcribe(path, language=language, beam_size=beam_size)
            fr.duration, fr.duration_after_vad, fr.elapsed = r.duration, r.duration_after_vad, r.elapsed_seconds
            # Whisper still "detects" a language in silence — don't count that
            fr.language, fr.language_probability = ("-", 0.0) if r.is_empty else (r.language, r.language_probability)
            fr.chars = len(r.text)
            fr.segments = [{"start": s.start, "end": s.end, "text": s.text} for s in r.segments]
            header = (f"File: {path.name} · Model: {model} · {format_duration(r.duration)} · "
                      f"took {r.elapsed_seconds:.1f} s ({r.speed:.2f}× real time)")
            (tdir / f"{safe_name(path.stem)}.txt").write_text(format_transcript(header, r), encoding="utf-8")
            if translate and r.language != "en" and not r.is_empty:
                t = tx.transcribe(path, language=language or r.language, task="translate", beam_size=beam_size)
                fr.translate_elapsed = t.elapsed_seconds
                (tdir / f"{safe_name(path.stem)}.en.txt").write_text(format_transcript(header, t), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            fr.error = f"{type(exc).__name__}: {str(exc)[:300]}"
        result.files.append(fr)
        progress(format_file_line(fr))
    result.peak_rss_mb = peak_rss_mb()
    return result


def format_file_line(fr: FileResult) -> str:
    if fr.error:
        return f"  ✗ {fr.file}: {fr.error}"
    extra = f" · translate {fr.translate_elapsed:.0f} s" if fr.translate_elapsed is not None else ""
    return (f"  {fr.file:<40.40} audio {format_duration(fr.duration):>8}  took {format_duration(fr.elapsed):>8}  "
            f"{fr.speed:5.2f}× real time  lang={fr.language or '?'} ({fr.language_probability:.2f}){extra}")


# ---------------------------------------------------------------------------
# orchestration (parent process)
# ---------------------------------------------------------------------------
def run_model_in_subprocess(script: Path, job: dict[str, Any], job_dir: Path) -> ModelResult:
    """Run one model in a fresh Python process; returns its results."""
    name = safe_name(job["model"])
    job_file = job_dir / f"_job-{name}.json"
    result_file = job_dir / f"_result-{name}.json"
    job = {**job, "result_file": str(result_file)}
    job_file.write_text(json.dumps(job), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(script), "--worker", str(job_file)], check=False)
    job_file.unlink(missing_ok=True)
    if result_file.is_file():
        data = json.loads(result_file.read_text(encoding="utf-8"))
        result_file.unlink(missing_ok=True)
        return ModelResult.from_dict(data)
    hint = " (killed — probably out of memory)" if proc.returncode in (-9, 137) else ""
    return ModelResult(model=job["model"], error=f"worker exited with code {proc.returncode}{hint}")


def summarize(results: list[ModelResult]) -> list[dict[str, Any]]:
    """One summary row per model."""
    rows = []
    for mr in results:
        ok = [f for f in mr.files if not f.error]
        audio = sum(f.duration for f in ok)
        elapsed = sum(f.elapsed for f in ok)
        speed = audio / elapsed if elapsed > 0 else 0.0
        langs = Counter(f.language for f in ok if f.language and f.language != "-")
        rows.append({
            "model": mr.model,
            "files_ok": len(ok),
            "files_failed": len(mr.files) - len(ok),
            "audio_seconds": audio,
            "elapsed_seconds": elapsed,
            "speed": speed,
            "audio_hours_per_day": speed * 24,
            "load_seconds": mr.load_seconds,
            "peak_rss_mb": mr.peak_rss_mb,
            "languages": dict(langs.most_common()),
            "error": mr.error,
        })
    return rows


def format_summary(rows: list[dict[str, Any]]) -> str:
    head = f"{'Model':<18} {'Files':>5} {'Audio':>9} {'Took':>9} {'Speed':>7} {'Load':>6} {'Peak RAM':>9}  {'Audio h/day*':>12}  Languages"
    lines = [head, "-" * len(head)]
    for r in rows:
        if r["error"] and not r["files_ok"]:
            lines.append(f"{r['model']:<18} FAILED: {r['error']}")
            continue
        ram = f"{r['peak_rss_mb'] / 1024:.1f} GB" if r["peak_rss_mb"] else "—"
        langs = ", ".join(f"{k}×{v}" for k, v in r["languages"].items()) or "—"
        failed = f" ({r['files_failed']} failed)" if r["files_failed"] else ""
        lines.append(
            f"{r['model']:<18} {r['files_ok']:>5} {format_duration(r['audio_seconds']):>9} "
            f"{format_duration(r['elapsed_seconds']):>9} {r['speed']:6.2f}× {r['load_seconds']:5.0f}s {ram:>9}  "
            f"{r['audio_hours_per_day']:11.1f}h  {langs}{failed}"
        )
    lines.append("")
    lines.append("Speed = audio length ÷ time taken (1.0× = real time; higher is faster).")
    lines.append("* Audio h/day = how many hours of recordings ONE worker could transcribe in 24 h at this speed.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# outputs
# ---------------------------------------------------------------------------
def write_csv(path: Path, results: list[ModelResult]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["file", "model", "audio_seconds", "speech_seconds_after_vad", "elapsed_seconds", "speed",
                    "language", "language_probability", "characters", "translate_seconds", "error"])
        for mr in results:
            for f in mr.files:
                w.writerow([f.file, f.model, f"{f.duration:.1f}", f"{f.duration_after_vad:.1f}", f"{f.elapsed:.1f}",
                            f"{f.speed:.3f}", f.language, f"{f.language_probability:.3f}", f.chars,
                            "" if f.translate_elapsed is None else f"{f.translate_elapsed:.1f}", f.error or ""])


def _bucket_text(segments: list[dict[str, Any]], start: float, end: float) -> str:
    return " ".join(s["text"] for s in segments if start <= s["start"] < end).strip()


def write_side_by_side(path: Path, results: list[ModelResult], system: dict[str, Any] | None = None) -> None:
    """HTML page: for every file, one column per model, rows per 30-second window."""
    models = [mr for mr in results if mr.files]
    files: list[str] = []
    for mr in models:
        for f in mr.files:
            if f.file not in files:
                files.append(f.file)
    by_key = {(f.file, mr.model): f for mr in models for f in mr.files}
    e = html.escape
    out = [
        "<!doctype html><html><head><meta charset='utf-8'><title>Whisper benchmark — side by side</title>",
        "<style>body{font-family:system-ui,'Segoe UI',sans-serif;margin:24px;color:#1e293b;background:#f6f6f3}"
        "h1{color:#1e355e}h2{color:#1e355e;margin-top:2.5rem;border-top:4px solid #fed700;padding-top:.6rem}"
        "table{border-collapse:collapse;width:100%;background:#fff;margin:.6rem 0}"
        "th,td{border:1px solid #e2e8f0;padding:6px 8px;vertical-align:top;text-align:left;font-size:14px}"
        "th{background:#fafaf8;color:#64748b;font-size:12px;text-transform:uppercase;letter-spacing:.04em}"
        "td.t{white-space:nowrap;color:#64748b;font-family:monospace}.err{color:#b42318}.muted{color:#64748b}"
        ".note{background:#fbf6e1;border:1px solid #f0e2a6;padding:.6rem .8rem;border-radius:8px}</style></head><body>",
        "<h1>Whisper benchmark — side by side</h1>",
        "<p class='note'>Contains transcripts of real calls. Keep it on the server and delete this folder when you "
        "have chosen a model.</p>",
    ]
    if system:
        out.append("<p class='muted'>" + e(system.get("summary_line", "")) + "</p>")
    for name in files:
        out.append(f"<h2>{e(name)}</h2>")
        out.append("<table><tr><th>Model</th><th>Audio</th><th>Took</th><th>Speed</th><th>Language</th>"
                   "<th>Characters</th></tr>")
        for mr in models:
            f = by_key.get((name, mr.model))
            if f is None:
                continue
            if f.error:
                out.append(f"<tr><td>{e(mr.model)}</td><td colspan='5' class='err'>{e(f.error)}</td></tr>")
                continue
            out.append(
                f"<tr><td>{e(mr.model)}</td><td>{format_duration(f.duration)}</td><td>{format_duration(f.elapsed)}</td>"
                f"<td>{f.speed:.2f}×</td><td>{e(f.language)} ({f.language_probability:.2f})</td><td>{f.chars}</td></tr>"
            )
        out.append("</table>")
        cols = [mr for mr in models if (name, mr.model) in by_key and not by_key[(name, mr.model)].error]
        if not cols:
            continue
        length = max(by_key[(name, mr.model)].duration for mr in cols)
        out.append("<table><tr><th>Time</th>" + "".join(f"<th>{e(mr.model)}</th>" for mr in cols) + "</tr>")
        start = 0.0
        any_row = False
        while start < max(length, 1):
            cells = [_bucket_text(by_key[(name, mr.model)].segments, start, start + BUCKET_SECONDS) for mr in cols]
            if any(cells):
                any_row = True
                out.append(f"<tr><td class='t'>{format_duration(start)}</td>"
                           + "".join(f"<td>{e(c)}</td>" for c in cells) + "</tr>")
            start += BUCKET_SECONDS
        if not any_row:
            out.append(f"<tr><td colspan='{len(cols) + 1}' class='muted'>(no speech detected)</td></tr>")
        out.append("</table>")
    out.append("</body></html>")
    path.write_text("\n".join(out), encoding="utf-8")


# ---------------------------------------------------------------------------
# system information (stdlib only)
# ---------------------------------------------------------------------------
def peak_rss_mb() -> float | None:
    """Peak resident memory of this process in MB."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

            counters = PMC()
            counters.cb = ctypes.sizeof(PMC)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
            if kernel32.K32GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return counters.PeakWorkingSetSize / 1024 / 1024
            return None
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak / 1024 / 1024 if sys.platform == "darwin" else peak / 1024
    except Exception:  # noqa: BLE001
        return None


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _memory_gb() -> tuple[float | None, float | None]:
    meminfo = _read("/proc/meminfo")
    if meminfo:
        vals = {m.group(1): int(m.group(2)) for m in re.finditer(r"^(\w+):\s+(\d+) kB", meminfo, re.M)}
        total, avail = vals.get("MemTotal"), vals.get("MemAvailable")
        return (total / 1024 / 1024 if total else None, avail / 1024 / 1024 if avail else None)
    if os.name == "nt":
        try:
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            return ms.ullTotalPhys / 1024**3, ms.ullAvailPhys / 1024**3
        except Exception:  # noqa: BLE001
            pass
    return None, None


def _cpu_model() -> str:
    cpuinfo = _read("/proc/cpuinfo")
    m = re.search(r"^model name\s*:\s*(.+)$", cpuinfo, re.M)
    if m:
        return m.group(1).strip()
    if os.name == "nt":
        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    return platform.processor() or "unknown"


def _physical_cores() -> int | None:
    cpuinfo = _read("/proc/cpuinfo")
    if not cpuinfo:
        return None
    pairs = set()
    for block in cpuinfo.split("\n\n"):
        phys = re.search(r"^physical id\s*:\s*(\d+)", block, re.M)
        core = re.search(r"^core id\s*:\s*(\d+)", block, re.M)
        if phys and core:
            pairs.add((phys.group(1), core.group(1)))
    return len(pairs) or None


def _cpu_flags() -> list[str]:
    m = re.search(r"^flags\s*:\s*(.+)$", _read("/proc/cpuinfo"), re.M)
    if not m:
        return []
    flags = set(m.group(1).split())
    return [f for f in ("avx", "avx2", "avx512f", "avx512_vnni", "avx_vnni", "fma") if f in flags]


def _gpus() -> list[str]:
    names: list[str] = []
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=15)
            names = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return names


def system_info(settings: Settings) -> dict[str, Any]:
    """CPU, RAM, GPU and library versions (no secrets)."""
    total, avail = _memory_gb()
    info: dict[str, Any] = {
        "os": f"{platform.system()} {platform.release()}",
        "distro": "",
        "python": platform.python_version(),
        "cpu_model": _cpu_model(),
        "logical_cpus": os.cpu_count(),
        "physical_cores": _physical_cores(),
        "cpu_flags": _cpu_flags(),
        "ram_total_gb": total,
        "ram_available_gb": avail,
        "load_avg": list(os.getloadavg()) if hasattr(os, "getloadavg") else None,
        "gpus": _gpus(),
        "cuda_devices": None,
        "faster_whisper": None,
        "ctranslate2": None,
        "model_dir": str(settings.whisper_model_dir),
        "model_dir_free_gb": None,
    }
    m = re.search(r'^PRETTY_NAME="?([^"\n]+)"?', _read("/etc/os-release"), re.M)
    if m:
        info["distro"] = m.group(1)
    try:
        import ctranslate2

        info["ctranslate2"] = ctranslate2.__version__
        info["cuda_devices"] = ctranslate2.get_cuda_device_count()
    except Exception:  # noqa: BLE001
        pass
    try:
        import faster_whisper

        info["faster_whisper"] = getattr(faster_whisper, "__version__", "installed")
    except Exception:  # noqa: BLE001
        pass
    try:
        probe = settings.whisper_model_dir if settings.whisper_model_dir.exists() else settings.project_root
        info["model_dir_free_gb"] = shutil.disk_usage(probe).free / 1024**3
    except OSError:
        pass
    ram = f"{total:.1f} GB RAM" if total else "RAM unknown"
    info["summary_line"] = (f"{info['cpu_model']} · {info['logical_cpus']} logical CPUs · {ram} · "
                            f"GPU: {', '.join(info['gpus']) or 'none'}")
    return info


def format_system_info(info: dict[str, Any], settings: Settings, threads: int, compute_type: str, device: str) -> str:
    def gb(v: float | None) -> str:
        return f"{v:.1f} GB" if v is not None else "unknown"

    cores = info["physical_cores"]
    lines = [
        "System",
        f"  OS            {info['distro'] or info['os']} · Python {info['python']}",
        f"  CPU           {info['cpu_model']}",
        f"  Cores         {info['logical_cpus']} logical" + (f", {cores} physical" if cores else ""),
        f"  CPU features  {', '.join(info['cpu_flags']) or 'unknown'}",
        f"  RAM           {gb(info['ram_total_gb'])} total, {gb(info['ram_available_gb'])} available",
        f"  Load average  {' / '.join(f'{x:.2f}' for x in info['load_avg']) if info['load_avg'] else 'n/a'}",
        f"  GPU           {', '.join(info['gpus']) or 'none found'} (CUDA devices visible to CTranslate2: {info['cuda_devices']})",
        f"  Libraries     faster-whisper {info['faster_whisper']}, ctranslate2 {info['ctranslate2']}",
        f"  Model folder  {info['model_dir']} ({gb(info['model_dir_free_gb'])} free)",
        "Settings",
        f"  device={device}  compute_type={compute_type}  cpu_threads={threads}  "
        f"language={settings.whisper_language or 'auto-detect'}  beam_size=5  vad_filter=on",
    ]
    if cores and threads < cores:
        lines.append(f"  Tip: this server has {cores} physical cores; try --threads {cores} for comparison.")
    return "\n".join(lines)
