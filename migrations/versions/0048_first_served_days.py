"""Saved months also keep the first days with impressions and with cost.

Revision ID: 0048_first_served_days
Revises: 0047_delivery_months
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0048_first_served_days"
down_revision = "0047_delivery_months"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("delivery_months", sa.Column("first_impressions", sa.Date()))
    op.add_column("delivery_months", sa.Column("first_cost", sa.Date()))
    op.execute("DELETE FROM delivery_months_done")  # saved again, with the new days, after the next load


def downgrade() -> None:
    op.drop_column("delivery_months", "first_cost")
    op.drop_column("delivery_months", "first_impressions")
