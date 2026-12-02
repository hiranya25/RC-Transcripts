"""Deployment files and production safeguards (Phase 6, CLAUDE.md §5.1, §14)."""

from __future__ import annotations

import importlib
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.config import DASHBOARD, PROJECT_ROOT, SECRET_KEYS, load_settings
from app.db import Call
from tests.conftest import fake_env

DEPLOY = PROJECT_ROOT / "deploy"
UNITS = ["calltx-worker.service", "calltx-poll.service", "calltx-poll.timer", "calltx-catchup.service",
         "calltx-catchup.timer"]


def _ini(name: str) -> dict[str, str]:
    """Simple key=value view of a unit file (last value wins; comments skipped)."""
    out: dict[str, str] = {}
    for line in (DEPLOY / name).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith(("#", ";", "[")) and "=" in line:
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip()
    return out


def test_all_units_present() -> None:
    for name in UNITS + ["calltx.logrotate", "install_units.sh"]:
        assert (DEPLOY / name).is_file(), name


@pytest.mark.parametrize("name", [u for u in UNITS if u.endswith(".service")])
def test_services_load_secrets_only_from_env_file(name: str) -> None:
    text = (DEPLOY / name).read_text(encoding="utf-8")
    unit = _ini(name)
    assert unit["EnvironmentFile"] == "APP_DIR/.env"
    assert unit["User"] == "CPANEL_USER" and unit["WorkingDirectory"] == "APP_DIR"
    assert not [ln for ln in text.splitlines() if ln.strip().startswith("Environment=")]
    for key in SECRET_KEYS:
        assert f"{key}=" not in text


def test_worker_unit() -> None:
    unit = _ini("calltx-worker.service")
    assert unit["ExecStart"] == "VENV_DIR/bin/python APP_DIR/scripts/worker.py"
    assert unit["Restart"] == "always" and unit["RestartSec"] == "10" and unit["Nice"] == "10"
    assert unit["CPUQuota"] == "CPU_QUOTA"  # filled in by install_units.sh (default 400%)
    assert unit["UMask"] == "0077"


def test_poll_units() -> None:
    assert _ini("calltx-poll.service")["ExecStart"] == (
        "/usr/bin/flock -n /tmp/calltx-poll.lock VENV_DIR/bin/python APP_DIR/scripts/poll.py")
    assert "PrivateTmp" not in _ini("calltx-poll.service")  # the flock file must be shared between runs
    assert _ini("calltx-poll.timer")["OnCalendar"] == "*:0/5"


def test_catchup_units() -> None:
    timer = _ini("calltx-catchup.timer")
    assert timer["OnCalendar"] == "*-*-* 20:30:00 UTC" and timer["Persistent"] == "true"
    assert _ini("calltx-catchup.service")["ExecStart"] == "VENV_DIR/bin/python APP_DIR/scripts/catchup.py"


def test_logrotate_keeps_30_days() -> None:
    text = (DEPLOY / "calltx.logrotate").read_text(encoding="utf-8")
    assert "daily" in text and "rotate 30" in text and "APP_DIR/logs/*.log" in text


def test_install_script() -> None:
    text = (DEPLOY / "install_units.sh").read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash") and "set -euo pipefail" in text
    assert "public_html" in text and "chmod 600" in text and "systemctl daemon-reload" in text
    bash = shutil.which("bash")
    if bash:
        result = subprocess.run([bash, "-n", str(DEPLOY / "install_units.sh")], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_server_files_use_unix_line_endings() -> None:
    for path in [*DEPLOY.iterdir(), PROJECT_ROOT / ".gitattributes"]:
        assert b"\r\n" not in path.read_bytes(), path.name
    rules = (PROJECT_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh            text eol=lf" in rules and "deploy/*        text eol=lf" in rules


def test_file_handler_is_logrotate_friendly_on_linux(tmp_path: Path) -> None:
    from logging.handlers import TimedRotatingFileHandler, WatchedFileHandler

    from app.logging_setup import file_handler

    handler = file_handler(tmp_path / "x.log")
    expected = WatchedFileHandler if os.name == "posix" else TimedRotatingFileHandler
    assert isinstance(handler, expected)
    handler.close()


def test_production_dashboard_refuses_demo_data(tmp_path: Path, engine: Any, db: Session) -> None:
    from app.dashboard import DemoDataInProduction, create_app

    prod = load_settings(DASHBOARD, environ=fake_env("postgresql+psycopg://u:p@localhost/x", tmp_path, ENV="production"))
    create_app(prod, engine=engine)  # empty database: fine
    db.add(Call(rc_call_id="demo-00001abc", status="synced"))
    db.commit()
    with pytest.raises(DemoDataInProduction):
        create_app(prod, engine=engine)


def test_demo_auto_login_impossible_in_production(tmp_path: Path) -> None:
    from app.config import ConfigError

    env = fake_env("postgresql+psycopg://u:p@localhost/x", tmp_path, ENV="production", DEV_AUTO_LOGIN="true")
    with pytest.raises(ConfigError, match="DEV_AUTO_LOGIN"):
        load_settings(DASHBOARD, environ=env)


@pytest.fixture
def check_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "scripts"))
    return importlib.import_module("check_env")


def _write_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str = "", **overrides: str) -> Path:
    values = fake_env("postgresql+psycopg://u:p@localhost/x", tmp_path, ENV="production", **overrides)
    for key in list(values) + ["INITIAL_ADMIN_PASSWORD", "DASHBOARD_SHOW_TRANSCRIPTS", "DASHBOARD_ALLOWED_IPS"]:
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "prod.env"
    path.write_text("\n".join(f"{k}={v}" for k, v in values.items()) + "\n" + extra, encoding="utf-8")
    monkeypatch.setenv("CALLTX_ENV_FILE", str(path))
    return path


def test_check_env_production_warnings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check_env: Any) -> None:
    path = _write_env(tmp_path, monkeypatch, "INITIAL_ADMIN_PASSWORD=" + "x" * 16 + "\nSESSION_IDLE_MINUTES=20  # minutes\n")
    warnings = "\n".join(check_env.production_warnings(path))
    assert "INITIAL_ADMIN_PASSWORD is still in .env" in warnings
    assert "SESSION_IDLE_MINUTES" in warnings and "own line" in warnings
    assert "DASHBOARD_ALLOWED_IPS is empty" in warnings
    assert "x" * 16 not in warnings  # never the value


def test_check_env_clean_production(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check_env: Any) -> None:
    path = _write_env(tmp_path, monkeypatch, DASHBOARD_ALLOWED_IPS="203.0.113.7")
    assert check_env.production_warnings(path) == []


def test_logs_redact_in_files(tmp_path: Path) -> None:
    """End-to-end: configure_logging writes redacted lines to LOG_DIR."""
    from app.logging_setup import configure_logging

    settings = load_settings(DASHBOARD, environ=fake_env(f"sqlite:///{(tmp_path / 'l.db').as_posix()}", tmp_path))
    log = configure_logging(settings, "unit-test")
    log.info("calling +91 90000 12345 with key %s", settings.secret_key.reveal())
    for handler in logging.getLogger().handlers:
        handler.flush()
    text = (settings.log_dir / "unit-test.log").read_text(encoding="utf-8")
    assert "+91XXXXXXXX45" in text and settings.secret_key.reveal() not in text
    for handler in list(logging.getLogger().handlers):
        if getattr(handler, "_calltx", False):
            logging.getLogger().removeHandler(handler)
            handler.close()
