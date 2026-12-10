"""Transcription worker: turns downloaded recordings into transcripts (Phase 4).

Runs as the always-on systemd service (Phase 6). Manually:
    venv/bin/python scripts/worker.py            # run until Ctrl+C / SIGTERM
    venv/bin/python scripts/worker.py --once     # process everything due, then exit
    venv/bin/python scripts/worker.py --once --max-calls 1

Needs the General, Database, Whisper and Storage settings (no RingCentral keys;
Zoho keys from Phase 5). The Whisper model is loaded once, on the first call.
"""

from __future__ import annotations

import argparse
import sys

import _bootstrap  # noqa: F401

from app import config as cfg
from app.db import make_engine, make_sessionmaker
from app.demo import has_demo_data
from app.logging_setup import configure_logging
from app.worker import Worker


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="process everything that is due, then exit")
    parser.add_argument("--max-calls", type=int, help="with --once: stop after this many calls")
    args = parser.parse_args()

    try:
        settings = cfg.load_settings(cfg.WORKER)
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        return 1
    configure_logging(settings, "worker")
    engine = make_engine(settings)
    session_factory = make_sessionmaker(engine)
    with session_factory() as session:
        if has_demo_data(session):
            print("✗ This database contains demo data. Run `scripts/seed_demo.py --clear` (removes it) or point "
                  "DATABASE_URL at a fresh database before running the worker.")
            return 1

    worker = Worker(settings, engine, session_factory)
    worker.install_signal_handlers()
    if args.once:
        worker.clear_stale_locks()
        worker.heartbeat()
        done = worker.run_once(args.max_calls)
        worker.heartbeat()
        print(f"✓ processed {done} call(s)")
        return 0
    worker.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
