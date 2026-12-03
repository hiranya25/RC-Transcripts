"""scripts/create_admin.py: creating the first admin and resetting a forgotten password."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import users as user_svc
from app.config import PROJECT_ROOT
from app.db import AuditLog
from tests.conftest import PASSWORD, create_user, fake_env, get_user, login

NEW_PASSWORD = "Forgotten-and-reset-2026"


@pytest.fixture
def run_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_url: str, engine: Any) -> Any:
    """Run create_admin.main() against a temporary .env pointing at the test database."""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "scripts"))
    module = importlib.import_module("create_admin")

    def run(*argv: str, email: str = "admin@example.com", password: str = NEW_PASSWORD) -> int:
        env = fake_env(db_url, tmp_path, INITIAL_ADMIN_EMAIL=email, INITIAL_ADMIN_PASSWORD=password)
        env_file = tmp_path / "test.env"
        env_file.write_text("\n".join(f"{k}={v}" for k, v in env.items()))
        for key in env:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("CALLTX_ENV_FILE", str(env_file))
        return module.main(list(argv))

    return run


def test_reset_password_unlocks_and_reactivates(db: Session, settings: Any) -> None:
    uid, _ = create_user(db, settings, "admin@example.com", "admin")
    row = get_user(db, uid)
    for _ in range(user_svc.MAX_FAILED_LOGINS):
        user_svc.register_failure(row)
    row.active = False
    user_svc.reset_password(row, NEW_PASSWORD)
    assert not user_svc.is_locked(row) and row.active and row.failed_logins == 0
    assert user_svc.verify_password(row, NEW_PASSWORD) and not user_svc.verify_password(row, PASSWORD)


def test_reset_password_enforces_policy(db: Session, settings: Any) -> None:
    uid, _ = create_user(db, settings, "admin@example.com", "admin")
    row = get_user(db, uid)
    with pytest.raises(user_svc.PasswordPolicyError):
        user_svc.reset_password(row, "short")
    assert user_svc.verify_password(row, PASSWORD)


def test_script_creates_admin_then_leaves_it_alone(db: Session, run_script: Any, capsys: Any) -> None:
    assert run_script() == 0
    row = user_svc.get_by_email(db, "admin@example.com")
    assert row is not None and row.role == "admin"
    assert run_script(password="Another-long-password-1") == 0
    assert "--reset-password" in capsys.readouterr().out
    db.expire_all()
    assert user_svc.verify_password(user_svc.get_by_email(db, "admin@example.com"), NEW_PASSWORD)


def test_script_reset_password(db: Session, settings: Any, client: Any, run_script: Any, capsys: Any) -> None:
    uid, _ = create_user(db, settings, "admin@example.com", "admin")
    row = get_user(db, uid)
    for _ in range(user_svc.MAX_FAILED_LOGINS):
        user_svc.register_failure(row)
    db.commit()

    assert run_script("--reset-password") == 0
    out = capsys.readouterr().out
    assert "Password reset for admin@example.com" in out and NEW_PASSWORD not in out
    row = get_user(db, uid)
    assert not user_svc.is_locked(row) and row.role == "admin"
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "user_password_reset"))
    assert entry is not None and entry.target == f"user:{uid}"

    assert login(client, "admin@example.com", PASSWORD).status_code == 401  # old password refused
    r = login(client, "admin@example.com", NEW_PASSWORD)
    assert r.status_code == 302 and r.headers["Location"].endswith("/")


def test_script_reset_unknown_email(db: Session, run_script: Any, capsys: Any) -> None:
    assert run_script("--reset-password", email="nobody@example.com") == 1
    assert "No user with email nobody@example.com" in capsys.readouterr().out


def test_script_reset_rejects_weak_password(db: Session, settings: Any, run_script: Any, capsys: Any) -> None:
    uid, _ = create_user(db, settings, "admin@example.com", "admin")
    assert run_script("--reset-password", password="short") == 1
    out = capsys.readouterr().out
    assert "INITIAL_ADMIN_PASSWORD must be at least 12 characters" in out and "short" not in out.split("✗", 1)[0]
    assert user_svc.verify_password(get_user(db, uid), PASSWORD)
