"""Delivery saved month by month, so pages stop adding up the whole history.

Revision ID: 0047_delivery_months
Revises: 0046_api_copies
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0047_delivery_months"
down_revision = "0046_api_copies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "delivery_months",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("external_order_id", sa.String(64)),
        sa.Column("external_line_item_id", sa.String(64)),
        sa.Column("data_source", sa.String(120), nullable=False),
        sa.Column("campaign_id", sa.String(64), nullable=False),
        sa.Column("product", sa.String(120)),
        *[sa.Column(name, sa.Float(), nullable=False) for name in ("impressions", "clicks", "cost", "conversions")],
        sa.Column("first_day", sa.Date(), nullable=False),
        sa.Column("last_day", sa.Date(), nullable=False),
    )
    op.create_index("ix_delivery_months_month", "delivery_months", ["month"])
    op.create_index("ix_delivery_months_line", "delivery_months", ["external_line_item_id"])
    op.create_index("ix_delivery_months_campaign", "delivery_months", ["data_source", "campaign_id"])
    op.create_table("delivery_months_done", sa.Column("month", sa.Date(), primary_key=True))


def downgrade() -> None:
    op.drop_table("delivery_months_done")
    op.drop_table("delivery_months")
