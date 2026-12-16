"""Keep RZ's own start date on a line item.

Revision ID: 0044_line_items_rz_start_date
Revises: 0043_monthly_reports_frozen
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0044_line_items_rz_start_date"
down_revision = "0043_monthly_reports_frozen"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("line_items", sa.Column("rz_start_date", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("line_items", "rz_start_date")
