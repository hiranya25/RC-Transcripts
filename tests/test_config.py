"""Settings loading and per-component validation (CLAUDE.md §5)."""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app import config as cfg
from app.config import ConfigError, Secret, load_settings


@pytest.fixture
def base_env(tmp_path: Path) -> dict[str, str]:
    return {
        "ENV": "production",
        "SECRET_KEY": secrets.token_urlsafe(48),
        "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "DATABASE_URL": "postgresql+psycopg://u:p@localhost:5432/calltx",
    }


def test_dashboard_starts_without_ringcentral_zoho_whisper(base_env: dict[str, str]) -> None:
    s = load_settings(cfg.DASHBOARD, environ=base_env)
    assert s.env == "production"
    assert s.zoho_client_id is None and s.rc_jwt is None


def test_missing_secret_names_key_not_value(base_env: dict[str, str]) -> None:
    env = dict(base_env)
    del env["SECRET_KEY"]
    with pytest.raises(ConfigError) as exc:
        load_settings(cfg.DASHBOARD, environ=env)
    message = str(exc.value)
    assert "SECRET_KEY" in message
    for value in base_env.values():
        if len(value) > 12:
            assert value not in message


def test_poller_and_zoho_require_their_keys(base_env: dict[str, str]) -> None:
    with pytest.raises(ConfigError) as exc:
        load_settings(cfg.POLLER, environ=base_env)
    for key in ["RC_CLIENT_ID", "RC_CLIENT_SECRET", "RC_JWT"]:
        assert key in str(exc.value)
    with pytest.raises(ConfigError) as exc:
        load_settings({cfg.GENERAL, cfg.ZOHO}, environ=base_env)
    for key in ["ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN", "ZOHO_DEFAULT_OWNER_EMAIL"]:
        assert key in str(exc.value)


def test_worker_needs_zoho_not_ringcentral(base_env: dict[str, str]) -> None:
    env = dict(base_env, ZOHO_CLIENT_ID="a", ZOHO_CLIENT_SECRET="b", ZOHO_REFRESH_TOKEN="c",
               ZOHO_DEFAULT_OWNER_EMAIL="owner@example.com")
    s = load_settings(cfg.WORKER, environ=env)
    assert s.rc_jwt is None and s.zoho_refresh_token is not None


def test_placeholders_count_as_missing(base_env: dict[str, str]) -> None:
    env = dict(base_env, SECRET_KEY="YOUR_SECRET_KEY")
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        load_settings(cfg.DASHBOARD, environ=env)
    env = dict(base_env, DATABASE_URL="postgresql+psycopg://YOUR_DB_USER:YOUR_DB_PASSWORD@localhost/x")
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        load_settings(cfg.DASHBOARD, environ=env)


def test_invalid_fernet_key(base_env: dict[str, str]) -> None:
    env = dict(base_env, TOKEN_ENCRYPTION_KEY="not-a-key")
    with pytest.raises(ConfigError, match="TOKEN_ENCRYPTION_KEY is not a valid Fernet key"):
        load_settings(cfg.DASHBOARD, environ=env)


def test_short_secret_key_rejected(base_env: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match="SECRET_KEY must be at least 32"):
        load_settings(cfg.DASHBOARD, environ=dict(base_env, SECRET_KEY="short"))


def test_production_requires_postgres(base_env: dict[str, str]) -> None:
    env = dict(base_env, DATABASE_URL="sqlite:///x.db")
    with pytest.raises(ConfigError, match="PostgreSQL"):
        load_settings(cfg.DASHBOARD, environ=env)
    assert load_settings(cfg.DASHBOARD, environ=dict(env, ENV="demo")).is_demo


