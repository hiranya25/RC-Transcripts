"""Dashboard users: Argon2 passwords, lockout and TOTP two-factor."""

from __future__ import annotations

from datetime import datetime, timedelta

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.crypto import decrypt, encrypt
from app.db import ROLES, DashboardUser
from app.timeutil import utcnow

MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
MIN_PASSWORD_LENGTH = 12
TOTP_ISSUER = "calltx dashboard"

_hasher = PasswordHasher()
# Verified against when the email is unknown, so timing does not reveal which emails exist.
_DUMMY_HASH = _hasher.hash("timing-equaliser-not-a-real-password")


class PasswordPolicyError(ValueError):
    """Password does not meet the policy."""


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def check_password_policy(password: str) -> None:
    """Raise :class:`PasswordPolicyError` if ``password`` is too weak."""
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(user: DashboardUser | None, password: str) -> bool:
    """Constant-ish-time password check; also upgrades outdated hashes in place."""
    if user is None:
        try:
            _hasher.verify(_DUMMY_HASH, password or "")
        except VerificationError:
            pass
        return False
    try:
        _hasher.verify(user.password_hash, password or "")
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    return True


def get_by_email(session: Session, email: str) -> DashboardUser | None:
    return session.scalar(select(DashboardUser).where(func.lower(DashboardUser.email) == normalize_email(email)))


def create_user(session: Session, email: str, password: str, role: str = "viewer") -> DashboardUser:
    """Create a user (password policy enforced). Caller commits."""
    if role not in ROLES:
        raise ValueError("unknown role")
    email = normalize_email(email)
    if "@" not in email or len(email) > 320:
        raise ValueError("Enter a valid email address.")
    check_password_policy(password)
    if get_by_email(session, email) is not None:
        raise ValueError("A user with this email already exists.")
    user = DashboardUser(email=email, password_hash=hash_password(password), role=role, active=True)
    session.add(user)
    session.flush()
    return user


# --- lockout ------------------------------------------------------------------
def is_locked(user: DashboardUser, now: datetime | None = None) -> bool:
    return user.locked_until is not None and user.locked_until > (now or utcnow())


def register_failure(user: DashboardUser, now: datetime | None = None) -> None:
    """Count a failed password/TOTP attempt; lock for 15 min after 5."""
    now = now or utcnow()
    user.failed_logins = (user.failed_logins or 0) + 1
    if user.failed_logins >= MAX_FAILED_LOGINS:
        user.locked_until = now + LOCKOUT
        user.failed_logins = 0


def register_success(user: DashboardUser, now: datetime | None = None) -> None:
    user.failed_logins = 0
    user.locked_until = None
    user.last_login = now or utcnow()


def unlock(user: DashboardUser) -> None:
    user.failed_logins = 0
    user.locked_until = None


def active_admin_count(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count()).select_from(DashboardUser).where(
                DashboardUser.role == "admin", DashboardUser.active.is_(True)
            )
        )
        or 0
    )


# --- TOTP -----------------------------------------------------------------------
def new_totp_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=TOTP_ISSUER)


def verify_totp_code(secret: str, code: str) -> bool:
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != 6:
        return False
    return pyotp.TOTP(secret).verify(code, valid_window=1)


def set_totp_secret(settings: Settings, user: DashboardUser, secret: str | None) -> None:
    """Store (encrypted) or clear the user's TOTP secret."""
    user.totp_secret_encrypted = encrypt(settings, secret) if secret else None


def get_totp_secret(settings: Settings, user: DashboardUser) -> str | None:
    if not user.totp_secret_encrypted:
        return None
    return decrypt(settings, user.totp_secret_encrypted)
