"""Shared fixtures.

Tests never read a real .env: settings are built from an explicit mapping with
fake values generated at runtime. The database is SQLite by default; pass
``--pg-url postgresql+psycopg://...`` to run against PostgreSQL instead
(all tables in that database are dropped and recreated).
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any, Iterator

import pyotp
import pytest
from cryptography.fernet import Fernet
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app import users as user_svc
from app.config import DASHBOARD, Settings, load_settings
from app.db import Base, DashboardUser, make_engine, make_sessionmaker

#: Fake password used for test users (random per run, never a real credential).
PASSWORD = "Pw-" + secrets.token_urlsafe(18)
HOST = "localhost"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--pg-url", default=None, help="PostgreSQL URL to test against (its tables are wiped)")
    parser.addoption("--run-slow", action="store_true", help="also run slow tests (downloads the Whisper 'tiny' model)")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "slow: slow tests (e.g. real Whisper models); run with --run-slow")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-slow"):
        return
    skip = pytest.mark.skip(reason="slow test: run with --run-slow")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)


def fake_env(db_url: str, tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = {
        "ENV": "demo" if db_url.startswith("sqlite") else "staging",
        "SECRET_KEY": secrets.token_urlsafe(48),
        "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "DATABASE_URL": db_url,
        "TRANSCRIPT_DIR": str(tmp_path / "transcripts"),
        "AUDIO_DIR": str(tmp_path / "audio"),
        "LOG_DIR": str(tmp_path / "logs"),
    }
    env.update(overrides)
    return env


@pytest.fixture
def db_url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    pg = request.config.getoption("--pg-url")
    return pg or f"sqlite:///{(tmp_path / 'test.db').as_posix()}"


@pytest.fixture
def env_overrides() -> dict[str, str]:
    """Override in a test module to change settings for the app under test."""
    return {}


@pytest.fixture
def settings(db_url: str, tmp_path: Path, env_overrides: dict[str, str]) -> Settings:
    return load_settings(DASHBOARD, environ=fake_env(db_url, tmp_path, **env_overrides))


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    eng = make_engine(settings)
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine: Engine) -> Iterator[Session]:
    session = make_sessionmaker(engine)()
    yield session
    session.close()


@pytest.fixture
def app(settings: Settings, engine: Engine) -> Flask:
    from app.dashboard import create_app

    application = create_app(settings, engine=engine)
    application.config["TESTING"] = True
    return application


def _https_client(app: Flask) -> FlaskClient:
    client = app.test_client()
    client.environ_base.update(
        {"wsgi.url_scheme": "https", "HTTP_HOST": HOST, "HTTP_REFERER": f"https://{HOST}/", "REMOTE_ADDR": "127.0.0.1"}
    )
    return client


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return _https_client(app)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
_CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')


def csrf_token(client: FlaskClient, path: str = "/login") -> str:
    """Fetch a page and return the CSRF token from its <meta> tag."""
    response = client.get(path)
    match = _CSRF_META.search(response.get_data(as_text=True))
    assert match, f"no CSRF token on {path} (status {response.status_code})"
    return match.group(1)


def create_user(
    db: Session, settings: Settings, email: str, role: str = "viewer", *, totp: bool = False, password: str = PASSWORD
) -> tuple[int, str | None]:
    """Create a dashboard user; returns (id, totp_secret or None)."""
    row = user_svc.create_user(db, email, password, role)
    secret = None
    if totp:
        secret = user_svc.new_totp_secret()
        user_svc.set_totp_secret(settings, row, secret)
    db.commit()
    return row.id, secret


def login(client: FlaskClient, email: str, password: str = PASSWORD, totp_secret: str | None = None) -> Any:
    """Sign in (with the TOTP step when a secret is given)."""
    token = csrf_token(client, "/login")
    response = client.post("/login", data={"csrf_token": token, "email": email, "password": password})
    if totp_secret is not None and response.status_code == 302 and "/login/2fa" in response.headers.get("Location", ""):
        token = csrf_token(client, "/login/2fa")
        response = client.post("/login/2fa", data={"csrf_token": token, "code": pyotp.TOTP(totp_secret).now()})
    return response


def post(client: FlaskClient, path: str, data: dict[str, Any] | None = None, token_page: str = "/account") -> Any:
    """POST a form with a fresh CSRF token."""
    payload = {"csrf_token": csrf_token(client, token_page)}
    payload.update(data or {})
    return client.post(path, data=payload)


@pytest.fixture
def admin(db: Session, settings: Settings) -> dict[str, Any]:
    uid, secret = create_user(db, settings, "admin@example.com", "admin", totp=True)
    return {"id": uid, "email": "admin@example.com", "secret": secret}


@pytest.fixture
def viewer(db: Session, settings: Settings) -> dict[str, Any]:
    uid, _ = create_user(db, settings, "viewer@example.com", "viewer")
    return {"id": uid, "email": "viewer@example.com"}


@pytest.fixture
def admin_client(app: Flask, admin: dict[str, Any]) -> FlaskClient:
    c = _https_client(app)
    r = login(c, admin["email"], totp_secret=admin["secret"])
    assert r.status_code == 302 and r.headers["Location"].endswith("/"), r.headers.get("Location")
    return c


@pytest.fixture
def viewer_client(app: Flask, viewer: dict[str, Any]) -> FlaskClient:
    c = _https_client(app)
    r = login(c, viewer["email"])
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    return c


@pytest.fixture
def seeded(db: Session, settings: Settings, admin: dict[str, Any]) -> Session:
    """A small demo data set (after the admin exists, so actions are attributed)."""
    from app.demo import seed

    seed(db, settings, n_calls=80, rng_seed=7)
    db.commit()
    return db


def get_user(db: Session, user_id: int) -> DashboardUser:
    db.expire_all()
    row = db.get(DashboardUser, user_id)
    assert row is not None
    return row
