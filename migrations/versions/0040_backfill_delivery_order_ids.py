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
    op.execute("""
        UPDATE daily_delivery
        SET external_order_id = (
            SELECT MIN(o.external_order_id)
            FROM line_items li JOIN orders o ON o.id = li.order_id
            WHERE li.external_id = daily_delivery.external_line_item_id
              AND o.external_order_id IS NOT NULL
        )
        WHERE (external_order_id IS NULL OR external_order_id = '')
          AND external_line_item_id IN (
            SELECT li.external_id
            FROM line_items li JOIN orders o ON o.id = li.order_id
            WHERE o.external_order_id IS NOT NULL
            GROUP BY li.external_id
            HAVING COUNT(DISTINCT o.external_order_id) = 1
          )
    """)


def downgrade() -> None:
    pass
