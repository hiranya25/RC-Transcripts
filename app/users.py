"""Dashboard users: Argon2 passwords and lockout."""

from __future__ import annotations

from datetime import datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import password_policy
from app.db import ROLES, DashboardUser
from app.timeutil import utcnow

MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
MIN_PASSWORD_LENGTH = password_policy.MIN_LENGTH

_hasher = PasswordHasher()
# Verified against when the email is unknown, so timing does not reveal which emails exist.
_DUMMY_HASH = _hasher.hash("timing-equaliser-not-a-real-password")


class PasswordPolicyError(ValueError):
    """Password does not meet the policy."""


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def check_password_policy(password: str) -> None:
    """Raise :class:`PasswordPolicyError` unless ``password`` meets the rule in :mod:`app.password_policy`."""
    message = password_policy.error_message(password)
    if message:
        raise PasswordPolicyError(message)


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
    """Count a failed sign-in attempt; lock for 15 min after 5."""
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


def reset_password(user: DashboardUser, password: str) -> None:
    """Set a new password (policy enforced), clear any lockout and re-activate. Caller commits.

    Used by ``scripts/create_admin.py --reset-password`` to recover a forgotten
    or locked-out admin from the server's command line.
    """
    check_password_policy(password)
    user.password_hash = hash_password(password)
    user.active = True
    unlock(user)


def active_admin_count(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count()).select_from(DashboardUser).where(
                DashboardUser.role == "admin", DashboardUser.active.is_(True)
            )
        )
        or 0
    )
