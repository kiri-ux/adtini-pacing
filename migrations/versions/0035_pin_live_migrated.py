"""Pin the orders of every live line on the migrated tab.

Revision ID: 0035_pin_live_migrated
Revises: 0034_strategy_paused
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0035_pin_live_migrated"
down_revision = "0034_strategy_paused"
branch_labels = None
depends_on = None

# Status "live" on the migrated tab, 12/1/2026.
LIVE_MIGRATED = [
    '129830', '128292', '137663', '135930', '135940', '128289', '134566',
    '129829', '139411', '132480', '139424', '137144', '137145', '124569',
    '137503', '132110', '135309', '96497', '123305', '137971', '127274',
    '138749', '133820', '100668', '133297', '135847', '136566', '139578',
    '132214', '135308',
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
