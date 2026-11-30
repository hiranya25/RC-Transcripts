"""Database engine, sessions and models (CLAUDE.md §6).

PostgreSQL is the target. Column types fall back to portable equivalents on
SQLite so the test-suite and a quick local demo can run without a server.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    create_engine,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.types import TypeDecorator

from app.config import Settings
from app.timeutil import UTC, utcnow

# ---------------------------------------------------------------------------
# Portable column types
# ---------------------------------------------------------------------------
BigIntPK = BigInteger().with_variant(Integer(), "sqlite")
JSONType = JSONB().with_variant(JSON(), "sqlite")


class UTCDateTime(TypeDecorator):
    """``TIMESTAMPTZ`` that always round-trips as an aware UTC datetime."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime given to a UTC column")
        value = value.astimezone(UTC)
        if dialect.name == "sqlite":
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


NOW = text("CURRENT_TIMESTAMP")


class Base(DeclarativeBase):
    """Declarative base for all models."""


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
STATUSES = (
    "discovered",
    "selected",
    "downloaded",
    "transcribed",
    "synced",
    "not_selected",
    "skipped",
    "failed",
    "expired",
)
#: Statuses that still need work from the pipeline.
PENDING_STATUSES = ("discovered", "selected", "downloaded", "transcribed", "failed")
STEPS = ("download", "transcribe", "zoho_sync", "attachment", "cleanup")
DIRECTIONS = ("Inbound", "Outbound")
RULE_TYPES = ("agent", "number")
RULE_DIRECTIONS = ("inbound", "outbound", "both")
LEVELS = ("info", "warning", "error")
ROLES = ("viewer", "admin")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class Call(Base):
    __tablename__ = "calls"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    rc_call_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    rc_session_id: Mapped[str | None] = mapped_column(Text)
    recording_id: Mapped[str | None] = mapped_column(Text)
    recording_content_uri: Mapped[str | None] = mapped_column(Text)
    direction: Mapped[str | None] = mapped_column(Text)
    from_number: Mapped[str | None] = mapped_column(Text)
    to_number: Mapped[str | None] = mapped_column(Text)
    customer_number: Mapped[str | None] = mapped_column(Text)
    agent_extension_id: Mapped[str | None] = mapped_column(Text)
    agent_name: Mapped[str | None] = mapped_column(Text)
    agent_email: Mapped[str | None] = mapped_column(Text)
    start_time: Mapped[datetime | None] = mapped_column(UTCDateTime)
    duration_sec: Mapped[int | None] = mapped_column(Integer)
    selected_by: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    failed_step: Mapped[str | None] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"), default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, server_default=NOW, default=utcnow
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    locked_by: Mapped[str | None] = mapped_column(Text)
    locked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    language: Mapped[str | None] = mapped_column(Text)
    transcribe_seconds: Mapped[Decimal | None] = mapped_column(Numeric)
    transcript_path: Mapped[str | None] = mapped_column(Text)
    translation_path: Mapped[str | None] = mapped_column(Text)
    transcript_chars: Mapped[int | None] = mapped_column(Integer)
    zoho_module: Mapped[str | None] = mapped_column(Text)
    zoho_parent_id: Mapped[str | None] = mapped_column(Text)
    zoho_call_id: Mapped[str | None] = mapped_column(Text)
    raw_data: Mapped[dict | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, server_default=NOW, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        Index("ix_calls_status_next_attempt", "status", "next_attempt_at"),
        Index("ix_calls_start_time_desc", text("start_time DESC")),
        Index("ix_calls_customer_number", "customer_number"),
        Index("ix_calls_agent_extension_id", "agent_extension_id"),
    )


class CallEvent(Base):
    """Status history of a call (shown on the call detail page)."""

    __tablename__ = "call_events"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    call_id: Mapped[int] = mapped_column(
        BigIntPK, ForeignKey("calls.id", ondelete="CASCADE"), nullable=False, index=True
    )
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)
    from_status: Mapped[str | None] = mapped_column(Text)
    to_status: Mapped[str | None] = mapped_column(Text)
    step: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(Text)  # "system" or "user:<id>"


class SelectionRule(Base):
    __tablename__ = "selection_rules"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str | None] = mapped_column(Text)
    direction: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'both'"), default="both")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)
    created_by: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("dashboard_users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)

    @property
    def selected_by_tag(self) -> str:
        """Value written to ``calls.selected_by`` when this rule matches."""
        return f"rule:{self.type}:{self.id}"


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    level: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    dedupe_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    call_id: Mapped[int | None] = mapped_column(BigIntPK, ForeignKey("calls.id", ondelete="SET NULL"))
    count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"), default=1)
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (Index("ix_notifications_last_seen", "last_seen"),)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    job: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ok: Mapped[bool | None] = mapped_column(Boolean)
    items_processed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"), default=0)
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_runs_job_started", "job", "started_at"),)


class Checkpoint(Base):
    __tablename__ = "checkpoints"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[datetime | None] = mapped_column(UTCDateTime)


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"

    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    access_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class RcExtension(Base):
    __tablename__ = "rc_extensions"

    extension_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    extension_number: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)
    synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class ZohoUser(Base):
    __tablename__ = "zoho_users"

    zoho_user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    email: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)
    synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class DashboardUser(Base):
    __tablename__ = "dashboard_users"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'viewer'"), default="viewer")
    totp_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    failed_logins: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"), default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_login: Mapped[datetime | None] = mapped_column(UTCDateTime)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def has_totp(self) -> bool:
        return bool(self.totp_secret_encrypted)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(BigIntPK, ForeignKey("dashboard_users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict | None] = mapped_column(JSONType)
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)

    __table_args__ = (Index("ix_audit_log_at", "at"), Index("ix_audit_log_target", "target"))


class HealthSnapshot(Base):
    """Latest health-check results written by the poller (§11)."""

    __tablename__ = "health"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, server_default=NOW, default=utcnow)
    overall: Mapped[str] = mapped_column(Text, nullable=False)  # green | amber | red
    data: Mapped[dict | None] = mapped_column(JSONType)


# ---------------------------------------------------------------------------
# Engine / sessions
# ---------------------------------------------------------------------------
def make_engine(settings: Settings, **kwargs: Any) -> Engine:
    """Create an engine from ``DATABASE_URL`` (never logged)."""
    if settings.database_url is None:
        from app.config import ConfigError

        raise ConfigError("missing required setting(s): DATABASE_URL")
    url = settings.database_url.reveal()
    options: dict[str, Any] = {"pool_pre_ping": True, "hide_parameters": True}
    if url.startswith("sqlite"):
        options.pop("pool_pre_ping")
    options.update(kwargs)
    engine = create_engine(url, **options)
    if engine.dialect.name == "sqlite":
        _enable_sqlite_foreign_keys(engine)
    return engine


def _enable_sqlite_foreign_keys(engine: Engine) -> None:
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _fk_pragma(dbapi_connection: Any, _record: Any) -> None:  # pragma: no cover - trivial
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def make_sessionmaker(engine: Engine) -> sessionmaker[Session]:
    """Session factory bound to ``engine``."""
    return sessionmaker(bind=engine, expire_on_commit=False)
