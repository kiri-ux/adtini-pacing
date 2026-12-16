"""Lock a closed month's Monthly Impressions report.

Revision ID: 0043_monthly_reports_frozen
Revises: 0042_monthly_notes
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0043_monthly_reports_frozen"
down_revision = "0042_monthly_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("monthly_reports",
                  sa.Column("frozen", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("monthly_reports", "frozen")
