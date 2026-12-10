"""Demo seed data, Alembic migration, and the dashboard entry points."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session

from app.config import DASHBOARD, PROJECT_ROOT, load_settings
from app.db import Base, Call, DashboardUser, Notification, RcExtension, Run, SelectionRule, make_engine
from app.demo import DemoNotAllowed, reset, seed
from tests.conftest import create_user, fake_env


@pytest.mark.parametrize("env", ["production", "staging"])
def test_seed_refuses_outside_demo(env: str, db: Session, settings: Any) -> None:
    from dataclasses import replace

    with pytest.raises(DemoNotAllowed):
        seed(db, replace(settings, env=env))


def test_seed_content(db: Session, settings: Any) -> None:
    create_user(db, settings, "admin@example.com", "admin")
    result = seed(db, settings)
    db.commit()
    assert 290 <= result.calls <= 320
    statuses = set(result.statuses)
    assert {"synced", "failed", "not_selected", "skipped", "expired", "selected", "downloaded", "transcribed"} <= statuses
    failed = list(db.scalars(select(Call).where(Call.status == "failed")))
    assert len({c.failed_step for c in failed}) >= 3 and len({c.attempt_count for c in failed}) >= 3
    assert 8 <= db.scalar(select(func.count()).select_from(RcExtension)) <= 10
    assert db.scalar(select(func.count()).select_from(SelectionRule)) >= 3
    notes = list(db.scalars(select(Notification)))
    assert 12 <= len(notes) <= 20
    assert {n.level for n in notes} == {"info", "warning", "error"}
    assert any(n.read_at for n in notes) and any(n.resolved_at for n in notes)
    assert db.scalar(select(func.count()).select_from(Run)) > 100
    fake = re.compile(r"^\+91900000\d{4}$")
    assert all(fake.match(c.customer_number) for c in db.scalars(select(Call)) if c.customer_number)
    assert result.transcripts_written > 0
    assert all(p.name.startswith("demo-") for p in settings.transcript_dir.iterdir())


def test_reset_keeps_users(db: Session, settings: Any) -> None:
    create_user(db, settings, "keep@example.com", "viewer")
    seed(db, settings, n_calls=30)
    db.commit()
    reset(db, settings)
    db.commit()
    assert db.scalar(select(func.count()).select_from(Call)) == 0
    assert db.scalar(select(func.count()).select_from(DashboardUser)) == 1
    assert not list(settings.transcript_dir.glob("demo-*.txt"))


def _alembic_config(connection: Any) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.attributes["connection"] = connection
    cfg.attributes["configure_logger"] = False
    return cfg


def test_migration_matches_models(settings: Any) -> None:
    engine = make_engine(settings)
    Base.metadata.drop_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    with engine.begin() as conn:
        command.upgrade(_alembic_config(conn), "head")
    with engine.connect() as conn:
        mc = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(mc, Base.metadata)
    # Alembic cannot compare expression indexes such as "start_time DESC"; check that one by name instead.
    expression_indexes = {"ix_calls_start_time_desc"}
    diff = [d for d in diff if not (d[0] in ("add_index", "remove_index") and d[1].name in expression_indexes)]
    assert diff == [], diff
    assert "ix_calls_start_time_desc" in {ix["name"] for ix in inspect(engine).get_indexes("calls")}
    tables = set(inspect(engine).get_table_names())
    assert {"calls", "selection_rules", "notifications", "runs", "checkpoints", "oauth_tokens", "rc_extensions",
            "zoho_users", "dashboard_users", "audit_log"} <= tables
    with engine.begin() as conn:
        command.downgrade(_alembic_config(conn), "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    engine.dispose()


def test_passenger_entry_point(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_url: str) -> None:
    """passenger_wsgi.py builds the app from .env (here a temporary one)."""
    import importlib.util

    env_file = tmp_path / "test.env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in fake_env(db_url, tmp_path).items()))
    for key in ("ENV", "SECRET_KEY", "TOKEN_ENCRYPTION_KEY", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CALLTX_ENV_FILE", str(env_file))
    spec = importlib.util.spec_from_file_location("passenger_wsgi_test", PROJECT_ROOT / "passenger_wsgi.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    assert module.application.name == "app.dashboard"
    assert module.application.test_client().get("/login", base_url="https://localhost").status_code == 200


def test_dashboard_refuses_to_start_without_secret(tmp_path: Path) -> None:
    from app.config import ConfigError

    env = fake_env("sqlite:///x.db", tmp_path)
    del env["SECRET_KEY"]
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        load_settings(DASHBOARD, environ=env)
