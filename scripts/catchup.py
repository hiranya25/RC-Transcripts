"""Daily catch-up (02:00 IST via the systemd timer in Phase 6).

Re-fetches the last 7 days of the call log (inserting anything the 5-minute
poller missed), refreshes the RingCentral extension and Zoho user caches, and
runs the daily cleanup (old transcripts, stray audio, old runs, old resolved
notifications).

    venv/bin/python scripts/catchup.py
"""

from __future__ import annotations

import sys

import _bootstrap  # noqa: F401

from app import config as cfg
from app.db import make_engine, make_sessionmaker
from app.demo import has_demo_data
from app.logging_setup import configure_logging
from app.pipeline.catchup import run_catchup
from app.ringcentral_client import RingCentralClient
from app.zoho_client import ZohoClient


def main() -> int:
    try:
        settings = cfg.load_settings(cfg.CATCHUP)
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        return 1
    configure_logging(settings, "catchup")
    engine = make_engine(settings)
    factory = make_sessionmaker(engine)
    with factory() as session:
        if has_demo_data(session):
            print("✗ This database contains demo data; refusing to run against it. "
                  "Run `scripts/seed_demo.py --clear` to remove it.")
            return 1
    result = run_catchup(engine, factory, settings, RingCentralClient(settings, factory), ZohoClient(settings, factory))
    if result.locked_out:
        print("Another poll/catch-up is running; try again later.")
        return 0
    c = result.cleanup
    print(f"{'✓' if result.ok else '✗'} catch-up: {result.calls.fetched} records checked, {result.calls.inserted} new "
          f"({result.calls.selected} selected); {result.extensions} extensions, {result.zoho_users} Zoho users"
          + (f"; deleted {c.transcripts_deleted} transcripts, {c.audio_deleted} audio files, {c.runs_deleted} runs, "
             f"{c.notifications_deleted} notifications" if c else "")
          + (f" — {'; '.join(result.errors)}" if result.errors else ""))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
