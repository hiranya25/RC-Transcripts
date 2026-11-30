"""Login, TOTP, lockout, idle timeout, CSRF, cookies, headers, IP allowlist."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pyotp
import pytest
from flask import Flask
from freezegun import freeze_time
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import DASHBOARD, Settings, load_settings
from app.db import AuditLog
from app.timeutil import utcnow
from tests.conftest import PASSWORD, _https_client, create_user, csrf_token, fake_env, get_user, login


def test_login_page_and_anonymous_redirects(client: Any) -> None:
    assert client.get("/login").status_code == 200
    r = client.get("/calls")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    r = client.get("/api/notifications/summary")
    assert r.status_code == 401 and r.get_json() == {"error": "not_authenticated"}


def test_viewer_login_without_2fa(client: Any, db: Session, viewer: dict[str, Any]) -> None:
    r = login(client, viewer["email"])
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    assert client.get("/").status_code == 200
    row = get_user(db, viewer["id"])
    assert row.last_login is not None and row.failed_logins == 0
    assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "login")) == 1


def test_wrong_password_and_unknown_email_same_message(client: Any, db: Session, viewer: dict[str, Any]) -> None:
    r1 = login(client, viewer["email"], password="wrong-" + PASSWORD)
    r2 = login(client, "nobody@example.com", password="wrong-" + PASSWORD)
    assert r1.status_code == r2.status_code == 401
    msg = "Sign-in failed. Check your email and password."
    assert msg in r1.get_data(as_text=True) and msg in r2.get_data(as_text=True)
    assert get_user(db, viewer["id"]).failed_logins == 1


def test_lockout_after_five_failures(client: Any, db: Session, viewer: dict[str, Any]) -> None:
    with freeze_time(utcnow()) as frozen:
        for _ in range(5):
            assert login(client, viewer["email"], password="nope-" + PASSWORD).status_code == 401
        row = get_user(db, viewer["id"])
        assert row.locked_until is not None
        # correct password is refused while locked
        assert login(client, viewer["email"]).status_code == 401
        assert client.get("/").status_code == 302
        frozen.tick(timedelta(minutes=14))
        assert login(client, viewer["email"]).status_code == 401
        frozen.tick(timedelta(minutes=2))
        assert login(client, viewer["email"]).status_code == 302
        assert client.get("/").status_code == 200


def test_admin_first_login_enrolls_totp(client: Any, db: Session, settings: Settings) -> None:
    uid, _ = create_user(db, settings, "new-admin@example.com", "admin")
    r = login(client, "new-admin@example.com")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login/2fa")
    # not signed in yet
    assert client.get("/").status_code == 302
    page = client.get("/login/2fa").get_data(as_text=True)
    secret = re.search(r'class="secret-key">([A-Z2-7]+)<', page).group(1)
    assert "data:image/svg+xml;base64," in page
    token = csrf_token(client, "/login/2fa")
    bad = client.post("/login/2fa", data={"csrf_token": token, "code": "000000"})
    assert bad.status_code == 401
    r = client.post("/login/2fa", data={"csrf_token": token, "code": pyotp.TOTP(secret).now()})
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    row = get_user(db, uid)
    assert row.totp_secret_encrypted and secret not in row.totp_secret_encrypted
    assert client.get("/users").status_code == 200


def test_admin_login_requires_code(client: Any, admin: dict[str, Any], db: Session) -> None:
    r = login(client, admin["email"])
    assert r.headers["Location"].endswith("/login/2fa")
    page = client.get("/login/2fa").get_data(as_text=True)
    assert "secret-key" not in page  # existing secret is never shown again
    token = csrf_token(client, "/login/2fa")
    for _ in range(5):
        client.post("/login/2fa", data={"csrf_token": token, "code": "000000"})
    assert get_user(db, admin["id"]).locked_until is not None
    assert login(client, admin["email"], totp_secret=admin["secret"]).status_code in (302, 401)
    assert client.get("/").status_code == 302  # still locked → not signed in


def test_pending_2fa_expires(client: Any, admin: dict[str, Any]) -> None:
    with freeze_time(utcnow()) as frozen:
        login(client, admin["email"])
        frozen.tick(timedelta(minutes=6))
        r = client.get("/login/2fa")
        assert r.status_code == 302 and r.headers["Location"].endswith("/login")


def test_viewer_with_totp_needs_code(client: Any, db: Session, settings: Settings) -> None:
    _, secret = create_user(db, settings, "v2@example.com", "viewer", totp=True)
    r = login(client, "v2@example.com")
    assert r.headers["Location"].endswith("/login/2fa")
    r = login(client, "v2@example.com", totp_secret=secret)
    assert r.status_code == 302 and r.headers["Location"].endswith("/")


def test_logout(viewer_client: Any) -> None:
    token = csrf_token(viewer_client, "/")
    r = viewer_client.post("/logout", data={"csrf_token": token})
    assert r.status_code == 302
    assert viewer_client.get("/").status_code == 302


def test_idle_timeout(app: Flask, viewer: dict[str, Any], settings: Settings) -> None:
    with freeze_time(utcnow()) as frozen:
        c = _https_client(app)
        login(c, viewer["email"])
        frozen.tick(timedelta(minutes=settings.session_idle_minutes - 1))
        # background polling does not count as activity...
        assert c.get("/api/notifications/summary").status_code == 200
        frozen.tick(timedelta(minutes=2))
        r = c.get("/api/notifications/summary")
        assert r.status_code == 401 and r.get_json() == {"error": "session_expired"}
        assert c.get("/").status_code == 302


def test_activity_extends_session(app: Flask, viewer: dict[str, Any], settings: Settings) -> None:
    with freeze_time(utcnow()) as frozen:
        c = _https_client(app)
        login(c, viewer["email"])
        for _ in range(3):
            frozen.tick(timedelta(minutes=settings.session_idle_minutes - 5))
            assert c.get("/calls").status_code == 200


def test_deactivated_user_is_signed_out(viewer_client: Any, db: Session, viewer: dict[str, Any]) -> None:
    row = get_user(db, viewer["id"])
    row.active = False
    db.commit()
    assert viewer_client.get("/").status_code == 302
    assert login(viewer_client, viewer["email"]).status_code == 401


def test_csrf_required(client: Any, viewer: dict[str, Any], viewer_client: Any) -> None:
    r = client.post("/login", data={"email": viewer["email"], "password": PASSWORD})
    assert r.status_code == 400
    assert viewer_client.post("/api/notifications/read-all", json={}).status_code == 400
    assert viewer_client.post("/account/password", data={"current_password": PASSWORD}).status_code == 400


def test_open_redirect_blocked(client: Any, viewer: dict[str, Any]) -> None:
    token = csrf_token(client, "/login")
    r = client.post("/login", data={"csrf_token": token, "email": viewer["email"], "password": PASSWORD,
                                    "next": "//evil.example.com/"})
    assert r.headers["Location"].endswith("/") and "evil" not in r.headers["Location"]


def test_next_redirect_after_login(client: Any, viewer: dict[str, Any]) -> None:
    token = csrf_token(client, "/login")
    r = client.post("/login", data={"csrf_token": token, "email": viewer["email"], "password": PASSWORD,
                                    "next": "/calls?status=failed"})
    assert r.headers["Location"].endswith("/calls?status=failed")


def test_promoted_viewer_without_2fa_cannot_use_admin_pages(viewer_client: Any, db: Session,
                                                              viewer: dict[str, Any]) -> None:
    row = get_user(db, viewer["id"])
    row.role = "admin"
    db.commit()
    r = viewer_client.get("/users")
    assert r.status_code == 403 and "two-factor" in r.get_data(as_text=True)


def test_security_headers(client: Any) -> None:
    r = client.get("/login")
    csp = r.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Cache-Control"] == "no-store"


def test_session_cookie_flags_in_production(tmp_path: Path, engine: Any, viewer: dict[str, Any]) -> None:
    from app.dashboard import create_app

    env = fake_env("postgresql+psycopg://u:p@localhost/x", tmp_path, ENV="production")
    prod = create_app(load_settings(DASHBOARD, environ=env), engine=engine)
    assert prod.config["SESSION_COOKIE_SECURE"] is True
    assert prod.config["SESSION_COOKIE_HTTPONLY"] is True
    assert prod.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    c = _https_client(prod)
    login(c, viewer["email"])
    cookie = next(h for h in c.get("/").headers.getlist("Set-Cookie") if h.startswith("calltx_session="))
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert "Strict-Transport-Security" in c.get("/login").headers


class TestIpAllowlist:
    @pytest.fixture
    def env_overrides(self) -> dict[str, str]:
        return {"DASHBOARD_ALLOWED_IPS": "10.1.2.3, 192.168.0.0/24"}

    def test_blocks_other_addresses(self, client: Any) -> None:
        assert client.get("/login").status_code == 403
        assert client.get("/login", environ_base={"REMOTE_ADDR": "192.168.0.77"}).status_code == 200
        assert client.get("/login", environ_base={"REMOTE_ADDR": "10.1.2.3"}).status_code == 200


class TestDevAutoLogin:
    @pytest.fixture
    def env_overrides(self) -> dict[str, str]:
        return {"DEV_AUTO_LOGIN": "true", "ENV": "demo"}

    @pytest.fixture
    def db_url(self, tmp_path: Path) -> str:  # auto-login is demo-only, and demo means SQLite here
        return f"sqlite:///{(tmp_path / 'dev.db').as_posix()}"

    def test_signs_in_first_admin_from_localhost(self, client: Any, admin: dict[str, Any], db: Session) -> None:
        r = client.get("/")
        assert r.status_code == 200 and "automatic sign-in is ON" in r.get_data(as_text=True)
        assert client.get("/users").status_code == 200  # admin pages work (treated as 2FA'd)
        r = client.get("/login")
        assert r.status_code == 302 and r.headers["Location"].endswith("/")
        assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "dev_auto_login")) == 1

    def test_not_from_other_machines(self, client: Any, admin: dict[str, Any]) -> None:
        r = client.get("/", environ_base={"REMOTE_ADDR": "192.168.1.50"})
        assert r.status_code == 302 and "/login" in r.headers["Location"]

    def test_without_admin_shows_login(self, client: Any) -> None:
        assert client.get("/").status_code == 302
        assert client.get("/login").status_code == 200


def test_dev_auto_login_refused_outside_demo(tmp_path: Path) -> None:
    from app.config import ConfigError

    for env_name in ("production", "staging"):
        env = fake_env("postgresql+psycopg://u:p@localhost/x", tmp_path, ENV=env_name, DEV_AUTO_LOGIN="true")
        with pytest.raises(ConfigError, match="DEV_AUTO_LOGIN is only allowed when ENV=demo"):
            load_settings(DASHBOARD, environ=env)


def test_dev_auto_login_off_by_default(client: Any, admin: dict[str, Any]) -> None:
    r = client.get("/")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
