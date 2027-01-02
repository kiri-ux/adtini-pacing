"""Database schema.

Two halves that meet in the pacing engine:

* the **order book** (`Client` / `Order` / `LineItem`) - what was sold.
  Imported from the `orders*` drops, with `terms_locked` marking anything a
  buyer has since adjusted by hand so the next import leaves it alone.
* the **delivery feed** (`DailyDelivery` / `IngestedFile`) - what actually
  ran. Rebuilt from the `client-serve*` drops, never hand-edited.

Both kinds of drop land in the same S3 prefix and are told apart by their
filename.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    Boolean,
    false,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql.expression import false as sa_false


class Base(DeclarativeBase):
    pass


# Pacing types, matching the three tabs the buying team keeps by hand.
PACING_IMPRESSION = "impression"
PACING_CLICK = "click"
PACING_EVENT = "event"
PACING_TYPES = (PACING_IMPRESSION, PACING_CLICK, PACING_EVENT)


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    market: Mapped[str | None] = mapped_column(String(200))
    buyer: Mapped[str | None] = mapped_column(String(120))
    container_tag: Mapped[bool | None] = mapped_column(Boolean)

    orders: Mapped[list["Order"]] = relationship(
        back_populates="client", cascade="all, delete-orphan"
    )


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("client_id", "name", name="uq_order_client_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    # Adtini order number, e.g. "52753". Blank for Adlib/beta orders.
    external_order_id: Mapped[str | None] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(400))
    pacing_type: Mapped[str] = mapped_column(String(20), default=PACING_IMPRESSION)
    start_date: Mapped[dt.date | None] = mapped_column(Date)
    end_date: Mapped[dt.date | None] = mapped_column(Date)
    buyer: Mapped[str | None] = mapped_column(String(120))
    # The RZ salesperson (AE) on the order, for the monthly impressions
    # report. Blank on orders that have none (agencies mostly).
    ae: Mapped[str | None] = mapped_column(String(200))
    # Straight from the orders file. Only Insertion Orders get a pacing page;
    # a Cancelled order may still have run before it was cancelled, so it is
    # kept and shown when it has delivery rather than dropped on sight.
    order_type: Mapped[str | None] = mapped_column(String(60), index=True)
    status: Mapped[str | None] = mapped_column(String(60), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str | None] = mapped_column(Text)
    last_adjusted_on: Mapped[dt.date | None] = mapped_column(Date)
    adjustment_note: Mapped[str | None] = mapped_column(String(300))
    # A buyer has adjusted this order's dates or pacing type, so the orders
    # import must not put them back. Mid-flight changes are the normal case,
    # not the exception.
    terms_locked: Mapped[bool] = mapped_column(Boolean, default=False)

    client: Mapped[Client] = relationship(back_populates="orders")
    line_items: Mapped[list["LineItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    strategy_terms: Mapped[list["StrategyTerms"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    notes_log: Mapped[list["DayNote"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )


class LineItem(Base):
    """One line item on an order - a product, with what was sold on it.

    This is the grain the orders file works in, and the grain the sheet's
    "Campaign Elements" rows are read at. The delivery feed is finer (one row
    per strategy within the line item), so several strategies roll up here.

    Sold amounts are stored per pacing type. Only the block matching the
    order's `pacing_type` is read by the engine; the others stay null.
    """

    __tablename__ = "line_items"
    __table_args__ = (
        UniqueConstraint("order_id", "external_id", name="uq_line_item_external"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    name: Mapped[str] = mapped_column(String(400))
    product: Mapped[str | None] = mapped_column(String(120))
    strategy_type: Mapped[str | None] = mapped_column(String(120))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    # The orders file's own line item id. Delivery joins to it, and the next
    # import recognises the row by it rather than by its name.
    external_id: Mapped[str | None] = mapped_column(String(64), index=True)
    # The targeting the client bought on this product, as the orders export
    # lists it - "Retargeting, Categories". The only place the sold
    # strategies exist; the delivery feed says only what ran.
    sold_strategies: Mapped[str | None] = mapped_column(Text)
    # Sold terms here were edited by hand; the import leaves them alone.
    terms_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # How this product paces, when it does not pace the way the rest of the
    # order does. An order carrying Display alongside PPC has one line sold
    # in impressions and another in spend, and pacing both the same way
    # answers neither. Null means "however the order does".
    pacing_type: Mapped[str | None] = mapped_column(String(20))
    # The line item's own status - "IO Live", "IO Complete", "Cancelled".
    # Not the order's: an order runs for as long as its longest line and
    # carries finished and cancelled lines the whole time. Writing the line's
    # status onto the order made whichever line imported last speak for all
    # of them.
    status: Mapped[str | None] = mapped_column(String(60))

    # Flight dates default to the order's when null.
    start_date: Mapped[dt.date | None] = mapped_column(Date)
    end_date: Mapped[dt.date | None] = mapped_column(Date)
    # RZ's own start date. The sync moves a monthly-renewed line's start to
    # its last month (rz_orders._one_month_flight); the Monthly Impressions
    # report still counts it in the months it ran (Dunham, kiri 12/16).
    rz_start_date: Mapped[dt.date | None] = mapped_column(Date)

    # How many months the line is sold for, from RZ or set by hand. Fewer
    # than the calendar months its dates touch means the goal is spread
    # over the flight, not asked in full of every month.
    months_running: Mapped[float | None] = mapped_column(Float)

    # --- impression pacing ---
    monthly_impressions: Mapped[float | None] = mapped_column(Float)
    total_impressions: Mapped[float | None] = mapped_column(Float)
    goal_cpm: Mapped[float | None] = mapped_column(Float)
    # Where `goal_cpm` came from: "rate card", "orders file" or "buyer".
    # Three different CPMs exist for one line item and only the setup rate is
    # the one to pace on, so the page says which is in use.
    goal_cpm_source: Mapped[str | None] = mapped_column(String(20))
    # Restricted categories carry their own, higher, rate card entry.
    restricted: Mapped[bool] = mapped_column(Boolean, default=False)

    # --- click pacing (PPC, LinkedIn) ---
    monthly_spend: Mapped[float | None] = mapped_column(Float)
    total_spend: Mapped[float | None] = mapped_column(Float)
    goal_cpc: Mapped[float | None] = mapped_column(Float)

    # --- event pacing (Performance Max) ---
    client_monthly_budget: Mapped[float | None] = mapped_column(Float)
    client_total_budget: Mapped[float | None] = mapped_column(Float)
    google_monthly_spend: Mapped[float | None] = mapped_column(Float)
    google_total_spend: Mapped[float | None] = mapped_column(Float)
    goal_cpe: Mapped[float | None] = mapped_column(Float)
    monthly_events: Mapped[float | None] = mapped_column(Float)
    total_events: Mapped[float | None] = mapped_column(Float)

    order: Mapped[Order] = relationship(back_populates="line_items")
    campaign_links: Mapped[list["CampaignLink"]] = relationship(
        back_populates="line_item", cascade="all, delete-orphan"
    )


class CampaignLink(Base):
    """A DSP campaign attached to a line item by hand.

    Where the two exports share a line item id the join is automatic and this
    table is not involved. Where they do not - a campaign built before the
    order was written, rebuilt mid-flight, or set up under an id the orders
    file never saw - nothing joins, and the line item reads as having served
    nothing at all. That is not a small discrepancy to leave sitting there: it
    is the difference between "under-pacing" and "the tool cannot see it".

    So this is the buying team saying, explicitly, that this campaign is what
    that line item bought. Held apart from `daily_delivery` because the feed
    is rebuilt from the drops on every sweep and would wipe anything stored
    alongside it; the links are the team's own and outlive the data.

    Older setups shared one DSP campaign across several line items. Linked to
    more than one, each day of the campaign goes to the line item whose dates
    it falls in, so no day is counted twice.
    """

    __tablename__ = "campaign_links"
    __table_args__ = (
        UniqueConstraint(
            "data_source", "campaign_id", "line_item_id", name="uq_campaign_link"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    line_item_id: Mapped[int] = mapped_column(
        ForeignKey("line_items.id", ondelete="CASCADE"), index=True
    )
    data_source: Mapped[str] = mapped_column(String(120))
    campaign_id: Mapped[str] = mapped_column(String(64), index=True)
    # Kept for the page to show after the campaign drops out of the feed's
    # rolling window, when the id alone says nothing to a human.
    campaign_name: Mapped[str | None] = mapped_column(String(400))
    # Ops has confirmed the campaign is built to the order, not merely that
    # its numbers now land somewhere.
    ops_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    linked_by: Mapped[str | None] = mapped_column(String(120))
    # Unticked: a campaign that matches this line item on its id but is not
    # what it bought - an AdLib campaign beside the StackAdapt test of the
    # same line. Its days are left out.
    excluded: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    linked_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    line_item: Mapped["LineItem"] = relationship(back_populates="campaign_links")


class DailyDelivery(Base):
    """One day of delivery for one strategy, aggregated on ingest."""

    __tablename__ = "daily_delivery"
    __table_args__ = (
        UniqueConstraint(
            "date", "data_source", "campaign_id", "strategy_id", name="uq_delivery_grain"
        ),
        Index("ix_delivery_client_date", "client_name", "date"),
        Index("ix_delivery_order_date", "external_order_id", "date"),
        # Every page finds its delivery by line item id.
        Index("ix_delivery_line_item_date", "external_line_item_id", "date"),
        # A hand-made link identifies delivery by this pair, and the unique
        # constraint above leads with the date so it cannot answer for it.
        Index("ix_delivery_campaign", "data_source", "campaign_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    data_source: Mapped[str] = mapped_column(String(120))
    campaign_id: Mapped[str] = mapped_column(String(64))
    strategy_id: Mapped[str] = mapped_column(String(64))

    business_unit: Mapped[str | None] = mapped_column(String(200))
    client_name: Mapped[str | None] = mapped_column(String(300))
    external_order_id: Mapped[str | None] = mapped_column(String(64))
    # The orders file's line item id. This plus `external_order_id` is how a
    # day of delivery finds the line item it was sold under.
    external_line_item_id: Mapped[str | None] = mapped_column(String(64), index=True)
    order_level_name: Mapped[str | None] = mapped_column(String(400))
    line_item_name: Mapped[str | None] = mapped_column(String(400))
    strategy_name: Mapped[str | None] = mapped_column(String(400))
    strategy_type: Mapped[str | None] = mapped_column(String(120))
    product: Mapped[str | None] = mapped_column(String(120))
    restricted: Mapped[str | None] = mapped_column(String(10))
    campaign_name: Mapped[str | None] = mapped_column(String(400))
    campaign_start_date: Mapped[dt.date | None] = mapped_column(Date)

    impressions: Mapped[float] = mapped_column(Float, default=0.0)
    clicks: Mapped[float] = mapped_column(Float, default=0.0)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    conversions: Mapped[float] = mapped_column(Float, default=0.0)
    viewthroughs: Mapped[float] = mapped_column(Float, default=0.0)
    click_conversions: Mapped[float] = mapped_column(Float, default=0.0)
    goal_cpm: Mapped[float | None] = mapped_column(Float)

    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class StrategyTerms(Base):
    """How a line item's sold impressions are split across its strategies.

    Seeded from the buying team's hand-kept sheets, which are the only place
    this split exists - the orders drop stops at the product line item and
    the delivery drop only says what ran. Owned by the tool once seeded; the
    sheets are not read again.
    """

    __tablename__ = "strategy_terms"
    __table_args__ = (
        # Per product, not per order. An order can carry two Mobile
        # Conquesting line items, and both of them running "MC - Behavioral"
        # is two real rows, not a duplicate.
        UniqueConstraint(
            "order_id", "line_item_id", "label", name="uq_strategy_terms_label"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    # The product this strategy runs under. The sheets split a line item's
    # sold impressions across its targeting, so a strategy belongs to one
    # product, and pacing it needs that product's dates and rate. Null for
    # a row seeded before the product could be worked out.
    line_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("line_items.id", ondelete="CASCADE"), index=True
    )
    label: Mapped[str] = mapped_column(String(300))
    # What the strategy targets, one per line: categories, keywords, places.
    # Typed in on the details page until the adtini forms carry it.
    targets: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The targeting on its own, normalised, so a sold row finds the delivery
    # that ran under it despite the two naming products differently.
    match_key: Mapped[str | None] = mapped_column(String(120), index=True)
    # Delivery groups (group_by_targeting keys) a buyer linked to this row
    # because their names did not pair on their own. One per line.
    linked_keys: Mapped[str | None] = mapped_column(Text, nullable=True)

    monthly_target: Mapped[float | None] = mapped_column(Float)
    total_target: Mapped[float | None] = mapped_column(Float)
    rate: Mapped[float | None] = mapped_column(Float)

    source: Mapped[str | None] = mapped_column(String(200))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    # Added by a buyer rather than seeded from a sheet or the order data.
    # Extra targeting gets bought mid-flight and has to be sayable here.
    added_by_hand: Mapped[bool] = mapped_column(Boolean, default=False)
    # Flagged by a buyer: this strategy shouldn't be serving any more.
    paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())

    order: Mapped["Order"] = relationship(back_populates="strategy_terms")


class DayNote(Base):
    """What a buyer did, or saw, on a given day of an order.

    The hand-kept sheets carry a running commentary beside the numbers -
    "lowered budget", "creative swapped", "client paused for the holiday" -
    and without it a dip in the grid is unexplainable a month later. Kept
    per day rather than per order so it lines up with the delivery it
    explains.
    """

    __tablename__ = "day_notes"
    __table_args__ = (Index("ix_day_notes_order_date", "order_id", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    date: Mapped[dt.date] = mapped_column(Date)
    # Which product the note is about, when it is about one. Null means the
    # note is the order's.
    line_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("line_items.id", ondelete="CASCADE"), index=True
    )
    body: Mapped[str] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now()
    )

    order: Mapped["Order"] = relationship(back_populates="notes_log")

    @property
    def by(self) -> str:
        """Who the note is from, as people see it (kiri 1/2)."""
        return "Launcher push" if self.author == "StackAdapt push" else self.author or ""



class WeeklyCheck(Base):
    """One buyer's weekly look at one product, as the Updates sheet records it.

    The Updates sheet is a row per campaign that a buyer overwrites every
    week - last checked, CTR, served against on pace, what was optimized.
    Overwriting loses the trend the guide asks buyers to watch ("is the CTR
    going up or down"), so each check is kept as its own row. The figures are
    a snapshot of the pacing on the day it was saved, not typed in.
    """

    __tablename__ = "weekly_checks"
    __table_args__ = (
        Index("ix_weekly_checks_line_item", "line_item_id", "checked_on"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    line_item_id: Mapped[int] = mapped_column(
        ForeignKey("line_items.id", ondelete="CASCADE")
    )
    checked_on: Mapped[dt.date] = mapped_column(Date)
    # The last day of delivery the figures below run through.
    data_through: Mapped[dt.date | None] = mapped_column(Date)
    author: Mapped[str | None] = mapped_column(String(120))

    # Snapshot of the pacing when the check was saved.
    ctr: Mapped[float | None] = mapped_column(Float)
    to_date: Mapped[float | None] = mapped_column(Float)
    on_pace: Mapped[float | None] = mapped_column(Float)
    pacing_pct: Mapped[float | None] = mapped_column(Float)
    month_to_date: Mapped[float | None] = mapped_column(Float)
    month_on_pace: Mapped[float | None] = mapped_column(Float)
    month_pacing_pct: Mapped[float | None] = mapped_column(Float)
    conversions: Mapped[float | None] = mapped_column(Float)

    # What the buyer answers.
    tracking_conversions: Mapped[bool | None] = mapped_column(Boolean)
    search_terms_checked: Mapped[bool] = mapped_column(Boolean, default=False)
    optimizations: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now()
    )


class DeliveryStaging(Base):
    """Landing table for a delivery file, before it is aggregated.

    A drop is read in chunks so it never sits in memory whole, but the same
    (date, source, campaign, strategy) can straddle a chunk boundary - a
    strategy running several creatives produces several rows for one day.
    Aggregating per chunk and upserting would let the second chunk overwrite
    the first's total instead of adding to it, quietly undercounting.

    So chunks land here unaggregated and the sum is done once, in the
    database, on the way into `daily_delivery`. Emptied either side of a load;
    it holds nothing between runs.
    """

    __tablename__ = "delivery_staging"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    data_source: Mapped[str] = mapped_column(String(120))
    campaign_id: Mapped[str] = mapped_column(String(64))
    strategy_id: Mapped[str] = mapped_column(String(64))

    business_unit: Mapped[str | None] = mapped_column(String(200))
    client_name: Mapped[str | None] = mapped_column(String(300))
    external_order_id: Mapped[str | None] = mapped_column(String(64))
    external_line_item_id: Mapped[str | None] = mapped_column(String(64))
    order_level_name: Mapped[str | None] = mapped_column(String(400))
    line_item_name: Mapped[str | None] = mapped_column(String(400))
    strategy_name: Mapped[str | None] = mapped_column(String(400))
    strategy_type: Mapped[str | None] = mapped_column(String(120))
    product: Mapped[str | None] = mapped_column(String(120))
    restricted: Mapped[str | None] = mapped_column(String(10))
    campaign_name: Mapped[str | None] = mapped_column(String(400))
    campaign_start_date: Mapped[dt.date | None] = mapped_column(Date)

    impressions: Mapped[float] = mapped_column(Float, default=0.0)
    clicks: Mapped[float] = mapped_column(Float, default=0.0)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    conversions: Mapped[float] = mapped_column(Float, default=0.0)
    viewthroughs: Mapped[float] = mapped_column(Float, default=0.0)
    click_conversions: Mapped[float] = mapped_column(Float, default=0.0)
    goal_cpm: Mapped[float | None] = mapped_column(Float)


class FeedCampaign(Base):
    """Each campaign name the feed has used, and the last day it served, so
    the Campaign links box searches names without reading the delivery
    table (most of a minute, and 10 minutes once, per rebuild)."""

    __tablename__ = "feed_campaigns"

    data_source: Mapped[str] = mapped_column(String(120), primary_key=True)
    campaign_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    campaign_name: Mapped[str] = mapped_column(String(400), primary_key=True)
    last_date: Mapped[dt.date] = mapped_column(Date, index=True)


class RenderTiming(Base):
    """One page build: total seconds and the main steps, for /timings."""

    __tablename__ = "render_timings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    path: Mapped[str] = mapped_column(String(1000))
    seconds: Mapped[float] = mapped_column(Float)
    steps: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    background: Mapped[bool] = mapped_column(Boolean, default=False)
    at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)


class CacheEdit(Base):
    """A save, so every worker drops the pages it made wrong, not only the
    worker that took the save."""

    __tablename__ = "cache_edits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)


class PageSnapshot(Base):
    """The last good copy of a page, zlib-compressed, so a deploy (which
    starts with an empty memory cache) can show it while a fresh one builds."""

    __tablename__ = "page_snapshots"

    path: Mapped[str] = mapped_column(String(1000), primary_key=True)
    body: Mapped[bytes] = mapped_column(LargeBinary)
    built_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)


class ApiCopy(Base):
    """The last built copy of a slow API answer (gzipped), so a deploy starts with it."""

    __tablename__ = "api_copies"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    body: Mapped[bytes] = mapped_column(LargeBinary)
    meta: Mapped[str] = mapped_column(Text)


class DeliveryMonth(Base):
    """One finished month of delivery per campaign and line (rollups.py)."""

    __tablename__ = "delivery_months"
    __table_args__ = (
        Index("ix_delivery_months_line", "external_line_item_id"),
        Index("ix_delivery_months_campaign", "data_source", "campaign_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    month: Mapped[dt.date] = mapped_column(Date, index=True)
    external_order_id: Mapped[str | None] = mapped_column(String(64))
    external_line_item_id: Mapped[str | None] = mapped_column(String(64))
    data_source: Mapped[str] = mapped_column(String(120))
    campaign_id: Mapped[str] = mapped_column(String(64))
    product: Mapped[str | None] = mapped_column(String(120))
    impressions: Mapped[float] = mapped_column(Float)
    clicks: Mapped[float] = mapped_column(Float)
    cost: Mapped[float] = mapped_column(Float)
    conversions: Mapped[float] = mapped_column(Float)
    first_day: Mapped[dt.date] = mapped_column(Date)
    last_day: Mapped[dt.date] = mapped_column(Date)
    # the first days with impressions and with cost; empty when the month had none
    first_impressions: Mapped[dt.date | None] = mapped_column(Date)
    first_cost: Mapped[dt.date | None] = mapped_column(Date)


class DeliveryMonthDone(Base):
    """A month whose `delivery_months` rows match the daily rows."""

    __tablename__ = "delivery_months_done"

    month: Mapped[dt.date] = mapped_column(Date, primary_key=True)


class PinnedOrder(Base):
    """An order starred for the Pinned page. Kept on the server so pins
    follow the buyer across browsers."""

    __tablename__ = "pinned_orders"

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    pinned_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)


class IngestedFile(Base):
    """Ingest log, so a re-run skips files already loaded."""

    __tablename__ = "ingested_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    s3_key: Mapped[str] = mapped_column(String(600), unique=True, index=True)
    # "delivery" or "orders", decided by the filename.
    kind: Mapped[str] = mapped_column(String(20), default="delivery")
    etag: Mapped[str | None] = mapped_column(String(120))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    rows_read: Mapped[int | None] = mapped_column(Integer)
    rows_written: Mapped[int | None] = mapped_column(Integer)
    min_date: Mapped[dt.date | None] = mapped_column(Date)
    max_date: Mapped[dt.date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="ok")
    message: Mapped[str | None] = mapped_column(Text)
    # Columns the file carried that the importer did not recognise. Surfaced
    # on the Data page so a changed export is noticed rather than silently
    # half-read.
    unmapped_columns: Mapped[str | None] = mapped_column(Text)
    # Rows already stored on a campaign-day this file covers, whose strategy
    # the file did not mention. A strategy that stops mid-flight can drop out
    # of later reports rather than reporting zeroes, and the merge replaces
    # per grain rather than per day - so the old rows stay and the day reads
    # high by whatever that strategy last served. Counted, never deleted:
    # the count is what says whether the case is real.
    stale_rows: Mapped[int | None] = mapped_column(Integer)
    stale_impressions: Mapped[float | None] = mapped_column(Float)
    ingested_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class SaAlert(Base):
    """One StackAdapt pacing alert from the launcher's nightly run.

    Posted by adtini-launcher `rebalance.py` (POST /api/sa-alerts). Each post
    replaces that run date's rows; pages show only the newest run date, so an
    alert that stops firing drops off the next morning.
    """

    __tablename__ = "sa_alerts"
    __table_args__ = (Index("ix_sa_alerts_line_item", "external_line_item_id", "run_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_date: Mapped[dt.date] = mapped_column(Date, index=True)
    external_order_id: Mapped[str | None] = mapped_column(String(64))
    external_line_item_id: Mapped[str | None] = mapped_column(String(64))
    group_id: Mapped[str | None] = mapped_column(String(64))
    group_name: Mapped[str | None] = mapped_column(String(400))
    campaign_id: Mapped[str | None] = mapped_column(String(64))
    campaign_name: Mapped[str | None] = mapped_column(String(400))
    # "high_cpm_overshare" or "low_ecpm"
    kind: Mapped[str] = mapped_column(String(40))
    alert: Mapped[str | None] = mapped_column(Text)
    adjustment: Mapped[str | None] = mapped_column(Text)
    # "dry run", "applied", or "error: ..."
    status: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class AdtiniOrder(Base):
    """One adtini v2 order, as the adtini poller last saw it.

    Posted by the poller (POST /api/adtini/orders) every time an order is new,
    changed or drops off the active list. The launcher reads them back
    (GET /api/adtini/orders) so buyers can build from adtini orders. The full
    record the poller sent is kept in `payload` (JSON), products included.
    """

    __tablename__ = "adtini_orders"

    adtini_order: Mapped[str] = mapped_column(String(64), primary_key=True)
    partner: Mapped[str | None] = mapped_column(String(200), index=True)
    legacy_id: Mapped[str | None] = mapped_column(String(64), index=True)
    client: Mapped[str | None] = mapped_column(String(300))
    order_status: Mapped[str | None] = mapped_column(String(120))
    event: Mapped[str | None] = mapped_column(String(40))
    payload: Mapped[str] = mapped_column(Text)
    first_seen: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)


class LauncherLineEdits(Base):
    """kiri 12/21: the launcher's review edits for one line (JSON), so every buyer sees the same edits."""

    __tablename__ = "launcher_line_edits"

    line_item_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    data: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=dt.datetime.utcnow)
    updated_by: Mapped[str | None] = mapped_column(String(120))


