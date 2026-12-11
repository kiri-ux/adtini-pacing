"""StackAdapt launcher usage log.

Revision ID: 0038_launcher_activity
Revises: 0037_adtini_orders
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0038_launcher_activity"
down_revision = "0037_adtini_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "launcher_activity",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", sa.DateTime()),
        sa.Column("user", sa.String(120)),
        sa.Column("action", sa.String(120), nullable=False),
        sa.Column("lines", sa.Text()),
        sa.Column("status", sa.Integer()),
        sa.Column("detail", sa.Text()),
    )
    op.create_index("ix_launcher_activity_at", "launcher_activity", ["at"])
    op.create_index("ix_launcher_activity_user", "launcher_activity", ["user"])


def downgrade() -> None:
    op.drop_table("launcher_activity")
