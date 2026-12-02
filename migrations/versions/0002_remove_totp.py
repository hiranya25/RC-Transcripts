"""Remove dashboard two-factor (TOTP): sign-in is email + password only.

Drops ``dashboard_users.totp_secret_encrypted`` so no authenticator secrets remain
stored. Downgrade re-creates the (empty) column.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("dashboard_users") as batch:
        batch.drop_column("totp_secret_encrypted")


def downgrade() -> None:
    with op.batch_alter_table("dashboard_users") as batch:
        batch.add_column(sa.Column("totp_secret_encrypted", sa.Text()))