class LauncherActivity(Base):
    """One thing someone did in the StackAdapt launcher (opened it, pushed drafts, ran a check...).

    Posted by the launcher (POST /api/launcher/activity); read back for its Activity page.
    """

    __tablename__ = "launcher_activity"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    user: Mapped[str | None] = mapped_column(String(120), index=True)
    action: Mapped[str] = mapped_column(String(120))
    lines: Mapped[str | None] = mapped_column(Text)
    status: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[str | None] = mapped_column(Text)


class ScheduleEntry(Base):
    """One partner on one buyer's update day, from the Weekly Campaign Update
    Schedule sheet (tab "Update Schedule").

    The sheet is the source of truth: each load replaces every row, so a
    partner moved to another day or buyer in the sheet moves here too.
    """

    __tablename__ = "schedule_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The sheet's partner name, which is the orders drop's business unit
    # (Client.market) give or take spacing and case.
    market: Mapped[str] = mapped_column(String(200))
    # 0 = Monday ... 4 = Friday
    weekday: Mapped[int] = mapped_column(Integer, index=True)
    buyer: Mapped[str] = mapped_column(String(120), index=True)
    email: Mapped[str | None] = mapped_column(String(200))


class MonthlyReport(Base):
    """The Monthly Impressions report as last built, so the page opens at
    once: the nightly sweep builds it, a deploy doesn't lose it."""

    __tablename__ = "monthly_reports"

    month: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    # max(ingested_files.ingested_at) and the code build it was made from.
    data_stamp: Mapped[str] = mapped_column(String(40))
    build: Mapped[str] = mapped_column(String(64))
    built_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    rows: Mapped[str] = mapped_column(Text)
    # A closed month locks on the 2nd of the next month: later RZ edits
    # (re-dated or cancelled lines) can't change it (kiri 12/16).
    frozen: Mapped[bool] = mapped_column(Boolean, default=False)


class MonthlyNote(Base):
    """A note typed on a Monthly Impressions row, kept per month and row."""

    __tablename__ = "monthly_notes"
    month: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    row_key: Mapped[str] = mapped_column(String(400), primary_key=True)
    body: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
