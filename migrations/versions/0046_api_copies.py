"""Last built copy of the slow API lists, kept across deploys.

Revision ID: 0046_api_copies
Revises: 0045_launcher_line_edits
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0046_api_copies"
down_revision = "0045_launcher_line_edits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "api_copies",
        sa.Column("name", sa.String(100), primary_key=True),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("meta", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("api_copies")
