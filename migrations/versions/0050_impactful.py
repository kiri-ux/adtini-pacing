"""Impact Marketing LLC is now Impactful Solutions (kiri 1/1/27).

Revision ID: 0050_impactful
Revises: 0049_salt_air
"""
from __future__ import annotations

from alembic import op

revision = "0050_impactful"
down_revision = "0049_salt_air"
branch_labels = None
depends_on = None

OLD, NEW = "Impact Marketing LLC", "Impactful Solutions"


def _rename(old: str, new: str) -> None:
    for table in ("clients", "schedule_entries"):
        op.execute(f"UPDATE {table} SET market = '{new}' WHERE market = '{old}'")


def upgrade() -> None:
    _rename(OLD, NEW)


def downgrade() -> None:
    _rename(NEW, OLD)
