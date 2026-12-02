"""Validate .env and report missing or invalid settings. Never prints a value.

Usage:
    python scripts/check_env.py                       # check what the dashboard needs
    python scripts/check_env.py --component all       # check every component
    python scripts/check_env.py --component poller --component worker
    python scripts/check_env.py --db                  # also try to connect to the database
    python scripts/check_env.py --generate-missing-keys
        # writes random SECRET_KEY / TOKEN_ENCRYPTION_KEY into .env if they are empty
        # (values go straight into the file and are not printed)
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import stat
import sys

import _bootstrap  # noqa: F401  (adds project root to sys.path)

from app import config as cfg

GROUPS = {
    "dashboard": cfg.DASHBOARD,
    "seed": cfg.SEED,
    "create_admin": cfg.CREATE_ADMIN,
    "poller": cfg.POLLER,
    "worker": cfg.WORKER,
    "whisper": frozenset({cfg.WHISPER}),
    "catchup": cfg.CATCHUP,
    "backfill": cfg.BACKFILL,
    "all": cfg.ALL_COMPONENTS - {cfg.BOOTSTRAP},
}


def check_permissions(path: os.PathLike[str]) -> str | None:
    """Return a warning if the .env file is readable by group/others (POSIX only)."""
    if os.name != "posix":
        return None
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        return f".env permissions are {oct(mode)} — run: chmod 600 .env"
    return None


def production_warnings(path: os.PathLike[str]) -> list[str]:
    """Deployment mistakes worth flagging (never prints values)."""
    from pathlib import Path

    warnings: list[str] = []
    env_file = Path(path).resolve()
    if "public_html" in env_file.parts or "public_html" in cfg.PROJECT_ROOT.resolve().parts:
        warnings.append("The project is inside public_html — move it outside the web root.")
    lines = env_file.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, 1):
        m = re.match(r"^\s*([A-Z_][A-Z0-9_]*)\s*=\s*([^\"'].*?)\s+#", line)
        if m:
            warnings.append(f"line {number} ({m.group(1)}): put comments on their own line — systemd's "
                            "EnvironmentFile would treat an inline comment as part of the value.")
    try:
        settings = cfg.load_settings(set())
    except cfg.ConfigError:
        return warnings
    if settings.env == "production":
        if settings.initial_admin_password is not None:
            warnings.append("INITIAL_ADMIN_PASSWORD is still in .env — remove it now that the admin exists.")
        if settings.dashboard_show_transcripts:
            warnings.append("DASHBOARD_SHOW_TRANSCRIPTS=true — every dashboard user can read transcripts.")
        if not settings.dashboard_allowed_ips:
            warnings.append("DASHBOARD_ALLOWED_IPS is empty — the dashboard (password-only sign-in) is "
                            "reachable from any address; an office/VPN allowlist is strongly recommended.")
    return warnings


def generate_missing_keys(path: os.PathLike[str]) -> list[str]:
    """Fill empty/placeholder SECRET_KEY and TOKEN_ENCRYPTION_KEY lines in .env."""
    from cryptography.fernet import Fernet

    generators = {
        "SECRET_KEY": lambda: secrets.token_urlsafe(48),
        "TOKEN_ENCRYPTION_KEY": lambda: Fernet.generate_key().decode(),
    }
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    filled: list[str] = []
    for i, line in enumerate(lines):
        for key, make in generators.items():
            m = re.match(rf"^\s*{key}\s*=\s*(.*)$", line)
            if m:
                value = m.group(1).split("#", 1)[0].strip().strip("\"'")
                if not value or value.startswith("YOUR_"):
                    lines[i] = f"{key}={make()}"
                    filled.append(key)
    present = {k for k in generators if any(re.match(rf"^\s*{k}\s*=", ln) for ln in lines)}
    for key in generators:
        if key not in present:
            lines.append(f"{key}={generators[key]()}")
            filled.append(key)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    if os.name == "posix":
        os.chmod(path, 0o600)
    return filled


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--component", action="append", choices=sorted(GROUPS), help="component(s) to check")
    parser.add_argument("--db", action="store_true", help="also test the database connection")
    parser.add_argument("--generate-missing-keys", action="store_true")
    args = parser.parse_args()

    env_path = cfg.env_file_path()
    if not env_path.is_file():
        print(f"✗ {env_path} not found. Copy .env.example to .env and fill it in.")
        return 1
    print(f"Using {env_path}")

    if args.generate_missing_keys:
        filled = generate_missing_keys(env_path)
        print("Generated: " + (", ".join(filled) if filled else "nothing (both keys already set)"))

    warning = check_permissions(env_path)
    if warning:
        print(f"⚠ {warning}")
    for warning in production_warnings(env_path):
        print(f"⚠ {warning}")

    exit_code = 0
    for name in args.component or ["dashboard"]:
        try:
            settings = cfg.load_settings(GROUPS[name])
        except cfg.ConfigError as exc:
            print(f"✗ {name}: {exc}")
            exit_code = 1
            continue
        print(f"✓ {name}: OK (ENV={settings.env})")

    print("\nSecrets (configured / missing — values are never shown):")
    try:
        settings = cfg.load_settings(set())
        for key, component, configured in settings.secret_status():
            print(f"  {'✓' if configured else '·'} {key:<24} {component}")
    except cfg.ConfigError as exc:
        print(f"  ✗ {exc}")
        exit_code = 1

    if args.db:
        try:
            from sqlalchemy import text

            from app.db import make_engine

            engine = make_engine(cfg.load_settings({cfg.DATABASE}))
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            print("\n✓ database connection OK")
        except Exception as exc:  # noqa: BLE001 — report any failure, without the URL
            print(f"\n✗ database connection failed: {type(exc).__name__}")
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
