"""Notes typed on Monthly Impressions rows.

Revision ID: 0042_monthly_notes
Revises: 0041_monthly_reports
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0042_monthly_notes"
down_revision = "0041_monthly_reports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monthly_notes",
        sa.Column("month", sa.Date(), primary_key=True),
        sa.Column("row_key", sa.String(400), primary_key=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime()),
    )


def downgrade() -> None:
    op.drop_table("monthly_notes")
