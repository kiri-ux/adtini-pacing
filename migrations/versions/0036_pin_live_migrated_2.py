"""Pin the orders of lines that went live on the migrated tab after 0035.

Revision ID: 0036_pin_live_migrated_2
Revises: 0035_pin_live_migrated
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036_pin_live_migrated_2"
down_revision = "0035_pin_live_migrated"
branch_labels = None
depends_on = None

# Lines that turned "live" on the migrated tab after 0035, 12/1/2026.
LIVE_MIGRATED = [
    '138390', '133899', '133148', '133875', '125096', '133897', '136112',
    '134171', '131520',
]


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT DISTINCT li.order_id FROM line_items li "
            "JOIN orders o ON o.id = li.order_id "
            "WHERE li.external_id IN :ids AND o.external_order_id IS NOT NULL "
            "AND li.order_id NOT IN (SELECT order_id FROM pinned_orders)"
        ).bindparams(sa.bindparam("ids", expanding=True)),
        {"ids": LIVE_MIGRATED},
    ).scalars().all()
    for order_id in rows:
        bind.execute(sa.text("INSERT INTO pinned_orders (order_id) VALUES (:o)"), {"o": order_id})


def downgrade() -> None:
    pass
