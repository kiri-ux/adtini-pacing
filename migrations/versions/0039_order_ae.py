"""AE (RZ salesperson) on orders, for the monthly impressions report.

Revision ID: 0039_order_ae
Revises: 0038_launcher_activity
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0039_order_ae"
down_revision = "0038_launcher_activity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("ae", sa.String(200)))


def downgrade() -> None:
    op.drop_column("orders", "ae")
