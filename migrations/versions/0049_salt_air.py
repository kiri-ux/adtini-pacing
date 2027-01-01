"""Cape Cod Broadcasting is now Salt Air Broadcasting (kiri 1/1/27).

Revision ID: 0049_salt_air
Revises: 0048_first_served_days
"""
from __future__ import annotations

from alembic import op

revision = "0049_salt_air"
down_revision = "0048_first_served_days"
branch_labels = None
depends_on = None

OLD, NEW = "Cape Cod Broadcasting", "Salt Air Broadcasting"


def _rename(old: str, new: str) -> None:
    for table in ("clients", "schedule_entries"):
        op.execute(f"UPDATE {table} SET market = '{new}' WHERE market = '{old}'")


def upgrade() -> None:
    _rename(OLD, NEW)


def downgrade() -> None:
    _rename(NEW, OLD)
