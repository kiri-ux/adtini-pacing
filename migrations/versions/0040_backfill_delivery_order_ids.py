"""Give delivery rows stored with a blank order id the order their line item
is on. Since 10/1 the feed's zero duplicate rows carried a blank order id and
the merge kept the blank, so those days never reached their order. RZ line
item ids are global; only line ids that sit on exactly one order are filled.

Revision ID: 0040_backfill_delivery_order_ids
Revises: 0039_order_ae
"""
from __future__ import annotations

from alembic import op

revision = "0040_backfill_delivery_order_ids"
down_revision = "0039_order_ae"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # One pass with a join on a precomputed line -> order map. The first
    # version ran a correlated lookup per row, which on years of delivery
    # held the deploy.
    op.execute("""
        UPDATE daily_delivery
        SET external_order_id = m.order_id
        FROM (
            SELECT li.external_id AS line_id, MIN(o.external_order_id) AS order_id
            FROM line_items li JOIN orders o ON o.id = li.order_id
            WHERE o.external_order_id IS NOT NULL AND li.external_id IS NOT NULL
            GROUP BY li.external_id
            HAVING COUNT(DISTINCT o.external_order_id) = 1
        ) AS m
        WHERE daily_delivery.external_line_item_id = m.line_id
          AND (daily_delivery.external_order_id IS NULL
               OR daily_delivery.external_order_id = '')
    """)


def downgrade() -> None:
    pass
