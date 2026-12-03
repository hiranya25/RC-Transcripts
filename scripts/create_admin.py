"""Create the first dashboard admin, or reset a forgotten password, from .env.

Usage:
    python scripts/create_admin.py                    # create the admin
    python scripts/create_admin.py --reset-password   # reset that user's password

Both read INITIAL_ADMIN_EMAIL and INITIAL_ADMIN_PASSWORD from .env.

--reset-password sets the password of the existing user with that email to
INITIAL_ADMIN_PASSWORD. It also clears any lockout and re-activates the account;
the role is unchanged. Afterwards, remove the INITIAL_ADMIN_PASSWORD line from
.env again.
"""

from __future__ import annotations

import argparse
import sys

import _bootstrap  # noqa: F401

from app import config as cfg
from app import users as user_svc
from app.audit import audit
from app.db import make_engine, make_sessionmaker


def _create(session, email: str, password: str) -> int:  # type: ignore[no-untyped-def]
    existing = user_svc.get_by_email(session, email)
    if existing is not None:
        print(f"A user with email {user_svc.normalize_email(email)} already exists — nothing changed.")
        print("Forgot the password? Run: python scripts/create_admin.py --reset-password")
        return 0
    try:
        row = user_svc.create_user(session, email, password, role="admin")
    except (ValueError, user_svc.PasswordPolicyError) as exc:
        print(f"✗ {exc}")
        return 1
    audit(session, None, "user_created", f"user:{row.id}", {"email": row.email, "role": "admin", "via": "create_admin.py"})
    session.commit()
    print(f"✓ Admin {row.email} created.")
    print("  Sign in to the dashboard with this email and password.")
    print("  NOW remove the INITIAL_ADMIN_PASSWORD line from .env.")
    return 0


def _reset(session, email: str, password: str) -> int:  # type: ignore[no-untyped-def]
    row = user_svc.get_by_email(session, email)
    if row is None:
        print(f"✗ No user with email {user_svc.normalize_email(email)}. Check INITIAL_ADMIN_EMAIL in .env,")
        print("  or run this script without --reset-password to create the admin.")
        return 1
    try:
        user_svc.reset_password(row, password)
    except user_svc.PasswordPolicyError as exc:
        print(f"✗ {exc} Change INITIAL_ADMIN_PASSWORD in .env and run this again.")
        return 1
    audit(session, None, "user_password_reset", f"user:{row.id}", {"via": "create_admin.py"})
    session.commit()
    print(f"✓ Password reset for {row.email} (role: {row.role}). The account is unlocked and active.")
    print("  Sign in to the dashboard with this email and the password from .env.")
    print("  NOW remove the INITIAL_ADMIN_PASSWORD line from .env.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset-password", action="store_true",
                        help="reset the existing user's password to INITIAL_ADMIN_PASSWORD and unlock it")
    args = parser.parse_args(argv)

    try:
        settings = cfg.load_settings(cfg.CREATE_ADMIN)
    except cfg.ConfigError as exc:
        print(f"✗ {exc}")
        print("Fill in INITIAL_ADMIN_EMAIL and INITIAL_ADMIN_PASSWORD in .env, then run this again.")
        return 1

    email = settings.initial_admin_email.reveal()  # type: ignore[union-attr]
    password = settings.initial_admin_password.reveal()  # type: ignore[union-attr]
    session = make_sessionmaker(make_engine(settings))()
    try:
        return (_reset if args.reset_password else _create)(session, email, password)
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
