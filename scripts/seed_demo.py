"""Fill the database with realistic FAKE demo data for the dashboard (your own computer only).

Usage:
    python scripts/seed_demo.py            # refuses if calls already exist
    python scripts/seed_demo.py --reset    # wipe calls/rules/notifications/runs first (users are kept)
    python scripts/seed_demo.py --clear    # remove the demo data and seed nothing (users are kept)

Seeding only runs when ENV=demo: staging and production always show real
RingCentral calls and people. Create your admin first (scripts/create_admin.py)
so seeded rules and actions are attributed to it. Seeded times are relative to
"now"; re-run with --reset to refresh them.

--clear also works with ENV=staging/production, but only on a database that
contains demo data, so it can never delete real calls.
"""

from __future__ import annotations

import argparse
import sys

import _bootstrap  # noqa: F401

from sqlalchemy import func, select

from app import config as cfg
from app.db import Call, make_engine, make_sessionmaker
from app.demo import has_demo_data, reset, seed


def _clear(session, settings) -> int:  # type: ignore[no-untyped-def]
    if not has_demo_data(session):
        print("Nothing to clear: this database has no demo data.")
        return 0
    reset(session, settings)
    session.commit()
    print("✓ Demo data removed (dashboard users kept). The poller will now fill in real calls and people.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--reset", action="store_true", help="delete existing demo/pipeline data first")
    group.add_argument("--clear", action="store_true", help="remove the demo data and seed nothing")
    parser.add_argument("--calls", type=int, default=300, help="number of calls (default 300)")
    args = parser.parse_args(argv)

    try:
        settings = cfg.load_settings(cfg.SEED)
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        return 1

    session = make_sessionmaker(make_engine(settings))()
    try:
        if args.clear:
            return _clear(session, settings)
        if not settings.is_demo:
            print(f"✗ Refusing to seed demo data: ENV={settings.env}. Demo data is only for your own "
                  "computer (ENV=demo); staging and production show real calls only.")
            return 2
        existing = session.scalar(select(func.count()).select_from(Call)) or 0
        if existing and not args.reset:
            print(f"✗ The database already has {existing} calls. Use --reset to replace them with fresh demo data.")
            return 1
        if args.reset:
            reset(session, settings)
        result = seed(session, settings, n_calls=max(20, args.calls))
        session.commit()
    finally:
        session.close()

    print(f"✓ Seeded {result.calls} calls, {result.extensions} extensions, {result.rules} rules, "
          f"{result.notifications} notifications, {result.runs} runs, {result.transcripts_written} demo transcript files.")
    for status, n in sorted(result.statuses.items(), key=lambda kv: -kv[1]):
        print(f"    {status:<13} {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
