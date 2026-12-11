"""adtini v2 orders posted by the adtini poller, for the launcher.

Revision ID: 0037_adtini_orders
Revises: 0036_pin_live_migrated_2
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0037_adtini_orders"
down_revision = "0036_pin_live_migrated_2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "adtini_orders",
        sa.Column("adtini_order", sa.String(64), primary_key=True),
        sa.Column("partner", sa.String(200)),
        sa.Column("legacy_id", sa.String(64)),
        sa.Column("client", sa.String(300)),
        sa.Column("order_status", sa.String(120)),
        sa.Column("event", sa.String(40)),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("first_seen", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    )
    op.create_index("ix_adtini_orders_partner", "adtini_orders", ["partner"])
    op.create_index("ix_adtini_orders_legacy_id", "adtini_orders", ["legacy_id"])
    op.create_index("ix_adtini_orders_updated_at", "adtini_orders", ["updated_at"])


def downgrade() -> None:
    op.drop_table("adtini_orders")
