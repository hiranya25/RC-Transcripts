"""Password rule: 6+ characters with a capital letter, a small letter and a number — everywhere a password is set."""

from __future__ import annotations

import re
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import password_policy
from app import users as user_svc
from app.db import DashboardUser
from tests.conftest import PASSWORD, get_user, post

GOOD = ["Abcde1", "Secure9pass", "aB3456", "Hello World 2026"]
BAD = {
    "Abc1": "at least 6 characters",
    "abcdef1": "a capital letter",
    "ABCDEF1": "a small letter",
    "Abcdefg": "a number",
    "": "at least 6 characters, a capital letter, a small letter and a number",
}


@pytest.mark.parametrize("password", GOOD)
def test_good_passwords(password: str) -> None:
    assert password_policy.problems(password) == []
    user_svc.check_password_policy(password)
    assert re.fullmatch(password_policy.HTML_PATTERN, password)  # browser hint agrees with the server


@pytest.mark.parametrize(("password", "missing"), BAD.items())
def test_bad_passwords(password: str, missing: str) -> None:
    assert password_policy.error_message(password) == f"Password needs {missing}."
    with pytest.raises(user_svc.PasswordPolicyError, match=re.escape(missing)):
        user_svc.check_password_policy(password)
    assert not re.fullmatch(password_policy.HTML_PATTERN, password)


@pytest.mark.parametrize("password", list(BAD))
def test_admin_cannot_create_user_with_weak_password(password: str, admin_client: Any, db: Session) -> None:
    post(admin_client, "/users", {"email": "new@example.com", "password": password, "role": "viewer"})
    assert user_svc.get_by_email(db, "new@example.com") is None
    post(admin_client, "/users", {"email": "new@example.com", "password": "Welcome1", "role": "viewer"})
    assert user_svc.get_by_email(db, "new@example.com") is not None


def test_admin_cannot_set_weak_temporary_password(admin_client: Any, db: Session, viewer: dict[str, Any]) -> None:
    post(admin_client, f"/users/{viewer['id']}/password", {"password": "abcdef1"})
    assert user_svc.verify_password(get_user(db, viewer["id"]), PASSWORD)
    post(admin_client, f"/users/{viewer['id']}/password", {"password": "Temp1234"})
    assert user_svc.verify_password(get_user(db, viewer["id"]), "Temp1234")


def test_user_cannot_change_own_password_to_weak_one(viewer_client: Any, db: Session, viewer: dict[str, Any]) -> None:
    form = {"current_password": PASSWORD, "new_password": "ABCDEF1", "confirm_password": "ABCDEF1"}
    r = post(viewer_client, "/account/password", form)
    assert r.status_code == 302
    page = viewer_client.get("/account").get_data(as_text=True)
    assert "Password needs a small letter." in page
    assert user_svc.verify_password(get_user(db, viewer["id"]), PASSWORD)
    form = {"current_password": PASSWORD, "new_password": "Mine2026", "confirm_password": "Mine2026"}
    post(viewer_client, "/account/password", form)
    assert user_svc.verify_password(get_user(db, viewer["id"]), "Mine2026")


def test_forms_show_the_rule(admin_client: Any, db: Session) -> None:
    for path in ("/account", "/users"):
        page = admin_client.get(path).get_data(as_text=True)
        assert password_policy.DESCRIPTION in page
        assert 'pattern="(?=.*[a-z])(?=.*[A-Z])(?=.*\\d).{6,}"' in page
    assert db.scalar(select(func.count()).select_from(DashboardUser)) == 1
