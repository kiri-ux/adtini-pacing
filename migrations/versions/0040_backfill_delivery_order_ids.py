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
    # The backfill used to run here, but one UPDATE over years of delivery
    # outlasted the pre-deploy step and failed the deploy (12/11). It now runs
    # in month batches from the ingest sweep: ingest.backfill.fill_blank_order_ids.
    pass


def downgrade() -> None:
    pass
