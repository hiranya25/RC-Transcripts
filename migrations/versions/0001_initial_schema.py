"""Initial schema (CLAUDE.md section 6).

Revision ID: 0001
Revises:
Create Date: 2026-11-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
JSONT = postgresql.JSONB().with_variant(sa.JSON(), "sqlite")
TS = sa.DateTime(timezone=True)
NOW = sa.text("CURRENT_TIMESTAMP")


def upgrade() -> None:
    op.create_table(
        "dashboard_users",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False, server_default=sa.text("'viewer'")),
        sa.Column("totp_secret_encrypted", sa.Text()),
        sa.Column("failed_logins", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("locked_until", TS),
        sa.Column("last_login", TS),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "calls",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("rc_call_id", sa.Text(), nullable=False, unique=True),
        sa.Column("rc_session_id", sa.Text()),
        sa.Column("recording_id", sa.Text()),
        sa.Column("recording_content_uri", sa.Text()),
        sa.Column("direction", sa.Text()),
        sa.Column("from_number", sa.Text()),
        sa.Column("to_number", sa.Text()),
        sa.Column("customer_number", sa.Text()),
        sa.Column("agent_extension_id", sa.Text()),
        sa.Column("agent_name", sa.Text()),
        sa.Column("agent_email", sa.Text()),
        sa.Column("start_time", TS),
        sa.Column("duration_sec", sa.Integer()),
        sa.Column("selected_by", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("failed_step", sa.Text()),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", TS, nullable=False, server_default=NOW),
        sa.Column("last_error", sa.Text()),
        sa.Column("locked_by", sa.Text()),
        sa.Column("locked_at", TS),
        sa.Column("language", sa.Text()),
        sa.Column("transcribe_seconds", sa.Numeric()),
        sa.Column("transcript_path", sa.Text()),
        sa.Column("translation_path", sa.Text()),
        sa.Column("transcript_chars", sa.Integer()),
        sa.Column("zoho_module", sa.Text()),
        sa.Column("zoho_parent_id", sa.Text()),
        sa.Column("zoho_call_id", sa.Text()),
        sa.Column("raw_data", JSONT),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
    )
    op.create_index("ix_calls_status_next_attempt", "calls", ["status", "next_attempt_at"])
    op.create_index("ix_calls_start_time_desc", "calls", [sa.text("start_time DESC")])
    op.create_index("ix_calls_customer_number", "calls", ["customer_number"])
    op.create_index("ix_calls_agent_extension_id", "calls", ["agent_extension_id"])

    op.create_table(
        "call_events",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("call_id", BIGINT, sa.ForeignKey("calls.id", ondelete="CASCADE"), nullable=False),
        sa.Column("at", TS, nullable=False, server_default=NOW),
        sa.Column("from_status", sa.Text()),
        sa.Column("to_status", sa.Text()),
        sa.Column("step", sa.Text()),
        sa.Column("message", sa.Text()),
        sa.Column("actor", sa.Text()),
    )
    op.create_index("ix_call_events_call_id", "call_events", ["call_id"])

    op.create_table(
        "selection_rules",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("label", sa.Text()),
        sa.Column("direction", sa.Text(), nullable=False, server_default=sa.text("'both'")),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by", BIGINT, sa.ForeignKey("dashboard_users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
    )

    op.create_table(
        "notifications",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("level", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("dedupe_key", sa.Text(), nullable=False, unique=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("call_id", BIGINT, sa.ForeignKey("calls.id", ondelete="SET NULL")),
        sa.Column("count", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("first_seen", TS, nullable=False, server_default=NOW),
        sa.Column("last_seen", TS, nullable=False, server_default=NOW),
        sa.Column("read_at", TS),
        sa.Column("resolved_at", TS),
    )
    op.create_index("ix_notifications_last_seen", "notifications", ["last_seen"])

    op.create_table(
        "runs",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("job", sa.Text(), nullable=False),
        sa.Column("started_at", TS, nullable=False, server_default=NOW),
        sa.Column("finished_at", TS),
        sa.Column("ok", sa.Boolean()),
        sa.Column("items_processed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("error", sa.Text()),
    )
    op.create_index("ix_runs_job_started", "runs", ["job", "started_at"])

    op.create_table(
        "checkpoints",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("value", TS),
    )

    op.create_table(
        "oauth_tokens",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column("access_token_encrypted", sa.Text(), nullable=False),
        sa.Column("expires_at", TS),
    )

    op.create_table(
        "rc_extensions",
        sa.Column("extension_id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text()),
        sa.Column("email", sa.Text()),
        sa.Column("extension_number", sa.Text()),
        sa.Column("status", sa.Text()),
        sa.Column("synced_at", TS),
    )

    op.create_table(
        "zoho_users",
        sa.Column("zoho_user_id", sa.Text(), primary_key=True),
        sa.Column("email", sa.Text()),
        sa.Column("name", sa.Text()),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("synced_at", TS),
    )

    op.create_table(
        "audit_log",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("user_id", BIGINT, sa.ForeignKey("dashboard_users.id", ondelete="SET NULL")),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target", sa.Text()),
        sa.Column("details", JSONT),
        sa.Column("at", TS, nullable=False, server_default=NOW),
    )
    op.create_index("ix_audit_log_at", "audit_log", ["at"])
    op.create_index("ix_audit_log_target", "audit_log", ["target"])

    op.create_table(
        "health",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("checked_at", TS, nullable=False, server_default=NOW),
        sa.Column("overall", sa.Text(), nullable=False),
        sa.Column("data", JSONT),
    )


def downgrade() -> None:
    for table in (
        "health",
        "audit_log",
        "zoho_users",
        "rc_extensions",
        "oauth_tokens",
        "checkpoints",
        "runs",
        "notifications",
        "selection_rules",
        "call_events",
        "calls",
        "dashboard_users",
    ):
        op.drop_table(table)
