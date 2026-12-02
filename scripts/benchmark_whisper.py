"""Whisper benchmark — choose the model before building the worker (Phase 2).

Runs each model over a folder of real call recordings and reports, per file and
per model: audio length, time taken, speed (× real time) and detected language.
Also prints CPU/RAM/GPU details and peak memory per model, and writes the
transcripts side by side so you can compare accuracy.

Usage (on the server, from the project folder):
    venv/bin/python scripts/benchmark_whisper.py /path/to/recordings
    venv/bin/python scripts/benchmark_whisper.py /path/to/recordings --models large-v3-turbo,medium
    venv/bin/python scripts/benchmark_whisper.py /path/to/recordings --threads 8 --max-files 5
    venv/bin/python scripts/benchmark_whisper.py --download-only        # pre-download the models
Options default to the WHISPER_* settings in .env.

Output folder (default benchmark_results/<date-time>/):
    side_by_side.html   transcripts of every model next to each other, per 30-second window
    results.csv         one row per file and model
    summary.txt         system info + summary table
    transcripts/<model>/<file>.txt
These contain real call content: keep them on the server and delete the folder when done.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import _bootstrap  # noqa: F401

from app import benchmark as bm
from app import config as cfg


def _worker(job_file: str) -> int:
    """Child process: run one model and write its results as JSON."""
    job = json.loads(Path(job_file).read_text(encoding="utf-8"))
    settings = cfg.load_settings({cfg.WHISPER})
    result = bm.run_model(
        settings, job["model"], [Path(f) for f in job["files"]], Path(job["out_dir"]),
        language=job.get("language"), beam_size=job.get("beam_size", 5), device=job.get("device"),
        compute_type=job.get("compute_type"), threads=job.get("threads"), translate=job.get("translate", False),
        progress=lambda line: print(line, flush=True),
    )
    Path(job["result_file"]).write_text(json.dumps(result.to_dict()), encoding="utf-8")
    return 0


def _download_only(settings: cfg.Settings, models: list[str], args: argparse.Namespace) -> int:
    from app.transcriber import Transcriber

    code = 0
    for model in models:
        print(f"Downloading/loading {model} into {settings.whisper_model_dir} …", flush=True)
        try:
            tx = Transcriber(settings, model, device=args.device, compute_type=args.compute_type, cpu_threads=args.threads)
            print(f"  ✓ {model} ready (loaded in {tx.load_seconds:.1f} s)")
            del tx
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ {model}: {type(exc).__name__}: {str(exc)[:300]}")
            code = 1
    return code


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        return _worker(sys.argv[2])

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", nargs="?", type=Path, help="folder with audio files (searched recursively)")
    parser.add_argument("--models", default=",".join(bm.DEFAULT_MODELS),
                        help="comma-separated model names (default: %(default)s)")
    parser.add_argument("--threads", type=int, help="CPU threads (default: WHISPER_CPU_THREADS)")
    parser.add_argument("--compute-type", help="e.g. int8, int8_float32, float16 (default: WHISPER_COMPUTE_TYPE)")
    parser.add_argument("--device", choices=["cpu", "cuda", "auto"], help="default: WHISPER_DEVICE")
    parser.add_argument("--language", help="force a language such as hi or en (default: WHISPER_LANGUAGE, empty = auto)")
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--translate", action="store_true", help="also time an English translation of non-English calls")
    parser.add_argument("--max-files", type=int, help="only use the first N files")
    parser.add_argument("--output", type=Path, help="output folder (default: benchmark_results/<date-time>)")
    parser.add_argument("--download-only", action="store_true", help="just download the models and exit")
    args = parser.parse_args()

    try:
        settings = cfg.load_settings({cfg.WHISPER})
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        return 1
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if args.download_only:
        return _download_only(settings, models, args)
    if args.folder is None or not args.folder.is_dir():
        parser.error("give a folder containing audio files")

    files = bm.find_audio_files(args.folder, args.max_files)
    if not files:
        print(f"✗ No audio files found in {args.folder} ({', '.join(sorted(bm.AUDIO_EXTENSIONS))})")
        return 1
    threads = args.threads or settings.whisper_cpu_threads
    compute_type = args.compute_type or settings.whisper_compute_type
    device = args.device or settings.whisper_device
    out_dir = args.output or settings.project_root / "benchmark_results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    info = bm.system_info(settings)
    system_text = bm.format_system_info(info, settings, threads, compute_type, device)
    print(system_text)
    print(f"\n{len(files)} audio file(s) · models: {', '.join(models)}")
    print("First use of a model downloads it (large-v3 is about 3 GB).\n")

    results: list[bm.ModelResult] = []
    started = time.perf_counter()
    for model in models:
        print(f"=== {model} ===", flush=True)
        job = {
            "model": model, "files": [str(f) for f in files], "out_dir": str(out_dir),
            "language": args.language, "beam_size": args.beam_size, "device": args.device,
            "compute_type": args.compute_type, "threads": args.threads, "translate": args.translate,
        }
        mr = bm.run_model_in_subprocess(Path(__file__).resolve(), job, out_dir)
        if mr.error:
            print(f"  ✗ {mr.error}")
        if mr.peak_rss_mb:
            print(f"  peak memory: {mr.peak_rss_mb / 1024:.1f} GB")
        results.append(mr)
        print()

    rows = bm.summarize(results)
    summary = bm.format_summary(rows)
    print("Summary")
    print(summary)
    print(f"\nTotal benchmark time: {bm.format_duration(time.perf_counter() - started)}")

    bm.write_csv(out_dir / "results.csv", results)
    bm.write_side_by_side(out_dir / "side_by_side.html", results, info)
    (out_dir / "summary.txt").write_text(system_text + "\n\n" + summary + "\n", encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps({"system": info, "models": rows}, indent=2, default=str),
                                          encoding="utf-8")
    print(f"\nResults written to {out_dir}")
    print("  side_by_side.html — compare the transcripts; results.csv; summary.txt")
    print("These files contain real call content. Delete the folder when you have chosen a model.")
    return 0 if any(r["files_ok"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
