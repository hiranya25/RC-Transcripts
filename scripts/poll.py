"""Poll RingCentral for new recorded calls, apply selection rules, download selected recordings.

Run every 5 minutes by the systemd timer (Phase 6). Manually:
    venv/bin/python scripts/poll.py                    # one poll
    venv/bin/python scripts/poll.py --sync-extensions  # also refresh the extensions list now

Needs in .env: the General and Database keys plus RC_CLIENT_ID, RC_CLIENT_SECRET, RC_JWT.
Exit code 0 = poll succeeded (or another poll was already running), 1 = failed.
"""

from __future__ import annotations

import argparse
import sys

import _bootstrap  # noqa: F401

from app import config as cfg
from app.db import make_engine, make_sessionmaker
from app.demo import has_demo_data
from app.logging_setup import configure_logging
from app.pipeline.poll import run_poll
from app.ringcentral_client import RingCentralClient


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sync-extensions", action="store_true", help="refresh rc_extensions now")
    parser.add_argument("--download-limit", type=int, default=20, help="max recordings to download (default 20)")
    args = parser.parse_args()

    try:
        settings = cfg.load_settings(cfg.POLLER)
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        return 1
    log = configure_logging(settings, "poll")
    engine = make_engine(settings)
    session_factory = make_sessionmaker(engine)

    with session_factory() as session:
        demo = has_demo_data(session)
    if demo:
        print("✗ This database contains demo data. Run `scripts/seed_demo.py --clear` (removes it) or point "
              "DATABASE_URL at a fresh database before polling real calls.")
        return 1

    client = RingCentralClient(settings, session_factory)
    result = run_poll(engine, session_factory, settings, client, download_limit=args.download_limit,
                      force_extension_sync=args.sync_extensions)
    if result.locked_out:
        return 0
    summary = (f"{'✓' if result.ok else '✗'} poll: {result.fetched} records, {result.inserted} new "
               f"({result.selected} selected, {result.not_selected} not selected, {result.skipped} skipped); "
               f"downloads {result.downloads.downloaded} ok, {result.downloads.deferred} waiting, "
               f"{result.downloads.failed} failed, {result.downloads.expired} expired")
    if result.extensions_synced is not None:
        summary += f"; {result.extensions_synced} extensions synced"
    print(summary + (f" — {result.error}" if result.error else ""))
    log.debug("poll finished")
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
