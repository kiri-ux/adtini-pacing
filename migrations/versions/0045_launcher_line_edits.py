"""Launcher review edits per line, shared across buyers (kiri 12/21 autosave).

Revision ID: 0045_launcher_line_edits
Revises: 0044_line_items_rz_start_date
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0045_launcher_line_edits"
down_revision = "0044_line_items_rz_start_date"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "launcher_line_edits",
        sa.Column("line_item_id", sa.String(40), primary_key=True),
        sa.Column("data", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime()),
        sa.Column("updated_by", sa.String(120)),
    )


def downgrade() -> None:
    op.drop_table("launcher_line_edits")
