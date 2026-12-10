"""One-time backfill: load the last RC_RECORDING_RETENTION_DAYS (90) days of calls.

Inserts every recorded call that is still in RingCentral and applies the
selection rules, so matching older calls get transcribed before RingCentral
deletes their recordings. Safe to run again (existing calls are skipped).
New calls are always processed before backfilled ones.

    venv/bin/python scripts/backfill.py              # full retention period
    venv/bin/python scripts/backfill.py --days 30    # only the last 30 days

Add your selection rules on the dashboard first — only matching calls are queued.
"""

from __future__ import annotations

import argparse
import sys

import _bootstrap  # noqa: F401

from app import config as cfg
from app.db import make_engine, make_sessionmaker
from app.demo import has_demo_data
from app.logging_setup import configure_logging
from app.pipeline.catchup import run_backfill
from app.ringcentral_client import RingCentralClient


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, help="how many days back (default and maximum: RC_RECORDING_RETENTION_DAYS)")
    args = parser.parse_args()
    try:
        settings = cfg.load_settings(cfg.BACKFILL)
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        return 1
    configure_logging(settings, "backfill")
    engine = make_engine(settings)
    factory = make_sessionmaker(engine)
    with factory() as session:
        if has_demo_data(session):
            print("✗ This database contains demo data; refusing to run against it. "
                  "Run `scripts/seed_demo.py --clear` to remove it.")
            return 1
    print("Backfilling — this can take a while (RingCentral limits call-log requests)…", flush=True)
    result = run_backfill(engine, factory, settings, RingCentralClient(settings, factory), days=args.days)
    if result.locked_out:
        print("A poll or catch-up is running; try again in a few minutes.")
        return 1
    calls = result.calls
    print(f"{'✓' if result.ok else '✗'} backfill: {calls.fetched} records, {calls.inserted} new "
          f"({calls.selected} selected for transcription, {calls.not_selected} not selected, {calls.skipped} skipped)"
          + (f" — {'; '.join(result.errors)}" if result.errors else ""))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
