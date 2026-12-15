"""Stored Monthly Impressions reports, so the page opens without a rebuild.

Revision ID: 0041_monthly_reports
Revises: 0040_backfill_delivery_order_ids
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0041_monthly_reports"
down_revision = "0040_backfill_delivery_order_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monthly_reports",
        sa.Column("month", sa.Date(), primary_key=True),
        sa.Column("data_stamp", sa.String(40), nullable=False),
        sa.Column("build", sa.String(64), nullable=False),
        sa.Column("built_at", sa.DateTime()),
        sa.Column("rows", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("monthly_reports")
