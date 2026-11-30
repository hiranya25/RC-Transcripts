"""Create the first dashboard admin from INITIAL_ADMIN_EMAIL / INITIAL_ADMIN_PASSWORD in .env.

Usage:
    python scripts/create_admin.py

The admin sets up two-factor (TOTP) at first sign-in. Afterwards, remove the
INITIAL_ADMIN_PASSWORD line from .env.
"""

from __future__ import annotations

import sys

import _bootstrap  # noqa: F401

from app import config as cfg
from app import users as user_svc
from app.audit import audit
from app.db import make_engine, make_sessionmaker


def main() -> int:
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
        existing = user_svc.get_by_email(session, email)
        if existing is not None:
            print(f"A user with email {user_svc.normalize_email(email)} already exists — nothing changed.")
            print("To regain access, ask another admin to reset the password on the Users page.")
            return 0
        try:
            row = user_svc.create_user(session, email, password, role="admin")
        except (ValueError, user_svc.PasswordPolicyError) as exc:
            print(f"✗ {exc}")
            return 1
        audit(session, None, "user_created", f"user:{row.id}", {"email": row.email, "role": "admin", "via": "create_admin.py"})
        session.commit()
    finally:
        session.close()

    print(f"✓ Admin {row.email} created.")
    print("  At first sign-in you will be asked to scan a QR code with an authenticator app.")
    print("  NOW remove the INITIAL_ADMIN_PASSWORD line from .env.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
