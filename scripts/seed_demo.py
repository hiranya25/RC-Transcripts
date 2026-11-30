"""Fill the database with realistic FAKE demo data for the dashboard.

Usage:
    python scripts/seed_demo.py            # refuses if calls already exist
    python scripts/seed_demo.py --reset    # wipe calls/rules/notifications/runs first (users are kept)

Only runs when ENV=demo or ENV=staging. Create your admin first
(scripts/create_admin.py) so seeded rules and actions are attributed to it.
Seeded times are relative to "now" — re-run with --reset to refresh them.
"""

from __future__ import annotations

import argparse
import sys

import _bootstrap  # noqa: F401

from sqlalchemy import func, select

from app import config as cfg
from app.db import Call, make_engine, make_sessionmaker
from app.demo import reset, seed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset", action="store_true", help="delete existing demo/pipeline data first")
    parser.add_argument("--calls", type=int, default=300, help="number of calls (default 300)")
    args = parser.parse_args()

    try:
        settings = cfg.load_settings(cfg.SEED)
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        return 1
    if settings.env not in ("demo", "staging"):
        print(f"✗ Refusing to seed demo data: ENV={settings.env}. Set ENV=demo (or staging) in .env.")
        return 2

    session = make_sessionmaker(make_engine(settings))()
    try:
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