def test_bad_values_reported(base_env: dict[str, str]) -> None:
    env = dict(base_env, ENV="prod", SESSION_IDLE_MINUTES="soon", DASHBOARD_SHOW_TRANSCRIPTS="maybe",
               DASHBOARD_ALLOWED_IPS="10.0.0.1, nonsense", TIMEZONE_DISPLAY="Mars/Base")
    with pytest.raises(ConfigError) as exc:
        load_settings(cfg.DASHBOARD, environ=env)
    msg = str(exc.value)
    for fragment in ["ENV must be", "SESSION_IDLE_MINUTES", "DASHBOARD_SHOW_TRANSCRIPTS", "DASHBOARD_ALLOWED_IPS", "TIMEZONE_DISPLAY"]:
        assert fragment in msg


def test_defaults_and_parsing(base_env: dict[str, str]) -> None:
    s = load_settings(cfg.DASHBOARD, environ=dict(base_env, DASHBOARD_ALLOWED_IPS="203.0.113.7, 10.0.0.0/8",
                                                  DASHBOARD_SHOW_TRANSCRIPTS="true", AUDIO_DIR="data/audio"))
    assert s.timezone_display == "Asia/Kolkata"
    assert s.session_idle_minutes == 30
    assert s.rc_recording_retention_days == 90
    assert s.dashboard_show_transcripts is True
    assert len(s.dashboard_allowed_ips) == 2
    assert s.audio_dir == cfg.PROJECT_ROOT / "data" / "audio"
    assert s.transcript_dir == cfg.PROJECT_ROOT / "storage" / "transcripts"


def test_secrets_never_in_repr(base_env: dict[str, str]) -> None:
    s = load_settings(cfg.DASHBOARD, environ=base_env)
    text = repr(s) + str(s)
    for key in ("SECRET_KEY", "TOKEN_ENCRYPTION_KEY", "DATABASE_URL"):
        assert base_env[key] not in text
    assert str(s.secret_key) == "***" and repr(s.secret_key) == "***"
    assert f"{s.database_url}" == "***"
    assert s.secret_key.reveal() == base_env["SECRET_KEY"]


def test_secret_status_reports_presence_only(base_env: dict[str, str]) -> None:
    s = load_settings(cfg.DASHBOARD, environ=base_env)
    status = {key: configured for key, _c, configured in s.secret_status()}
    assert status["SECRET_KEY"] is True and status["RC_JWT"] is False
    flat = repr(s.secret_status())
    assert base_env["SECRET_KEY"] not in flat


def test_secret_wrapper() -> None:
    a, b = Secret("x" * 10), Secret("x" * 10)
    assert a == b and bool(a) and not bool(Secret(""))
    assert "x" not in f"{a!r} {a!s}"


def test_require_component(base_env: dict[str, str]) -> None:
    s = load_settings(cfg.DASHBOARD, environ=base_env)
    s.require(cfg.GENERAL)
    with pytest.raises(ConfigError):
        s.require(cfg.ZOHO)


def test_env_file_loading_and_process_env_wins(tmp_path: Path, base_env: dict[str, str],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(base_env) + ["SESSION_IDLE_MINUTES", "CALLTX_ENV_FILE"]:
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in base_env.items()) + "\nSESSION_IDLE_MINUTES=15\n")
    s = load_settings(cfg.DASHBOARD, env_file=env_file)
    assert s.session_idle_minutes == 15
    monkeypatch.setenv("SESSION_IDLE_MINUTES", "45")
    assert load_settings(cfg.DASHBOARD, env_file=env_file).session_idle_minutes == 45


def test_unknown_component() -> None:
    with pytest.raises(ConfigError):
        load_settings({"nope"}, environ={})


def test_bootstrap_password_policy(base_env: dict[str, str]) -> None:
    env = dict(base_env, INITIAL_ADMIN_EMAIL="a@example.com", INITIAL_ADMIN_PASSWORD="short")
    with pytest.raises(ConfigError, match="INITIAL_ADMIN_PASSWORD needs at least 6 characters, a capital letter and a number"):
        load_settings(cfg.CREATE_ADMIN, environ=env)
