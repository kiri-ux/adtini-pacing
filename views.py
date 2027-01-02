"""Read models for the two things the buying team looks at.

* `order_view` - one order's pacing rows plus its daily grid. The per-order
  sheet, one section.
* `overview` - one line per order across every client. The summary tab.
"""
from __future__ import annotations

import datetime as dt
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import chain

from sqlalchemy import and_, case, false, func, literal, or_, select, tuple_
from sqlalchemy.orm import selectinload

from models import (
    CampaignLink,
    Client,
    DailyDelivery,
    DayNote,
    DeliveryMonth,
    FeedCampaign,
    LineItem,
    Order,
    StrategyTerms,
)
import ratecard
import products
import rollups
import timing
import sheets
from monthly import is_test_client
import team as team_sheet
from orderbook import PACEABLE_ORDER_TYPE, line_item_label
from pacing.calendar import inclusive_days, month_bounds, month_through, month_window
from pacing.engine import (
    DailyPoint,
    DeliveryTotals,
    PacingRow,
    Totals,
    compute_row,
    health,
    month_goal_on,
    total_row,
)


# The rZ export runs early in the morning and carries only part of the day
# before; the next drop fills it in. A newest day under this share of the one
# before it is that partial day.
PARTIAL_DAY_SHARE = 0.5


def partial_delivery_date(session) -> dt.date | None:
    """The newest day in the feed when it is still a partial day, else None."""
    last = session.execute(select(func.max(DailyDelivery.date))).scalar()
    if last is None:
        return None
    rows = dict(session.execute(
        select(DailyDelivery.date, func.sum(DailyDelivery.impressions))
        .where(DailyDelivery.date.in_([last, last - dt.timedelta(days=1)]))
        .group_by(DailyDelivery.date)
    ).all())
    before = float(rows.get(last - dt.timedelta(days=1)) or 0)
    newest = float(rows.get(last) or 0)
    if before and newest < before * PARTIAL_DAY_SHARE:
        return last
    return None


def latest_delivery_date(session) -> dt.date | None:
    """The last full day the feed covers - everything is paced as of this
    date. A partial newest day shows in the grid but is not paced on."""
    last = session.execute(select(func.max(DailyDelivery.date))).scalar()
    if last is not None and partial_delivery_date(session) == last:
        return last - dt.timedelta(days=1)
    return last


def earliest_delivery_date(session) -> dt.date | None:
    """The first day the feed covers.

    Each drop is a rolling 31-day window, so on day one the tool only knows
    about the last month. A flight that started before this date has a
    life-of-flight figure that is short by whatever ran earlier, and the
    pages say so rather than quietly under-reporting. Running the sweep daily
    closes the gap as history accumulates.
    """
    return session.execute(select(func.min(DailyDelivery.date))).scalar()


@dataclass
class _Join:
    """How a day of delivery finds the line item it ran under.

    Two routes, tried in that order:

    * **by id** - the two exports share `order_id` and `line_item_id`, which
      covers most of the book. Delivery carrying no order id was adopted
      under a line item keyed on its own line item id alone; that is the
      second entry in `by_id`.
    * **by link** - a campaign the buying team attached to a line item by
      hand, for the campaigns the ids never matched on.

    The id route wins where both apply, so a campaign that starts matching on
    its own after a rebuild cannot be counted twice.
    """

    by_id: dict[tuple[str | None, str | None], int]
    by_link: dict[tuple[str, str], int]
    order_ids: set[str | None]
    # A campaign linked to several line items: each one's (id, start, end),
    # including line items outside this view, so a day belonging to one of
    # those is not handed to one in view.
    shared: dict[tuple[str, str], list] = field(default_factory=dict)
    in_view: set[int] = field(default_factory=set)
    # (data source, campaign, line item) a buyer unticked: matched on its id
    # but not what that line item bought.
    excluded: set[tuple[str, str, int]] = field(default_factory=set)
    # Lines on orders the app adopted from delivery (status "Unmatched").
    adopted: set[int] = field(default_factory=set)
    # Line item id alone, for delivery that arrives with no order id. rZ
    # reads the order id off "#NNNNN" in the DSP campaign name, so a campaign
    # named "Client - Product - line item ID" carries the line item only.
    by_line: dict[str, int] = field(default_factory=dict)
    # Beta orders carry the order name as the line item id on both sides
    # ("Client #929975 - 458102"); a rename changes the name but keeps the
    # trailing number, so they also match on that number.
    by_tail: dict[str, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.by_id or self.by_link)

    @property
    def external_ids(self) -> list[str | None]:
        return [li_id for (_, li_id) in self.by_id]

    def where(self, table=DailyDelivery):
        """Everything either route could claim, as one filter.

        The links go in as a row-value `IN` rather than an `OR` per link: the
        overview builds one join across every order on the page, and a
        thousand `OR`s is a query plan no index can help.
        """
        clauses = []
        if self.by_id:
            clauses.append(table.external_line_item_id.in_(self.external_ids))
        for tail in self.by_tail:
            clauses.append(table.external_line_item_id.like(f"% - {tail}"))
        if self.by_link:
            clauses.append(
                tuple_(table.data_source, table.campaign_id).in_(
                    list(self.by_link)
                )
            )
        return or_(*clauses) if clauses else false()

    def resolve(
        self,
        order_id: str | None,
        line_item_id: str | None,
        data_source: str | None = None,
        campaign_id: str | None = None,
        date: dt.date | None = None,
    ) -> int | None:
        target = self._resolve(order_id, line_item_id, data_source, campaign_id, date)
        # Last: a hand link or campaign window wins over a bare line id match
        # (Affiliated Insurance's Meta lost 35,117 when the line id went first).
        if (target is None and order_id) or target in self.adopted:
            target = self._real_copy(line_item_id) or target
        if target is not None and data_source is not None and \
                (data_source, campaign_id, target) in self.excluded:
            return None
        return target

    def _line_index(self) -> dict[str, list]:
        """Line id -> [(order id, line in view)], built once."""
        index = self.__dict__.get("_by_line_orders")
        if index is None:
            index = {}
            for (oid, lid), li in self.by_id.items():
                if oid and lid:
                    index.setdefault(lid, []).append((oid, li))
            self.__dict__["_by_line_orders"] = index
        return index

    def _clipped(self, order_id, line_item_id):
        """The line in view whose order id is this one plus a digit.

        rZ reads the order id off "#NNNNN" in the campaign name and can lose
        its last digit ("Wildwood # 55211 - 133912" came in as 5521), so the
        delivery joined a stray copy of the line on an "order 5521" and the
        real line read 0 (Nov, 39,769 short of Laura)."""
        hits = [li for oid, li in self._line_index().get(line_item_id, ())
                if len(oid) == len(order_id) + 1 and oid.startswith(order_id)]
        return hits[0] if len(hits) == 1 else None

    def _real_copy(self, line_item_id):
        """The one line in view with this line id on a real (not adopted)
        order.

        rZ line ids are unique, but a campaign named with another order's id
        ("#57076") made an adopted copy of the line on that order, and the
        delivery joined the copy: NRF's LinkedIn line 139356 sits on 57067,
        so its 108,586 impressions went to the impression row and its $3,352
        to no row (Nov, vs Laura)."""
        if not line_item_id or not line_item_id.isdigit():
            return None
        hits = {li for _, li in self._line_index().get(line_item_id, ())
                if li not in self.adopted}
        return next(iter(hits)) if len(hits) == 1 else None

    def _resolve(self, order_id, line_item_id, data_source, campaign_id, date):
        target = None
        if order_id and line_item_id and order_id.isdigit():
            target = self._clipped(order_id, line_item_id)
        if target is None:
            target = self.by_id.get((order_id, line_item_id))
        if target is None and order_id not in self.order_ids:
            # Adopted delivery, keyed on its line item id alone.
            target = self.by_id.get((None, line_item_id))
        if target is None and not order_id and line_item_id:
            target = self.by_line.get(line_item_id)
        if target is None and line_item_id:
            tail = name_id_tail(line_item_id)
            if tail:
                target = self.by_tail.get(tail)
        if target is None and data_source is not None and campaign_id is not None:
            key = (data_source, campaign_id)
            windows = self.shared.get(key)
            if windows and date is not None:
                target = _by_dates(windows, date)
                return target if target in self.in_view else None
            target = self.by_link.get(key)
        return target


_NAME_ID_TAIL = re.compile(r"\s-\s(\d{4,})\s*$")


def name_id_tail(value: str | None) -> str | None:
    """The trailing line item number of a name used as an id, else None.

    "test_Service One Credit Union #929975 - 458102" -> "458102". A plain
    numeric id has no tail: it already matches as itself."""
    if not value or value.isdigit():
        return None
    m = _NAME_ID_TAIL.search(value)
    return m.group(1) if m else None


def _by_dates(windows: list, day: dt.date) -> int:
    """The line item whose flight a day falls in, else the nearest one."""
    def gap(window) -> int:
        _, start, end = window
        if start and day < start:
            return (start - day).days
        if end and day > end:
            return (day - end).days
        return 0
    return min(windows, key=lambda w: (gap(w), w[1] or dt.date.min))[0]


@timing.timed("delivery join")
def _delivery_join(session, line_items: list[LineItem]) -> _Join:
    by_id = {
        (li.order.external_order_id, li.external_id): li.id
        for li in line_items
        if li.external_id
    }
    ids = [li.id for li in line_items]
    by_link: dict[tuple[str, str], int] = {}
    if ids:
        rows = session.execute(
            select(
                CampaignLink.data_source,
                CampaignLink.campaign_id,
                CampaignLink.line_item_id,
            ).where(CampaignLink.line_item_id.in_(ids), CampaignLink.excluded.is_(False))
        )
        by_link = {(source, campaign): li_id for source, campaign, li_id in rows}
        excluded = set(
            session.execute(
                select(
                    CampaignLink.data_source, CampaignLink.campaign_id,
                    CampaignLink.line_item_id,
                ).where(CampaignLink.line_item_id.in_(ids), CampaignLink.excluded.is_(True))
            ).tuples()
        )
    else:
        excluded = set()
    shared: dict[tuple[str, str], list] = {}
    if by_link:
        links = session.execute(
            select(
                CampaignLink.data_source, CampaignLink.campaign_id,
                LineItem.id, LineItem.start_date, LineItem.end_date,
                Order.start_date, Order.end_date,
            )
            .join(LineItem, LineItem.id == CampaignLink.line_item_id)
            .join(Order, Order.id == LineItem.order_id)
            .where(tuple_(CampaignLink.data_source, CampaignLink.campaign_id).in_(list(by_link)))
            .where(CampaignLink.excluded.is_(False))
        ).all()
        grouped: dict[tuple[str, str], list] = defaultdict(list)
        for source, campaign, li_id, start, end, o_start, o_end in links:
            grouped[(source, campaign)].append((li_id, start or o_start, end or o_end))
        shared = {k: v for k, v in grouped.items() if len(v) > 1}
    line_counts = Counter(li.external_id for li in line_items if li.external_id)
    by_line = {
        li.external_id: li.id
        for li in line_items
        if li.external_id and line_counts[li.external_id] == 1
    }
    tails = Counter(name_id_tail(li.external_id) for li in line_items if li.external_id)
    by_tail = {
        name_id_tail(li.external_id): li.id
        for li in line_items
        if li.external_id and name_id_tail(li.external_id)
        and tails[name_id_tail(li.external_id)] == 1
    }
    return _Join(
        by_id=by_id,
        by_line=by_line,
        by_tail=by_tail,
        by_link=by_link,
        order_ids={li.order.external_order_id for li in line_items},
        shared=shared,
        in_view=set(ids),
        excluded=excluded,
        adopted={li.id for li in line_items if li.order.status == "Unmatched"},
    )


def _daily_from_strategies(
    line_items: list[LineItem], strategies: dict[int, list["StrategySeries"]]
) -> dict[int, list[DailyPoint]]:
    """A line item's days, added up from the strategies that ran them.

    The two used to be separate aggregates over the same rows, which on the
    order page meant reading the whole of a client's delivery twice to say
    the same thing.
    """
    out: dict[int, list[DailyPoint]] = {}
    for item in line_items:
        totals: dict[dt.date, list[float]] = {}
        for series in strategies.get(item.id, []):
            for date, values in series.metrics_by_date.items():
                bucket = totals.get(date)
                if bucket is None:
                    bucket = totals[date] = [0.0, 0.0, 0.0, 0.0]
                for index in range(4):
                    bucket[index] += values[index]
        if totals:
            out[item.id] = [
                DailyPoint(
                    date=date,
                    impressions=v[0], clicks=v[1], cost=v[2], conversions=v[3],
                )
                for date, v in sorted(totals.items())
            ]
    return out


def _splits(span: tuple[dt.date, dt.date], start: dt.date | None, end: dt.date | None) -> bool:
    """Whether a flight starting or ending on these dates cuts through a run of days."""
    first, last = span
    return bool((start and first < start <= last) or (end and first <= end < last))


def _saved_rows(session, join: _Join, line_items: list[LineItem], saved: set[dt.date],
                stmt, whole: dict[int, dict[dt.date, tuple]]) -> list[tuple]:
    """The saved months in the daily query's own columns. A month is one row
    for its impressions, on the first day that had any, and one for its cost.
    A month the line's dates cut through, and every month of a shared
    campaign, is read by day."""
    M = DeliveryMonth
    months = session.execute(
        select(
            M.external_order_id, M.external_line_item_id, M.data_source, M.campaign_id,
            M.first_day, M.last_day, M.month, M.impressions, M.clicks, M.cost, M.conversions,
            M.first_impressions, M.first_cost,
        ).where(join.where(M), M.month.in_(saved))
    ).all()
    flights = {li.id: ((li.start_date, li.end_date), (li.order.start_date, li.order.end_date))
               for li in line_items}
    found, spans = [], {}
    for r in months:
        target = None
        if (r.data_source, r.campaign_id) not in join.shared:
            target = join.resolve(*r[:5])
            if target is None:
                continue
            span = spans.get((target, r.month), (r.first_day, r.last_day))
            spans[(target, r.month)] = (min(span[0], r.first_day), max(span[1], r.last_day))
        found.append((target, r))

    out: list[tuple] = []
    by_day: dict[dt.date, set] = defaultdict(set)
    for target, r in found:
        span = spans.get((target, r.month))
        if target is None or any(_splits(span, *flight) for flight in flights[target]):
            by_day[r.month].add(tuple(r[:4]))
            continue
        key = tuple(r[:4])
        out.append((*key, r.first_impressions or r.first_day, r.impressions, r.clicks, 0.0, r.conversions))
        out.append((*key, r.first_cost or r.first_day, 0.0, 0.0, r.cost, 0.0))
        whole.setdefault(target, {})[r.month] = span
    for month, keys in by_day.items():
        out.extend(
            tuple(r) for r in session.execute(stmt.where(
                DailyDelivery.date >= month, DailyDelivery.date < rollups.after(month),
                tuple_(DailyDelivery.data_source, DailyDelivery.campaign_id).in_({k[2:] for k in keys})))
            if tuple(r[:4]) in keys
        )
    return out


@timing.timed("daily query")
def _daily_by_line_item(
    session, line_items: list[LineItem], as_of: dt.date | None = None,
    whole: dict[int, dict[dt.date, tuple]] | None = None,
) -> dict[int, list[DailyPoint]]:
    """Delivery per line item per day, summed across its strategies.

    With `whole`, a finished month that the line's dates don't cut through
    comes from the saved months as one point, on its first day served. Those
    months' first and last days are listed in `whole` by line item, so the
    caller can tell when a worked-out flight cuts through one after all."""
    join = _delivery_join(session, line_items)
    if not join:
        return {}
    saved = rollups.done(session, before=as_of) if whole is not None else set()

    stmt = (
        select(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.date,
            func.sum(DailyDelivery.impressions),
            func.sum(DailyDelivery.clicks),
            func.sum(DailyDelivery.cost),
            func.sum(DailyDelivery.conversions),
        )
        .group_by(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.date,
        )
    )

    # A linked campaign is several rows here - one per day per campaign - and
    # the same day can also arrive by the id route, so days are added up
    # rather than appended as they come.
    totals: dict[int, dict[dt.date, list[float]]] = defaultdict(
        lambda: defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    )
    rows = session.execute(stmt.where(join.where(), rollups.days_not_in(saved)))
    if saved:
        rows = chain(rows, _saved_rows(session, join, line_items, saved, stmt, whole))
    for (
        order_id, li_id, source, campaign, date, impressions, clicks, cost, conversions
    ) in rows:
        target = join.resolve(order_id, li_id, source, campaign, date)
        if target is None:
            continue
        bucket = totals[target][date]
        bucket[0] += float(impressions or 0)
        bucket[1] += float(clicks or 0)
        bucket[2] += float(cost or 0)
        bucket[3] += float(conversions or 0)

    out: dict[int, list[DailyPoint]] = {}
    for target, by_date in totals.items():
        out[target] = [
            DailyPoint(
                date=date,
                impressions=values[0],
                clicks=values[1],
                cost=values[2],
                conversions=values[3],
            )
            for date, values in sorted(by_date.items())
        ]
    return out


MAX_CHART_SERIES = 8

# The only order statuses the buying team works. Line item statuses add a
# suffix ("IO Live: Pending Revision"), so these match as prefixes.
WORKED_STATUSES = ("io pending approval", "io pending launch", "io paused", "io live")


def _worked_statuses(include_ended: bool) -> tuple[str, ...]:
    # Asking for ended orders is asking for completed ones too.
    return WORKED_STATUSES + (("io complete",) if include_ended else ())


def _worked_clause(include_ended: bool):
    status = func.lower(func.coalesce(Order.status, ""))
    return or_(*(status.like(f"{s}%") for s in _worked_statuses(include_ended)))


# Statuses that say an order has not started running yet.
NOT_LAUNCHED_STATUSES = {
    "io pending launch", "pending launch", "pending", "not launched",
    "io pending", "awaiting launch",
}


@dataclass
class StrategySeries:
    """One strategy's delivery, day by day.

    The line item is what was sold; the strategies under it are what actually
    ran, and a buyer needs to see them apart - retargeting behaving
    differently from behavioral is the thing worth catching.

    Grouped by targeting, not by the feed's strategy id: one line item can
    carry twenty ids that are the same targeting re-flighted, all named
    identically, and twenty indistinguishable lines answer nothing.
    """

    line_item_id: int
    label: str
    product: str | None
    by_date: dict[dt.date, float]
    total: float = 0.0
    # How many of the feed's strategy ids rolled up into this line.
    strategy_count: int = 0
    # Every metric, so the breakout can show performance without a second
    # query for each thing it wants to say.
    impressions: float = 0.0
    clicks: float = 0.0
    cost: float = 0.0
    conversions: float = 0.0
    # Every metric per day, so the order page's per-product daily totals can
    # be added up from these rather than fetched again by a second query
    # over the same rows.
    metrics_by_date: dict[dt.date, list[float]] = field(default_factory=dict)
    # The DSP's own strategy line names behind it, as the feed has them.
    names: set[str] = field(default_factory=set)
    # The DSP campaigns (data source, campaign id) it ran under. Each one is
    # its own line: an AdLib campaign and a StackAdapt test of the same
    # strategy are two things to compare, not one total.
    campaigns: set[tuple[str, str]] = field(default_factory=set)

    @property
    def ctr(self) -> float | None:
        return (self.clicks / self.impressions) if self.impressions else None


@timing.timed("delivery query")
def strategy_series(
    session, line_items: list[LineItem], metric: str = "impressions"
) -> dict[int, list[StrategySeries]]:
    """Per-strategy daily delivery, grouped under each line item."""
    join = _delivery_join(session, line_items)
    if not join:
        return {}

    stmt = (
        select(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.strategy_id,
            DailyDelivery.strategy_name,
            DailyDelivery.strategy_type,
            DailyDelivery.product,
            DailyDelivery.date,
            func.sum(DailyDelivery.impressions),
            func.sum(DailyDelivery.clicks),
            func.sum(DailyDelivery.cost),
            func.sum(DailyDelivery.conversions),
        )
        .where(join.where())
        .group_by(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.strategy_id,
            DailyDelivery.strategy_name,
            DailyDelivery.strategy_type,
            DailyDelivery.product,
            DailyDelivery.date,
        )
    )

    collected: dict[tuple, StrategySeries] = {}
    seen_ids: dict[tuple, set[str]] = defaultdict(set)
    fetched = []
    for row in session.execute(stmt):
        target = join.resolve(row[0], row[1], row[2], row[3], row[8])
        if target is not None:
            fetched.append((target, *row))
    # A strategy renamed in the DSP keeps its id. Names that share a real id
    # are one line under the newest name, so a rename does not split a row.
    parent: dict[tuple, tuple] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_id: dict[tuple, tuple] = {}
    for target, _o, _l, source, campaign, strategy_id, strategy_name, *_ in fetched:
        name = (target, source, campaign, (strategy_name or "").strip())
        find(name)
        if not strategy_id or str(strategy_id).startswith("name:"):
            continue
        k = (target, source, campaign, strategy_id)
        if k in by_id:
            a, b = find(by_id[k]), find(name)
            if a != b:
                parent[b] = a
        else:
            by_id[k] = name
    newest: dict[tuple, tuple] = {}
    for target, _o, _l, source, campaign, _sid, strategy_name, _t, _p, date, *_ in fetched:
        root = find((target, source, campaign, (strategy_name or "").strip()))
        if root not in newest or date >= newest[root][0]:
            newest[root] = (date, strategy_name)
    for (
        target, order_id, li_id, source, campaign, strategy_id, strategy_name,
        strategy_type, product, date,
        impressions, clicks, cost, conversions,
    ) in fetched:
        root = find((target, source, campaign, (strategy_name or "").strip()))
        strategy_name = newest[root][1]
        metrics = {
            "impressions": float(impressions or 0),
            "clicks": float(clicks or 0),
            "cost": float(cost or 0),
            "conversions": float(conversions or 0),
        }

        client = next(
            (li.order.client.name for li in line_items if li.id == target), None
        )
        label = line_item_label(product, strategy_type, strategy_name, client)
        # The same targeting under two names is two lines (a Keyword line per
        # market); the same name re-flighted under new ids is one.
        key = (target, label, (strategy_name or "").strip().lower(), source, campaign)
        seen_ids[key].add(strategy_id)

        series = collected.get(key)
        if series is None:
            series = StrategySeries(
                line_item_id=target, label=label, product=product, by_date={}
            )
            collected[key] = series
        if strategy_name and strategy_name.strip():
            series.names.add(strategy_name.strip())
        series.campaigns.add((source or "", campaign or ""))
        amount = metrics[metric]
        series.by_date[date] = series.by_date.get(date, 0.0) + amount
        series.total += amount
        series.impressions += metrics["impressions"]
        series.clicks += metrics["clicks"]
        series.cost += metrics["cost"]
        series.conversions += metrics["conversions"]
        bucket = series.metrics_by_date.get(date)
        if bucket is None:
            bucket = series.metrics_by_date[date] = [0.0, 0.0, 0.0, 0.0]
        bucket[0] += metrics["impressions"]
        bucket[1] += metrics["clicks"]
        bucket[2] += metrics["cost"]
        bucket[3] += metrics["conversions"]

    for key, series in collected.items():
        series.strategy_count = len(seen_ids[key])

    out: dict[int, list[StrategySeries]] = defaultdict(list)
    for series in collected.values():
        out[series.line_item_id].append(series)
    for items in out.values():
        items.sort(key=lambda s: -s.total)
    return out


@dataclass
class MonthServe:
    """One month of an order's delivery, against what it sold for it.

    Two figures, because an order can carry both kinds of line. Impressions
    and dollars were being added into one number and shown under one goal:
    a month that served 110,700 impressions and spent $19,000 read as
    110,700 of an impressions goal that had the dollars folded into it.
    """

    label: str
    start: dt.date
    served: float
    goal: float
    is_money: bool = False
    partial: bool = False
    # The other kind of line on the same order, kept apart.
    spent: float = 0.0
    spend_goal: float = 0.0

    @property
    def ratio(self) -> float | None:
        return (self.served / self.goal) if self.goal else None

    @property
    def spend_ratio(self) -> float | None:
        return (self.spent / self.spend_goal) if self.spend_goal else None

    @property
    def has_spend(self) -> bool:
        return bool(self.spent or self.spend_goal)

    @property
    def health(self) -> str:
        if self.ratio is None:
            return "unknown"
        return health(1.0 - self.ratio)

    @property
    def spend_health(self) -> str:
        if self.spend_ratio is None:
            return "unknown"
        return health(1.0 - self.spend_ratio)


def row_metric(row: PacingRow) -> str:
    """Which delivery figure a row is read in.

    Not the order's. An order carrying Display alongside Performance Max has
    one line counted in impressions and another in dollars, and reading both
    off the order's own type shows one of them somebody else's number.
    """
    return "cost" if row.is_money else "impressions"


def month_serve(view: "OrderView") -> list[MonthServe]:
    """Serve per calendar month, for the tiles across the top.

    A month is how the buying team thinks about pacing - the sold figures
    are monthly and the conversations are monthly - and reading it off a
    grid of fifty columns is work nobody should have to do.
    """
    main = view.metric
    served: dict[tuple[int, int], float] = defaultdict(float)
    spent: dict[tuple[int, int], float] = defaultdict(float)

    for row in view.rows:
        # A row read in the order's own metric fills the headline; anything
        # sold the other way is a spend line and gets its own figure.
        here = served if row_metric(row) == main else spent
        gross = row.client_cost_ratio if row.pacing_type == "event" else 1.0
        attr = row_metric(row)
        for point in view.daily_by_line_item.get(row.line_item_id, []):
            here[(point.date.year, point.date.month)] += (
                getattr(point, attr) * gross
            )

    months = sorted(set(served) | set(spent))
    if not months:
        return []

    covers = view.covers_from
    out = []
    for (year, month) in months:
        start = dt.date(year, month, 1)
        last = month_bounds(start)[1]
        # What was sold *for this month* - the lines whose flight covers it.
        # Summing every line the order ever carried put two Display lines
        # that finished in May into September's goal, which read as the
        # month delivering 9% of a target it was never given.
        goal = spend_goal = 0.0
        for row in view.rows:
            if row.start_date and row.start_date > last:
                continue
            if row.end_date and row.end_date < start:
                continue
            mgoal = month_goal_on(row, max(start, row.start_date or start))
            if row_metric(row) == main:
                goal += mgoal
            else:
                spend_goal += mgoal
        out.append(
            MonthServe(
                label=start.strftime("%b %Y"),
                start=start,
                served=served[(year, month)],
                goal=goal,
                spent=spent[(year, month)],
                spend_goal=spend_goal,
                is_money=main != "impressions",
                # The feed is a rolling window, so the first month it covers
                # is short by whatever ran before it.
                partial=bool(covers and covers > start),
            )
        )
    return out


@dataclass
class PacingGroup:
    """The rows on an order that pace one particular way."""

    pacing_type: str
    rows: list[PacingRow]
    total: PacingRow

    @property
    def open_rows(self) -> list[PacingRow]:
        return [r for r in self.rows if r.is_open]

    @property
    def label(self) -> str:
        return {
            "impression": "Impressions",
            "click": "Ad spend",
            "event": "Client budget",
        }.get(self.pacing_type, self.pacing_type.capitalize())


@dataclass
class OrderView:
    order: Order
    client: Client
    rows: list[PacingRow]
    total: PacingRow
    as_of: dt.date | None
    grid_dates: list[dt.date] = field(default_factory=list)
    grid: dict[int, dict[dt.date, float]] = field(default_factory=dict)
    on_pace_daily: float = 0.0
    # What a day should have served, for the month that day falls in. A
    # flight sells a figure per month, so one number across the whole flight
    # is the wrong thing to hold a September day against.
    on_pace_by_date: dict[dt.date, float] = field(default_factory=dict)
    # Per product, per day: how that day did against that day's target.
    grid_health: dict[int, dict[dt.date, str]] = field(default_factory=dict)
    covers_from: dt.date | None = None
    strategies: dict[int, list["StrategySeries"]] = field(default_factory=dict)
    metric: str = "impressions"
    daily_by_line_item: dict[int, list[DailyPoint]] = field(default_factory=dict)
    # (product label, [(strategy label, {date: value})]) for the daily grid.
    strategy_grid: list = field(default_factory=list)
    grid_range: str = "month"
    # Which ranges each day belongs to, for the grid's range buttons.
    range_classes: dict[dt.date, str] = field(default_factory=dict)
    month_days: int = 0
    # Which ranges each day belongs to, for the grid's range buttons.
    range_classes: dict[dt.date, str] = field(default_factory=dict)
    month_days: int = 0
    # The rows split by how they pace, order's type first. Impressions and
    # dollars need different columns and cannot share a Total, so an order
    # carrying both gets a table each rather than one table that lies about
    # one of them.
    groups: list["PacingGroup"] = field(default_factory=list)
    # The same table, counting only the lines still running. An order runs as
    # long as its longest line, so a table of every line it ever carried
    # totals a flight nobody is still buying.
    open_total: PacingRow | None = None
    goal_total: PacingRow | None = None
    closed_total: PacingRow | None = None

    @property
    def open_rows(self) -> list[PacingRow]:
        return [r for r in self.rows if r.is_open]

    @property
    def closed_rows(self) -> list[PacingRow]:
        return [r for r in self.rows if not r.is_open]

    @property
    def health(self) -> str:
        return health(self.total.month_pacing_pct)

    @property
    def partial_history(self) -> bool:
        """True when the flight started before the feed's earliest day, or a
        line's serve on record starts weeks after it did."""
        return bool(missing_serve(self.rows)) or bool(
            self.covers_from
            and self.order.start_date
            and self.order.start_date < self.covers_from
        )

    @property
    def status_contradicts_delivery(self) -> bool:
        """The order says it has not launched, and yet it has delivered.

        Both cannot be true. Either the status is stale in the export - the
        usual case, an order that went live without anybody moving it on -
        or this delivery is being read onto the wrong order, which would
        make every figure on the page wrong. Worth saying either way, and
        not something to pick between silently.
        """
        status = (self.order.status or "").strip().lower()
        return bool(NOT_LAUNCHED_STATUSES & {status} and self.total.to_date)


# How much of the flight the daily grid shows. A year-long flight is
# hundreds of columns and the interesting ones are always at the end.
GRID_RANGES = (
    ("month", "This month"),
    ("30", "Last 30 days"),
    ("flight", "Whole flight"),
)


@timing.timed("notes")
def day_log(session, order_id: int) -> list["DayNote"]:
    """The running commentary on an order, newest day first."""
    return list(
        session.execute(
            select(DayNote)
            .where(DayNote.order_id == order_id)
            .order_by(DayNote.date.desc(), DayNote.id.desc())
        ).scalars()
    )


@timing.timed("order view")
def order_view(
    session,
    order_id: int,
    as_of: dt.date | None = None,
    grid_range: str = "month",
    line_item_id: int | None = None,
) -> OrderView | None:
    order = session.execute(
        select(Order)
        .where(Order.id == order_id)
        .options(selectinload(Order.line_items), selectinload(Order.client))
    ).scalar_one_or_none()
    if order is None:
        return None

    as_of = as_of or latest_delivery_date(session) or dt.date.today()
    covers_from = earliest_delivery_date(session)
    # Website Visitor ID, Live Chat, SEO, reputation management and the
    # management-fee lines sit on orders but have no impressions or spend to
    # pace, so they never reach a pacing view.
    paced = [
        li for li in sorted(order.line_items, key=lambda li: (li.sort_order, li.id))
        if products.is_paced(li.product)
    ]
    line_items = [li for li in paced if line_item_id is None or li.id == line_item_id]
    # One pass over the delivery, not two. The strategies under a line item
    # are the same rows as the line item's own days, so adding them up here
    # costs nothing and saves a second aggregate over the same table.
    attr = "impressions" if order.pacing_type == "impression" else "cost"
    strategies: dict[int, list[StrategySeries]] = {}
    for metric in ("impressions", "cost"):
        wanted = [
            li for li in line_items
            if (
                "impressions"
                if (li.pacing_type or order.pacing_type or "impression") == "impression"
                else "cost"
            ) == metric
        ]
        if wanted:
            # Read with the whole order in the join, so a campaign linked to
            # this line item does not claim days whose ids belong to another
            # line item on the order. Read alone, a product's page counted an
            # old line item's 147k impressions as its own.
            ids = {li.id for li in wanted}
            others = [li for li in paced if li.id not in ids] if line_item_id else []
            found = strategy_series(session, wanted + others, metric=metric)
            strategies.update({k: v for k, v in found.items() if k in ids})

    daily = _daily_from_strategies(line_items, strategies)

    rows = [compute_row(li, order, daily.get(li.id, []), as_of) for li in line_items]
    total = total_row(rows, order.pacing_type)
    open_total = total_row([r for r in rows if r.is_open], order.pacing_type)
    # The header's figures: live, paused and completed, as My Day counts.
    goal_total = header_total(rows, order.pacing_type, covers_from)
    closed_total = total_row([r for r in rows if not r.is_open], order.pacing_type)

    # The daily grid runs the length of the flight, so a buyer can see which
    # days actually served - which is the whole point of the hand-kept sheet.
    # The whole flight, always. Each day is tagged with the ranges it falls
    # in, so the range buttons hide columns rather than fetching the page
    # again - which is what made them feel slow.
    grid_dates: list[dt.date] = []
    range_classes: dict[dt.date, str] = {}
    month_days = 0
    if order.start_date and order.end_date:
        first = max(order.start_date, covers_from) if covers_from else order.start_date
        last = min(order.end_date, as_of)
        month_start = month_bounds(as_of)[0]
        thirty = last - dt.timedelta(days=29)
        day = first
        while day <= last:
            grid_dates.append(day)
            tags = []
            if day >= month_start:
                tags.append("in-month")
                month_days += 1
            if day >= thirty:
                tags.append("in-30")
            range_classes[day] = " ".join(tags)
            day += dt.timedelta(days=1)

    # Each row in its own metric. The grid used the order's, so on an order
    # sold in impressions every spend line showed its impression count in
    # the money column - a Performance Max day that spent $8.77 read $293.00,
    # which was its impressions.
    grid = {
        row.line_item_id: {
            p.date: getattr(p, row_metric(row)) for p in row.daily
        }
        for row in rows
        if row.line_item_id is not None
    }
    # Day by day, per strategy under each product - the grid a buyer reads
    # across to see which targeting stopped on which day.
    strategy_grid = [
        (
            row.label,
            [
                (label, series.by_date)
                for _, label, series, _ in group_by_targeting(
                    row.line_item.product if row.line_item else None,
                    strategies.get(row.line_item_id, []),
                )
            ],
        )
        for row in rows
        if row.line_item_id is not None
    ]

    # What each day should have served. The daily target is the month's sold
    # figure over the days of the flight that fall in that month - which is
    # what the tiles and the month pacing above both work in. Held against
    # the life-of-flight daily figure instead, a month serving exactly to
    # plan read as doubling its target.
    on_pace_by_date: dict[dt.date, float] = {}
    grid_health: dict[int, dict[dt.date, str]] = defaultdict(dict)
    for day in grid_dates:
        window = month_window(day, order.start_date, order.end_date) if (
            order.start_date and order.end_date
        ) else None
        days = inclusive_days(*window) if window else 0
        on_pace_by_date[day] = (total.month_goal / days) if days else 0.0

    for row in rows:
        if row.line_item_id is None or not row.monthly_target:
            continue
        served = {p.date: getattr(p, row_metric(row)) for p in row.daily}
        for day in grid_dates:
            window = month_window(day, row.start_date, row.end_date) if (
                row.start_date and row.end_date
            ) else None
            days = inclusive_days(*window) if window else 0
            if not days:
                continue
            target = row.daily_target if row.prorated else row.monthly_target / days
            value = served.get(day)
            if value is None:
                continue
            grid_health[row.line_item_id][day] = health(
                1.0 - (value / target) if target else None
            )

    # Kept so the linking section does not aggregate the same delivery again.
    daily_by_line_item = {
        row.line_item_id: row.daily for row in rows if row.line_item_id is not None
    }

    # The order's own type first: it is what the tiles above describe.
    order_type = order.pacing_type or "impression"
    seen = [order_type] + sorted(
        {r.pacing_type for r in rows if r.pacing_type != order_type}
    )
    groups = [
        PacingGroup(
            pacing_type=kind,
            rows=[r for r in rows if r.pacing_type == kind],
            total=total_row([r for r in rows if r.pacing_type == kind], kind),
        )
        for kind in seen
    ]
    groups = [g for g in groups if g.rows]

    return OrderView(
        order=order,
        client=order.client,
        rows=rows,
        total=total,
        open_total=open_total,
        goal_total=goal_total,
        closed_total=closed_total,
        groups=groups,
        as_of=as_of,
        grid_dates=grid_dates,
        grid=grid,
        on_pace_daily=total.daily_target,
        on_pace_by_date=on_pace_by_date,
        grid_health=grid_health,
        covers_from=covers_from,
        strategies=strategies,
        metric=attr,
        daily_by_line_item=daily_by_line_item,
        strategy_grid=strategy_grid,
        grid_range=grid_range,
        range_classes=range_classes,
        month_days=month_days,
    )


@dataclass
class ProductChip:
    """One product on an order, as the pill in the Products column.

    Carries its own served and expected so hovering the pill answers
    "how is this one doing" without opening the order.
    """

    code: str
    name: str
    hex: str = "#002D58"
    text_hex: str = "#FFFFFF"
    served: float = 0.0
    expected: float = 0.0
    goal: float = 0.0
    is_money: bool = False

    @property
    def ratio(self) -> float | None:
        return (self.served / self.expected) if self.expected else None

    @property
    def health(self) -> str:
        if self.ratio is None:
            return "unknown"
        # Same tolerance as everywhere else, read the other way round: the
        # ratio is 1.0 on pace rather than 0.0.
        return health(1.0 - self.ratio)


def counts_toward_goal(row: PacingRow) -> bool:
    """Live, paused or completed: not a line still pending approval or
    launch, and not a cancelled one."""
    status = (row.status or "").lower()
    return "pending" not in status and row.state != "cancelled"


def goal_total_row(rows: list[PacingRow], pacing_type: str,
                   covers_from: dt.date | None = None) -> PacingRow:
    """Live, paused and completed lines over the flight; the month only
    from lines still running. A line that finished in the spring is no part
    of November's goal - counted, it read Chalfant's month as 3% of 993,750.

    A finished line the feed cannot speak for is left out: one that ended
    before the feed's first day, or started before it and has no serve on
    record. Its goal is known and its serve is not, so it read Keystone
    26760's total as 47% when the line running is at 103%."""
    def unknown(r) -> bool:
        if r.state == "running" or not covers_from:
            return False
        if r.end_date and r.end_date < covers_from:
            return True
        return bool(not r.to_date and r.start_date and r.start_date < covers_from)
    rows = [r for r in rows if not unknown(r)]
    total = total_row([r for r in rows if counts_toward_goal(r)], pacing_type)
    month = total_row(
        [r for r in rows if counts_toward_goal(r) and r.state == "running" and r.in_month], pacing_type
    )
    for attr in ("monthly_target", "month_goal", "month_daily_target", "month_to_date",
                 "month_on_pace", "month_pacing_delta", "month_pacing_pct",
                 "month_days"):
        setattr(total, attr, getattr(month, attr))
    return total


def header_total(rows: list[PacingRow], pacing_type: str,
                 covers_from: dt.date | None = None) -> PacingRow:
    """What an order shows as its own numbers. An order with nothing launched
    yet shows what it sold, without its cancelled lines: counted, they read
    Ask Me NC (starts 3/1/27) as 100% behind in December."""
    total = goal_total_row(rows, pacing_type, covers_from)
    if total.total_target:
        return total
    sold = [r for r in rows if r.state != "cancelled"]
    total = total_row(sold or rows, pacing_type)
    if sold and not any(r.in_month for r in sold):
        total.month_goal = 0.0
    return total


def is_paused(row: PacingRow) -> bool:
    return "pause" in (row.status or "").lower()


@dataclass
class CtrStats:
    """An order's CTR: the last 7 days against the 7 before, and lifetime
    per platform when it ran on both AdLib and StackAdapt."""

    week: tuple[float, float] = (0.0, 0.0)  # impressions, clicks
    prior: tuple[float, float] = (0.0, 0.0)
    adlib: tuple[float, float] = (0.0, 0.0)
    stackadapt: tuple[float, float] = (0.0, 0.0)

    @staticmethod
    def _rate(pair: tuple[float, float]) -> float | None:
        return pair[1] / pair[0] * 100 if pair[0] else None

    @property
    def last7(self) -> float | None:
        return self._rate(self.week)

    @property
    def prior7(self) -> float | None:
        return self._rate(self.prior)

    @property
    def change(self) -> float | None:
        if self.last7 is None or self.prior7 is None:
            return None
        return self.last7 - self.prior7

    @property
    def both(self) -> bool:
        return bool(self.adlib[0] and self.stackadapt[0])

    @property
    def adlib_ctr(self) -> float | None:
        return self._rate(self.adlib)

    @property
    def stackadapt_ctr(self) -> float | None:
        return self._rate(self.stackadapt)

    @property
    def sa_under(self) -> bool:
        return self.both and self.stackadapt_ctr < self.adlib_ctr


def _platform(source: str | None) -> str | None:
    text = (source or "").lower()
    if "adlib" in text:
        return "adlib"
    if "stackadapt" in text:
        return "stackadapt"
    return None


NO_CTR_PRODUCTS = {"Connected TV Ads", "Social Mirror CTV Ads", "Online Audio Ads"}


def no_ctr(product: str | None, feed: bool = False) -> bool:
    """CTV and audio: nobody clicks, so they stay out of the order's CTR. A
    feed row is read by its channel too, which drops the CTV half of a
    CTV + Video line and keeps the video half."""
    found = products.lookup(product)
    if found and found.name in NO_CTR_PRODUCTS:
        return True
    if not feed:
        return False
    t = (product or "").lower()
    return channel_of(t) == "ctv" or bool(re.search(r"\baudio\b", t))


CTR_PLATFORM_DAYS = 120


@timing.timed("ctr")
def ctr_by_order(session, orders: list[Order], as_of: dt.date) -> dict[int, CtrStats]:
    """CtrStats per order id, summed in the database in one pass. CTV and audio
    lines, and the CTV half of a CTV + Video line, are left out."""
    line_items = [
        li for o in orders for li in o.line_items
        if products.is_paced(li.product) and not no_ctr(li.product)
    ]
    join = _delivery_join(session, line_items)
    if not join:
        return {}
    week_from = as_of - dt.timedelta(days=6)
    prior_from = as_of - dt.timedelta(days=13)
    in_week = (DailyDelivery.date >= week_from) & (DailyDelivery.date <= as_of)
    in_prior = (DailyDelivery.date >= prior_from) & (DailyDelivery.date < week_from)

    def within(cond, column):
        return func.sum(case((cond, column), else_=0.0))

    # From the start of a month, so older months come from the saved ones.
    since = rollups.month_of(as_of - dt.timedelta(days=CTR_PLATFORM_DAYS))
    saved = rollups.done(session, before=prior_from, since=since)
    M, zero = DeliveryMonth, literal(0.0)
    months = select(
        M.external_order_id, M.external_line_item_id, M.data_source, M.campaign_id, M.product,
        M.impressions, M.clicks, zero, zero, zero, zero,
    ).where(join.where(M), M.month.in_(saved))
    stmt = (
        select(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.product,
            func.sum(DailyDelivery.impressions),
            func.sum(DailyDelivery.clicks),
            within(in_week, DailyDelivery.impressions),
            within(in_week, DailyDelivery.clicks),
            within(in_prior, DailyDelivery.impressions),
            within(in_prior, DailyDelivery.clicks),
        )
        # Platform CTRs (AdLib vs StackAdapt) over the last CTR_PLATFORM_DAYS:
        # summing all history scanned every backfilled year on each overview load.
        .where(join.where(), DailyDelivery.date <= as_of,
               DailyDelivery.date >= since, rollups.days_not_in(saved))
        .group_by(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.product,
        )
    )
    order_of = {li.id: li.order_id for li in line_items}
    out: dict[int, CtrStats] = {}
    for order_id, li_id, source, campaign, feed, imps, clicks, w_i, w_c, p_i, p_c in chain(
            session.execute(stmt), session.execute(months) if saved else ()):
        if no_ctr(feed, feed=True):
            continue
        target = join.resolve(order_id, li_id, source, campaign)
        if target is None or target not in order_of:
            continue
        stats = out.setdefault(order_of[target], CtrStats())

        def add(pair, i, c):
            return (pair[0] + float(i or 0), pair[1] + float(c or 0))

        stats.week = add(stats.week, w_i, w_c)
        stats.prior = add(stats.prior, p_i, p_c)
        platform = _platform(source)
        if platform:
            setattr(stats, platform, add(getattr(stats, platform), imps, clicks))
    return out


TREND_DAYS = 7

# Rates the trend shows in place of a raw count: (numerator, denominator).
# kiri 12/18: CTR instead of clicks; Performance Max shows conversion rate.
TREND_RATES = {"ctr": ("clicks", "impressions"), "cvr": ("conversions", "clicks")}


@dataclass
class Trend:
    """An order's last TREND_DAYS days, one value a day, and the same span
    before it for the change."""

    days: list = field(default_factory=list)
    impressions: list = field(default_factory=list)
    clicks: list = field(default_factory=list)
    cost: list = field(default_factory=list)
    conversions: list = field(default_factory=list)
    prior: dict = field(default_factory=dict)  # count -> total of the span before
    clickable: bool = False
    pmax: bool = False

    @property
    def rate(self) -> str:
        return "cvr" if self.pmax else "ctr"

    def series(self, metric: str) -> list:
        if metric in TREND_RATES:
            top, bottom = TREND_RATES[metric]
            return [t / b * 100 if b else 0.0
                    for t, b in zip(getattr(self, top), getattr(self, bottom))]
        return getattr(self, metric)

    def total(self, metric: str) -> float | None:
        if metric in TREND_RATES:
            top, bottom = TREND_RATES[metric]
            b = sum(getattr(self, bottom))
            return sum(getattr(self, top)) / b * 100 if b else None
        return sum(getattr(self, metric))

    def before(self, metric: str) -> float | None:
        if metric in TREND_RATES:
            top, bottom = TREND_RATES[metric]
            b = self.prior.get(bottom) or 0.0
            return (self.prior.get(top) or 0.0) / b * 100 if b else None
        return self.prior.get(metric) or 0.0

    def change(self, metric: str) -> float | None:
        now, before = self.total(metric), self.before(metric)
        if now is None or not before:
            return None
        return (now - before) / before * 100

    def points(self, metric: str, width: float = 64, height: float = 18) -> str:
        values = self.series(metric)
        if not values:
            return ""
        top = max(values) or 1.0
        step = width / max(1, len(values) - 1)
        pad = 2.5
        return " ".join(
            f"{i * step + pad:.1f},{pad + (height - 2 * pad) * (1 - v / top):.1f}"
            for i, v in enumerate(values)
        )

    def last_point(self, metric: str, width: float = 64, height: float = 18) -> tuple[str, str]:
        pts = self.points(metric, width, height).split(" ")
        return tuple(pts[-1].split(",")) if pts and pts[0] else ("0", "0")


@timing.timed("trend")
def trend_by_order(session, orders: list[Order], as_of: dt.date) -> dict[int, Trend]:
    """Daily impressions, clicks and cost per order over the last TREND_DAYS
    days, plus the span before for the change. Called with one page of
    orders, so it stays a small query."""
    line_items = [li for o in orders for li in o.line_items if products.is_paced(li.product)]
    join = _delivery_join(session, line_items)
    if not join:
        return {}
    start = as_of - dt.timedelta(days=TREND_DAYS - 1)
    prior_from = start - dt.timedelta(days=TREND_DAYS)
    days = [start + dt.timedelta(days=i) for i in range(TREND_DAYS)]
    stmt = (
        select(
            DailyDelivery.date,
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.product,
            func.sum(DailyDelivery.impressions),
            func.sum(DailyDelivery.clicks),
            func.sum(DailyDelivery.cost),
            func.sum(DailyDelivery.conversions),
        )
        .where(join.where(), DailyDelivery.date >= prior_from, DailyDelivery.date <= as_of)
        .group_by(
            DailyDelivery.date,
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            DailyDelivery.product,
        )
    )
    line_of = {li.id: li for li in line_items}
    out: dict[int, Trend] = {}
    for day, order_id, li_id, source, campaign, feed, imps, clicks, cost, convs in session.execute(stmt):
        target = join.resolve(order_id, li_id, source, campaign, day)
        if target is None or target not in line_of:
            continue
        li = line_of[target]
        t = out.get(li.order_id)
        if t is None:
            t = out[li.order_id] = Trend(
                days=days, impressions=[0.0] * TREND_DAYS,
                clicks=[0.0] * TREND_DAYS, cost=[0.0] * TREND_DAYS,
                conversions=[0.0] * TREND_DAYS,
                prior={"impressions": 0.0, "clicks": 0.0, "cost": 0.0, "conversions": 0.0},
            )
        found = products.lookup(li.product)
        if found and found.name.startswith("Performance Max"):
            t.pmax = True
        counts_clicks = not (no_ctr(li.product) or no_ctr(feed, feed=True))
        values = {
            "impressions": float(imps or 0),
            "clicks": float(clicks or 0) if counts_clicks else 0.0,
            "cost": float(cost or 0),
            "conversions": float(convs or 0),
        }
        if counts_clicks:
            t.clickable = True
        if day < start:
            for k, v in values.items():
                t.prior[k] += v
        else:
            i = (day - start).days
            for k, v in values.items():
                getattr(t, k)[i] += v
    return out


MISSING_SERVE_DAYS = 14


def missing_serve(rows: list[PacingRow]) -> tuple[dt.date, dt.date] | None:
    """(start, day before first serve) for the counted line whose serve on record starts
    the longest after its start date, when that is MISSING_SERVE_DAYS or more:
    serve the feed never loaded, which leaves the total short."""
    worst = None
    for r in rows:
        if not (r.first_served and r.start_date and counts_toward_goal(r)):
            continue
        gap = (r.first_served - r.start_date).days
        if gap >= MISSING_SERVE_DAYS and (worst is None or gap > (worst[1] - worst[0]).days):
            worst = (r.start_date, r.first_served)
    return (worst[0], worst[1] - dt.timedelta(days=1)) if worst else None


@dataclass
class OverviewRow:
    order: Order
    client: Client
    total: PacingRow
    as_of: dt.date
    products: list[ProductChip] = field(default_factory=list)
    covers_from: dt.date | None = None
    # Products on this order whose status is paused.
    paused: list[str] = field(default_factory=list)
    ctr: "CtrStats | None" = None
    trend: "Trend | None" = None
    team: "team_sheet.Team | None" = None
    # (line start, last day with no serve) for the line missing the most
    # days of serve at its start, when one is.
    missing: tuple[dt.date, dt.date] | None = None

    @property
    def health(self) -> str:
        return health(self.total.month_pacing_pct)

    @property
    def partial_history(self) -> bool:
        return bool(self.missing) or bool(
            self.covers_from
            and self.order.start_date
            and self.order.start_date < self.covers_from
        )

    @property
    def is_cancelled(self) -> bool:
        return (self.order.status or "").strip().lower() in {"cancelled", "canceled"}

    @property
    def total_health(self) -> str:
        return health(self.total.pacing_pct)


def _query_clause(query: str):
    """What the search box matches: the client, the order, or its id.

    The id was not among them, so typing the number off an order page found
    nothing and the only way back to an order was a link you already had.
    """
    text = query.strip()
    like = f"%{text}%"
    return (
        Client.name.ilike(like)
        | Order.name.ilike(like)
        | Order.external_order_id.ilike(like)
    )


def find_orders(session, query: str, limit: int = 8) -> list[dict]:
    """The orders a search finds, running ones first, then the latest to end."""
    today = dt.date.today()
    running = and_(Order.active.is_(True), or_(Order.end_date.is_(None), Order.end_date >= today))
    found = session.execute(
        select(Order.id, Order.external_order_id, Order.end_date, running, Client.name, Client.market)
        .join(Client, Client.id == Order.client_id)
        .where(_query_clause(query))
        .order_by(running.desc(), Order.end_date.desc(), Order.id.desc())
        .limit(limit)
    )
    return [
        {
            "id": id_,
            "order": number or "",
            "client": client,
            "partner": market or "",
            "running": bool(on),
            "end": end.isoformat() if end else None,
        }
        for id_, number, end, on, client, market in found
    ]


@dataclass
class HiddenOrder:
    """An order the search matched and the filters then dropped."""

    order: Order
    client: Client
    reason: str


def hidden_matches(
    session,
    query: str,
    shown: set[int],
    as_of: dt.date,
    include_ended: bool = False,
    include_non_io: bool = False,
) -> list[HiddenOrder]:
    """Orders the search found that the page is not showing, and why.

    Four of the filters drop an order without leaving a trace, and two of
    them key off values the export changes under you - an order worked on
    all week stops appearing and nothing anywhere says where it went.

    `shown` is what the page already lists, so this reports only the gap.
    """
    if not query.strip():
        return []

    orders = [
        order
        for order in session.execute(
            select(Order)
            .join(Client, Client.id == Order.client_id)
            .where(_query_clause(query))
            .options(selectinload(Order.client))
        ).scalars()
        if order.id not in shown
    ]

    out: list[HiddenOrder] = []
    for order in orders:
        kind = (order.order_type or "").strip().lower()
        status = (order.status or "").strip().lower()
        if not include_non_io and kind != PACEABLE_ORDER_TYPE:
            reason = order.order_type or "no order type"
        elif not include_non_io and not status.startswith(_worked_statuses(include_ended)):
            reason = order.status or "no status"
        elif not order.active:
            reason = order.status or "never ran"
        elif not include_ended and order.end_date and order.end_date < as_of:
            reason = f"ended {order.end_date:%-d %b %Y}"
        elif status in {"cancelled", "canceled"}:
            reason = "cancelled, nothing delivered"
        else:
            reason = "filtered"
        out.append(HiddenOrder(order=order, client=order.client, reason=reason))
    return out


def _cuts_a_month(row: PacingRow, whole: dict[dt.date, tuple]) -> bool:
    return any(_splits(span, row.start_date, row.end_date) for span in whole.values())


@timing.timed("overview")
def overview(
    session,
    as_of: dt.date | None = None,
    buyer: str | None = None,
    market: str | None = None,
    pacing_type: str | None = None,
    query: str | None = None,
    include_ended: bool = False,
    needs_terms: bool | None = None,
    include_non_io: bool = False,
    markets: list[str] | None = None,
    order_ids: list[int] | None = None,
) -> list[OverviewRow]:
    """One computed line per order, which is the summary tab.

    Only Insertion Orders are paced. Other order types are on the books but
    are not what the buying team works, so they are out unless asked for.
    """
    as_of = as_of or latest_delivery_date(session) or dt.date.today()
    covers_from = earliest_delivery_date(session)

    stmt = (
        select(Order)
        .join(Client, Client.id == Order.client_id)
        .options(selectinload(Order.line_items), selectinload(Order.client))
    )
    if buyer:
        stmt = stmt.where(Order.buyer == buyer)
    if market:
        stmt = stmt.where(Client.market == market)
    if markets is not None:
        stmt = stmt.where(Client.market.in_(markets))
    if order_ids is not None:
        stmt = stmt.where(Order.id.in_(order_ids))
    if pacing_type:
        stmt = stmt.where(Order.pacing_type == pacing_type)
    if query:
        stmt = stmt.where(_query_clause(query))
    if not include_non_io:
        stmt = stmt.where(
            func.lower(func.coalesce(Order.order_type, "")) == PACEABLE_ORDER_TYPE
        )
        stmt = stmt.where(_worked_clause(include_ended))
    # An order that never ran has nothing to pace and no delivery to show.
    stmt = stmt.where(Order.active.is_(True))
    if not include_ended:
        stmt = stmt.where((Order.end_date.is_(None)) | (Order.end_date >= as_of))

    orders = list(session.execute(stmt).scalars())
    all_line_items = [
        li for o in orders for li in o.line_items if products.is_paced(li.product)
    ]
    # Summed in the database: this page never shows a day, and fetching every
    # day of every line item to add them up here was most of its wait.
    totals, spilled = _totals_by_line_item(session, all_line_items, as_of)
    # Whatever ran outside its own flight still has to be worked out day by
    # day, because only that can tell the two apart.
    whole: dict[int, dict[dt.date, tuple]] = {}
    daily = _daily_by_line_item(session, spilled, as_of, whole) if spilled else {}
    # A flight the engine worked out to start or end inside a month that came
    # back as one point needs that month's days after all.
    redo = [li for li in spilled if li.id in whole and _cuts_a_month(
        compute_row(li, li.order, daily.get(li.id, []), as_of), whole[li.id])]
    if redo:
        daily.update(_daily_by_line_item(session, redo))

    out: list[OverviewRow] = []
    team_codes: dict[int, list[str]] = {}
    for order in orders:
        line_items = [
            li for li in sorted(order.line_items, key=lambda li: (li.sort_order, li.id))
            if products.is_paced(li.product)
        ]
        # Nothing on it is paced (an SEO or reputation order): not a row.
        if not line_items or is_test_client(order.client.name, order.client.market):
            continue
        rows = [
            compute_row(
                li, order, daily.get(li.id, []), as_of, totals=totals.get(li.id)
            )
            for li in line_items
        ]
        # Live, paused and completed products, as the order page's header
        # does; pending approval or launch has not started (kiri, 11/9).
        total = header_total(rows, order.pacing_type, covers_from)

        # One pill per product, summing the line items that share it.
        chips: dict[str, ProductChip] = {}
        for item, row in zip(line_items, rows):
            # A cancelled line that never served is no product of the order
            # (Charlottesville Area Transit 130123, kiri 11/30).
            if "cancel" in (item.status or "").lower() and not row.to_date:
                continue
            name = item.product or "Other"
            chip = chips.get(name)
            if chip is None:
                entry = products.lookup(name)
                chip = ProductChip(
                    code=products.abbreviation(name),
                    name=name,
                    hex=entry.hex if entry else "#002D58",
                    text_hex=entry.text_hex if entry else "#FFFFFF",
                    is_money=row.is_money,
                )
                chips[name] = chip
            chip.served += row.to_date
            chip.expected += row.on_pace
            chip.goal += row.total_target

        # Who the order needs: products running or pending, not finished
        # ones (kiri 11/24: a pending PMB line still brings in the PMB).
        team_codes[order.id] = [
            products.abbreviation(item.product or "Other")
            for item, row in zip(line_items, rows)
            if row.state == "running"
        ]
        out.append(
            OverviewRow(
                order=order,
                client=order.client,
                total=total,
                as_of=as_of,
                products=sorted(chips.values(), key=lambda c: -c.goal),
                covers_from=covers_from,
                paused=[li.product or "Product" for li, r in zip(line_items, rows) if is_paused(r)],
                missing=missing_serve(rows),
            )
        )

    # Cancelled orders are kept, but only the ones that ran before they were
    # cancelled are worth a line - the rest never served at all.
    out = [
        r for r in out
        if not r.is_cancelled or r.total.impressions or r.total.cost
    ]

    ctrs = ctr_by_order(session, [r.order for r in out], as_of)
    for r in out:
        r.ctr = ctrs.get(r.order.id)
    known = tuple(sorted(
        b for b in session.execute(select(Order.buyer).distinct()).scalars() if b
    ))
    for r in out:
        r.team = team_sheet.team_for(r.client.market, r.order.buyer, known,
                                     team_codes.get(r.order.id) or [p.code for p in r.products])

    if needs_terms is True:
        out = [r for r in out if r.total.needs_setup]
    elif needs_terms is False:
        out = [r for r in out if not r.total.needs_setup]

    # Worst pacing first - that is the list a buyer works down. Orders with no
    # sold terms yet cannot be paced, so they sort to the bottom.
    out.sort(
        key=lambda r: (
            r.total.month_pacing_pct is None,
            -abs(r.total.month_pacing_pct or 0),
        )
    )
    return out


@dataclass
class PageTotal:
    """The `Pacing total` line under the table."""

    month_to_date: float = 0.0
    month_on_pace: float = 0.0
    monthly_target: float = 0.0
    month_goal: float = 0.0
    to_date: float = 0.0
    on_pace: float = 0.0
    total_target: float = 0.0
    avg_daily: float = 0.0
    daily_needed: float = 0.0

    @property
    def delivery_ratio(self) -> float | None:
        return (self.to_date / self.on_pace) if self.on_pace else None

    @property
    def month_delivery_ratio(self) -> float | None:
        return (self.month_to_date / self.month_on_pace) if self.month_on_pace else None

    @property
    def health(self) -> str:
        r = self.delivery_ratio
        return health(1.0 - r) if r is not None else "unknown"

    @property
    def month_health(self) -> str:
        r = self.month_delivery_ratio
        return health(1.0 - r) if r is not None else "unknown"


def page_total(rows: list[OverviewRow]) -> PageTotal:
    """Sum a page of orders.

    Impression and spend orders are summed separately in real life, but the
    table mixes them, so this counts only the impression ones - adding
    dollars to impressions would produce a number that means nothing.
    """
    out = PageTotal()
    for item in rows:
        t = item.total
        if t.is_money:
            continue
        out.month_to_date += t.month_to_date
        out.month_on_pace += t.month_on_pace
        out.monthly_target += t.monthly_target
        out.month_goal += t.month_goal
        out.to_date += t.to_date
        out.on_pace += t.on_pace
        out.total_target += t.total_target
        out.avg_daily += t.avg_daily or 0.0
        out.daily_needed += t.daily_needed or 0.0
    return out


def filter_options(session) -> dict[str, list[str]]:
    buyers = [
        b for (b,) in session.execute(
            select(Order.buyer).where(Order.buyer.isnot(None)).distinct()
        )
    ]
    markets = [
        m for (m,) in session.execute(
            select(Client.market).where(Client.market.isnot(None)).distinct()
        )
    ]
    return {"buyers": sorted(buyers), "markets": sorted(markets)}


def chart_series(view: "OrderView", limit: int = MAX_CHART_SERIES) -> dict:
    """Flatten an order's strategies into something the chart can draw.

    Categorical colour carries eight series; past that the tail folds into a
    single "Other" rather than the palette being cycled, which would give two
    strategies the same colour.
    """
    everything: list[StrategySeries] = []
    for items in view.strategies.values():
        everything.extend(items)
    everything.sort(key=lambda s: -s.total)

    dates = sorted({d for s in everything for d in s.by_date})
    if not dates or not everything:
        return {"dates": [], "series": [], "metric": view.metric}

    head, tail = everything[:limit], everything[limit:]
    series = [
        {"label": s.label, "values": [s.by_date.get(d, 0.0) for d in dates]}
        for s in head
    ]
    if tail:
        series.append({
            "label": f"Other ({len(tail)} strategies)",
            "values": [sum(s.by_date.get(d, 0.0) for s in tail) for d in dates],
        })

    # Deliberately no daily-target line: the target is the whole order's,
    # and drawing it against per-strategy lines invites reading a single
    # strategy as "behind" when the order as a whole is fine. Pacing against
    # the target is what the table above the chart is for.
    return {
        "dates": [d.isoformat() for d in dates],
        "series": series,
        "metric": view.metric,
    }


# What the performance chart draws. Visits are not among them: the delivery
# feed carries impressions, clicks, conversions, viewthroughs and click
# conversions, and nothing that counts a visit.
PERFORMANCE_METRICS = (
    ("clicks", "Clicks", "count"),
    ("conversions", "Conversions", "count"),
    ("ctr", "CTR", "percent"),
)


def performance_chart(view: "OrderView") -> dict:
    """CTR, clicks and conversions on one chart, for the order as a whole.

    One frame, because they are read against each other: a CTR that climbs
    while conversions fall is the thing worth seeing, and it is invisible
    when each sits behind its own button.

    Two axes, because they are not the same kind of number. Clicks and
    conversions are counts; CTR is a ratio in the low single-digit percent.
    On one axis the CTR line is flat against the floor and says nothing.
    """
    points: dict[dt.date, list[float]] = {}
    for row in view.rows:
        for point in view.daily_by_line_item.get(row.line_item_id, []):
            bucket = points.get(point.date)
            if bucket is None:
                bucket = points[point.date] = [0.0, 0.0, 0.0]
            bucket[0] += point.impressions
            bucket[1] += point.clicks
            bucket[2] += point.conversions

    if not points:
        return {"dates": [], "series": []}

    days = sorted(points)
    clicks = [points[d][1] for d in days]
    conversions = [points[d][2] for d in days]
    ctr = [
        (points[d][1] / points[d][0]) if points[d][0] else 0.0 for d in days
    ]

    series = []
    if any(clicks):
        series.append({"label": "Clicks", "values": clicks, "axis": "left"})
    if any(conversions):
        series.append(
            {"label": "Conversions", "values": conversions, "axis": "left"}
        )
    if any(ctr):
        series.append(
            {"label": "CTR", "values": ctr, "axis": "right", "format": "percent"}
        )

    return {
        "dates": [d.isoformat() for d in days],
        "series": series,
        "metric": "count",
        "right_format": "percent",
    }


def product_charts(view: "OrderView", limit: int = MAX_CHART_SERIES) -> list[dict]:
    """Delivery per day, one line per product - and one chart per unit.

    Impressions for a product sold in impressions, client cost for one sold
    in spend. An order can carry both, and they cannot share an axis: a
    Display line running 40,000 a day beside a PPC line spending $90 would
    flatten the one against the other and say nothing about either. So a
    mixed order gets a chart each, which is also what the tiles above do.
    """
    ratios = {
        r.line_item_id: (r.client_cost_ratio if r.pacing_type == "event" else 1.0)
        for r in view.rows
        if r.line_item_id is not None
    }

    charts: list[dict] = []
    for group in view.groups:
        attr = "impressions" if group.pacing_type == "impression" else "cost"
        labelled: list[tuple[str, dict[dt.date, float], float]] = []
        for row in group.rows:
            if row.line_item_id is None:
                continue
            gross = ratios.get(row.line_item_id, 1.0)
            points = view.daily_by_line_item.get(row.line_item_id, [])
            by_date = {p.date: getattr(p, attr) * gross for p in points}
            total = sum(by_date.values())
            if total:
                labelled.append((row.label, by_date, total))
        labelled.sort(key=lambda item: -item[2])

        dates = sorted({d for _, by_date, _ in labelled for d in by_date})
        if not dates or not labelled:
            continue

        head, tail = labelled[:limit], labelled[limit:]
        series = [
            {"label": label, "values": [by_date.get(d, 0.0) for d in dates]}
            for label, by_date, _ in head
        ]
        if tail:
            series.append({
                "label": f"Other ({len(tail)} products)",
                "values": [
                    sum(by_date.get(d, 0.0) for _, by_date, _ in tail) for d in dates
                ],
            })
        charts.append({
            "label": group.label,
            "unit": (
                "Impressions per day"
                if attr == "impressions"
                else "Client cost per day"
            ),
            "dates": [d.isoformat() for d in dates],
            "series": series,
            "metric": attr,
        })
    return charts


@dataclass
class StrategyPacing:
    """A strategy's sold split beside what actually ran under it.

    The sold side comes from the seeded sheets, the delivered side from the
    feed. They are paired on the targeting rather than the whole label,
    because the two name products differently - "FB/IG - Category" against
    "FB - Category Facebook".
    """

    label: str
    match_key: str | None
    monthly_target: float | None
    total_target: float | None
    rate: float | None
    delivered: float = 0.0
    matched_labels: list[str] = field(default_factory=list)

    @property
    def remaining(self) -> float | None:
        if self.total_target is None:
            return None
        return self.total_target - self.delivered

    @property
    def share(self) -> float | None:
        """How much of what was sold has run."""
        if not self.total_target:
            return None
        return self.delivered / self.total_target


def strategy_pacing(session, view: "OrderView") -> list[StrategyPacing]:
    """The order's sold strategy split, with delivery matched onto it."""
    terms = sorted(
        session.execute(
            select(StrategyTerms).where(StrategyTerms.order_id == view.order.id)
        ).scalars(),
        key=lambda t: (t.sort_order, t.id),
    )
    if not terms:
        return []

    # Delivered, keyed by the targeting that ran it.
    delivered: dict[str, float] = defaultdict(float)
    labels: dict[str, list[str]] = defaultdict(list)
    for items in view.strategies.values():
        for series in items:
            key = sheets.match_key(series.label) or series.label.lower()
            if key:
                delivered[key] += series.total
                labels[key].append(series.label)

    out = []
    for term in terms:
        keys = [term.match_key or ""] + term_keys(term)[1:]
        out.append(
            StrategyPacing(
                label=term.label,
                match_key=term.match_key,
                monthly_target=term.monthly_target,
                total_target=term.total_target,
                rate=term.rate,
                delivered=sum(delivered.get(k, 0.0) for k in keys),
                matched_labels=sorted({l for k in keys for l in labels.get(k, [])}),
            )
        )
    return out


# --------------------------------------------------------------------------
# Campaign linking
# --------------------------------------------------------------------------
@dataclass
class CampaignCandidate:
    """A DSP campaign in the feed that could be what a line item bought."""

    data_source: str
    campaign_id: str
    campaign_name: str | None
    product: str | None
    external_line_item_id: str | None
    month_impressions: float = 0.0
    month_cost: float = 0.0
    impressions: float = 0.0
    cost: float = 0.0
    first_date: dt.date | None = None
    last_date: dt.date | None = None
    # The line item this campaign already reaches, and how it got there.
    taken_by: int | None = None
    taken_how: str | None = None  # "id" or "link"

    # Which net caught this one, so the dialog can say why it is listed.
    found_by: str = ""

    @property
    def key(self) -> str:
        return f"{self.data_source}␟{self.campaign_id}"

    @property
    def label(self) -> str:
        name = (self.campaign_name or "").strip()
        return name or f"{self.data_source} {self.campaign_id}"


@dataclass
class LinkRow:
    """One line item, and what delivery currently reaches it."""

    line_item: LineItem
    label: str
    code: str
    hex: str
    text_hex: str
    # A line item can be bought across several campaigns - a Meta line split
    # into an impressions campaign and a leads one is ordinary - so this is a
    # set, not a single choice. The other direction stays one-to-one: a
    # campaign belongs to one line item, or its delivery counts twice.
    links: list[CampaignLink] = field(default_factory=list)
    matched_campaigns: list[CampaignCandidate] = field(default_factory=list)
    excluded: set[tuple[str, str]] = field(default_factory=set)
    served: float = 0.0
    is_money: bool = False

    @property
    def state(self) -> str:
        """What the row needs from a human, in one word.

        `linked` and `matched` are both fine; `unmatched` is the one that
        costs the buying team a wrong number on the page.
        """
        if self.links:
            return (
                "verified"
                if all(link.ops_verified for link in self.links)
                else "linked"
            )
        if self.matched_campaigns:
            return "matched"
        return "unmatched"

    @property
    def linked_by(self) -> str | None:
        for link in self.links:
            if link.linked_by:
                return link.linked_by
        return None

    @property
    def linked_keys(self) -> str:
        """The campaigns on this row, for the dialog to tick on open: the
        ones linked by hand and the ones matching on its id, less any a
        buyer unticked."""
        keys = [f"{link.data_source}\u241f{link.campaign_id}" for link in self.links]
        keys += [c.key for c in self.matched_campaigns
                 if (c.data_source, c.campaign_id) not in self.excluded]
        return ",".join(dict.fromkeys(keys))


@dataclass
class LinkingView:
    rows: list[LinkRow]
    candidates: list[CampaignCandidate]
    as_of: dt.date

    @property
    def unmatched_count(self) -> int:
        return sum(1 for r in self.rows if r.state == "unmatched")

    @property
    def free_candidates(self) -> list[CampaignCandidate]:
        """Campaigns nothing on this order is already reading."""
        return [c for c in self.candidates if c.taken_by is None]


NAMED_LOOKBACK_DAYS = 120

# Every campaign name seen over the lookback, read once per load of data.
# No index answers LIKE '%53675%', so asking the delivery table per order
# page read months of rows every time; held here, it is a scan of a few
# thousand names in memory.
_names_lock = threading.Lock()
_names: tuple[tuple, list[tuple[str, str, str]]] | None = None


@timing.timed("campaign names")
def _campaign_names(session, since: dt.date) -> list[tuple[str, str, str]]:
    """(source, campaign, lowercase name) for every name used since `since`.

    Read from `feed_campaigns`, which the load keeps up; topped up here from
    the last few days of delivery when a load ran before this table caught
    up. Held in memory until the table moves."""
    global _names
    refresh_feed_campaigns(session)
    newest = session.execute(
        select(func.max(FeedCampaign.last_date), func.count())
        .select_from(FeedCampaign)
    ).one()
    key = (str(session.get_bind().url), since, tuple(newest))
    with _names_lock:
        if _names is not None and _names[0] == key:
            return _names[1]
        rows = [
            (source, campaign, name.lower())
            for source, campaign, name in session.execute(
                select(
                    FeedCampaign.data_source,
                    FeedCampaign.campaign_id,
                    FeedCampaign.campaign_name,
                ).where(FeedCampaign.last_date >= since)
            )
        ]
        _names = (key, rows)
        return rows


# Days re-read when topping up: the load rewrites the last three.
FEED_CAMPAIGN_OVERLAP = 4


def refresh_feed_campaigns(session) -> int:
    """Bring `feed_campaigns` up to the newest delivery. Cheap when current:
    two max() lookups on indexed dates."""
    latest = session.execute(select(func.max(DailyDelivery.date))).scalar()
    have = session.execute(select(func.max(FeedCampaign.last_date))).scalar()
    if latest is None or (have is not None and have >= latest):
        return 0
    start = (have - dt.timedelta(days=FEED_CAMPAIGN_OVERLAP)) if have \
        else latest - dt.timedelta(days=150)
    found = session.execute(
        select(
            DailyDelivery.data_source, DailyDelivery.campaign_id,
            DailyDelivery.campaign_name, func.max(DailyDelivery.date),
        )
        .where(
            DailyDelivery.date >= start,
            DailyDelivery.campaign_name.is_not(None),
            DailyDelivery.data_source.is_not(None),
            DailyDelivery.campaign_id.is_not(None),
        )
        .group_by(DailyDelivery.data_source, DailyDelivery.campaign_id,
                  DailyDelivery.campaign_name)
    ).all()
    changed = 0
    for source, campaign, name, last in found:
        name = name[:400]
        row = session.get(FeedCampaign, (source, campaign, name))
        if row is None:
            session.add(FeedCampaign(data_source=source, campaign_id=campaign,
                                     campaign_name=name, last_date=last))
            changed += 1
        elif row.last_date is None or last > row.last_date:
            row.last_date = last
            changed += 1
    session.flush()
    return changed


@timing.timed("campaign candidates")
def campaign_candidates(
    session, order: Order, join: "_Join", as_of: dt.date
) -> list[CampaignCandidate]:
    """Every campaign in the feed that plausibly belongs to this order.

    Three nets, because none of them is reliable on its own:

    * the **client name** exactly as the feed writes it. A campaign built
      before the order was written carries the client but no order id,
      which is the case linking exists for.
    * the **order id**, which catches a campaign the feed files under a
      differently-spelled client - the shop that is "Peters Heating & Air"
      on one side and "Peters Heating and Air Conditioning" on the other.
    * the **order number appearing in the campaign's own name**, which is
      how the buying team names them and the only net that catches a
      campaign where both of the other two are wrong.

    Each candidate says which net caught it, because "why is this one here"
    and "why is that one not" are the two questions the dialog gets asked.
    """
    conditions = []
    reasons: list[tuple[str, object]] = []
    if order.client and order.client.name:
        clause = DailyDelivery.client_name == order.client.name
        conditions.append(clause)
        reasons.append(("client", clause))
    if order.external_order_id:
        clause = DailyDelivery.external_order_id == order.external_order_id
        conditions.append(clause)
        reasons.append(("order id", clause))
        # The team writes the order number into the campaign name. Found
        # among the last few months' names held in memory; the campaigns it
        # names are then read whole by their own index. Asked of the
        # delivery table, this one clause was most of a minute per page.
        since = as_of - dt.timedelta(days=NAMED_LOOKBACK_DAYS)
        needle = order.external_order_id.lower()
        named_keys = sorted({
            (source, campaign)
            for source, campaign, name in _campaign_names(session, since)
            if needle in name
        })
        if named_keys:
            named = tuple_(DailyDelivery.data_source, DailyDelivery.campaign_id).in_(
                [tuple(k) for k in named_keys]
            )
            conditions.append(named)
            reasons.append(("named", named))
    ids = [i for i in join.external_ids if i]
    if ids:
        # Delivery that reaches a line item on its id alone, under another
        # client and order (a StackAdapt test beside the AdLib original):
        # listed so each campaign can be kept or left out.
        clause = DailyDelivery.external_line_item_id.in_(ids)
        conditions.append(clause)
        reasons.append(("line item id", clause))
    if not conditions:
        return []

    # The calendar month, not the flight's slice of it: a candidate campaign
    # is not yet attached to a flight, so the flight's dates say nothing
    # about it.
    month_start, _ = month_bounds(as_of)

    # Month to date and lifetime in one pass. Two queries over a client's
    # whole delivery to show one table was half the order page's wait.
    in_month = (DailyDelivery.date >= month_start) & (DailyDelivery.date <= as_of)
    month_impressions = case((in_month, DailyDelivery.impressions), else_=0.0)
    month_cost = case((in_month, DailyDelivery.cost), else_=0.0)

    stmt = (
        select(
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            func.max(DailyDelivery.campaign_name),
            func.max(DailyDelivery.product),
            func.max(DailyDelivery.external_line_item_id),
            func.sum(DailyDelivery.impressions),
            func.sum(DailyDelivery.cost),
            func.min(DailyDelivery.date),
            func.max(DailyDelivery.date),
            func.sum(month_impressions),
            func.sum(month_cost),
            func.max(DailyDelivery.client_name),
            func.max(DailyDelivery.external_order_id),
        )
        .where(or_(*conditions))
        .group_by(DailyDelivery.data_source, DailyDelivery.campaign_id)
    )

    out: list[CampaignCandidate] = []
    for (
        source, campaign, name, product, li_id, impressions, cost, first, last,
        month_impr, month_spend, client_name, delivery_order,
    ) in session.execute(stmt):
        candidate = CampaignCandidate(
            data_source=source,
            campaign_id=campaign,
            campaign_name=name,
            product=product,
            external_line_item_id=li_id,
            month_impressions=float(month_impr or 0),
            month_cost=float(month_spend or 0),
            impressions=float(impressions or 0),
            cost=float(cost or 0),
            first_date=first,
            last_date=last,
            found_by=_found_by(order, client_name, li_id, name, delivery_order),
        )
        by_id = join.resolve(order.external_order_id, li_id)
        if by_id is not None:
            candidate.taken_by, candidate.taken_how = by_id, "id"
        elif (source, campaign) in join.by_link:
            candidate.taken_by = join.by_link[(source, campaign)]
            candidate.taken_how = "link"
        # A campaign that has never delivered cannot be what a line item is
        # reading, and the feed carries rollup rows that are not campaigns at
        # all. Anything already attached stays listed whatever it has served,
        # so a link is never silently unpickable.
        if not (candidate.impressions or candidate.cost) and candidate.taken_by is None:
            continue
        out.append(candidate)

    out.sort(key=lambda c: (-c.month_impressions, -c.impressions, c.label))
    return out


@timing.timed("linking")
def linking_view(
    session,
    order: Order,
    as_of: dt.date | None = None,
    daily: dict[int, list[DailyPoint]] | None = None,
) -> LinkingView:
    """What each line item is reading, and what is going unread.

    Non-paced products are left out here as everywhere else: there is no
    campaign to link a Live Chat line to.

    `daily` is the per-line-item delivery the order page has already worked
    out. Rebuilding it here meant every order page aggregated the same
    delivery twice, for the same numbers.
    """
    as_of = as_of or latest_delivery_date(session) or dt.date.today()
    line_items = [
        li for li in sorted(order.line_items, key=lambda li: (li.sort_order, li.id))
        if products.is_paced(li.product)
    ]
    join = _delivery_join(session, line_items)
    candidates = campaign_candidates(session, order, join, as_of)
    if daily is None:
        daily = _daily_by_line_item(session, line_items)

    links: dict[int, list[CampaignLink]] = defaultdict(list)
    excluded: dict[int, set[tuple[str, str]]] = defaultdict(set)
    for link in session.execute(
        select(CampaignLink)
        .where(CampaignLink.line_item_id.in_([li.id for li in line_items] or [0]))
        .order_by(CampaignLink.campaign_name, CampaignLink.campaign_id)
    ).scalars():
        if link.excluded:
            excluded[link.line_item_id].add((link.data_source, link.campaign_id))
        else:
            links[link.line_item_id].append(link)

    is_money = order.pacing_type != "impression"
    rows: list[LinkRow] = []
    for item in line_items:
        entry = products.lookup(item.product)
        points = daily.get(item.id, [])
        rows.append(
            LinkRow(
                line_item=item,
                label=item.product or item.name,
                code=products.abbreviation(item.product),
                hex=entry.hex if entry else "#002D58",
                text_hex=entry.text_hex if entry else "#FFFFFF",
                links=links.get(item.id, []),
                matched_campaigns=[
                    c for c in candidates
                    if c.taken_by == item.id and c.taken_how == "id"
                ],
                excluded=excluded.get(item.id, set()),
                served=sum(p.cost if is_money else p.impressions for p in points),
                is_money=is_money,
            )
        )

    return LinkingView(rows=rows, candidates=candidates, as_of=as_of)


# --------------------------------------------------------------------------
# Summed delivery, for pages that never show a day
# --------------------------------------------------------------------------
def _totals_by_line_item(
    session, line_items: list[LineItem], as_of: dt.date
) -> tuple[dict[int, DeliveryTotals], list[LineItem]]:
    """Per line item: lifetime and month-to-date, summed by the database.

    The overview shows no daily figures at all, so fetching each line item's
    days to add them up in Python was a third of a million rows to render a
    page of a hundred and fifty orders. Summed here, it is one row per line
    item.

    A row also has to know its delivery inside the flight, and the flight
    differs per line item so the database cannot window it in the same pass.
    It does not have to: where everything a line item ran falls inside its
    flight - which is the ordinary case - the flight sums are the lifetime
    sums, and the month-window sums are the calendar month's. Whatever ran
    outside its flight is handed back as the second return value, for the
    caller to work out day by day the slow way. Correct either way; the fast
    path just covers almost everything.
    """
    join = _delivery_join(session, line_items)
    if not join:
        return {}, []

    month_start, _ = month_bounds(as_of)
    in_month = (DailyDelivery.date >= month_start) & (DailyDelivery.date <= month_through(as_of))

    # Finished months come from the saved totals, the rest from the days.
    saved = rollups.done(session, before=as_of)
    M, zero = DeliveryMonth, literal(0.0)
    months = select(
        M.external_order_id, M.external_line_item_id, M.data_source, M.campaign_id,
        func.sum(M.impressions), func.sum(M.clicks), func.sum(M.cost), func.sum(M.conversions),
        zero, zero, zero, zero, func.min(M.first_day), func.max(M.last_day),
    ).where(join.where(M), M.month.in_(saved)).group_by(
        M.external_order_id, M.external_line_item_id, M.data_source, M.campaign_id)

    def month_of(column):
        return func.sum(case((in_month, column), else_=0.0))

    stmt = (
        select(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
            func.sum(DailyDelivery.impressions),
            func.sum(DailyDelivery.clicks),
            func.sum(DailyDelivery.cost),
            func.sum(DailyDelivery.conversions),
            month_of(DailyDelivery.impressions),
            month_of(DailyDelivery.clicks),
            month_of(DailyDelivery.cost),
            month_of(DailyDelivery.conversions),
            func.min(DailyDelivery.date),
            func.max(DailyDelivery.date),
        )
        .where(join.where(), rollups.days_not_in(saved))
        .group_by(
            DailyDelivery.external_order_id,
            DailyDelivery.external_line_item_id,
            DailyDelivery.data_source,
            DailyDelivery.campaign_id,
        )
    )

    gathered: dict[int, list] = {}
    shared_items: set[int] = set()
    for (
        order_id, li_id, source, campaign,
        impressions, clicks, cost, conversions,
        m_impressions, m_clicks, m_cost, m_conversions,
        first, last,
    ) in chain(session.execute(stmt), session.execute(months) if saved else ()):
        if (source, campaign) in join.shared and join.resolve(order_id, li_id) is None:
            # Shared campaign: split by day on the slow path.
            shared_items.update(
                w[0] for w in join.shared[(source, campaign)] if w[0] in join.in_view
            )
            continue
        target = join.resolve(order_id, li_id, source, campaign)
        if target is None:
            continue
        bucket = gathered.get(target)
        if bucket is None:
            bucket = gathered[target] = [Totals(), Totals(), None, None]
        bucket[0].impressions += float(impressions or 0)
        bucket[0].clicks += float(clicks or 0)
        bucket[0].cost += float(cost or 0)
        bucket[0].conversions += float(conversions or 0)
        bucket[1].impressions += float(m_impressions or 0)
        bucket[1].clicks += float(m_clicks or 0)
        bucket[1].cost += float(m_cost or 0)
        bucket[1].conversions += float(m_conversions or 0)
        if first is not None:
            bucket[2] = first if bucket[2] is None else min(bucket[2], first)
        if last is not None:
            bucket[3] = last if bucket[3] is None else max(bucket[3], last)

    by_id = {li.id: li for li in line_items}
    out: dict[int, DeliveryTotals] = {}
    spilled: list[LineItem] = []
    spilled.extend(by_id[i] for i in shared_items if i in by_id)
    for line_item_id, (every, month, first, last) in gathered.items():
        item = by_id.get(line_item_id)
        if item is None or line_item_id in shared_items:
            continue
        order = item.order
        start = item.start_date or order.start_date
        end = item.end_date or order.end_date
        inside = (
            start is None
            or end is None
            or first is None
            or last is None
            or (start <= first and last <= end)
        )
        if not inside:
            spilled.append(item)
            continue
        out[line_item_id] = DeliveryTotals(
            every=every, in_flight=every, in_month=month, first=first
        )
    return out, spilled


# --------------------------------------------------------------------------
# Strategy level
# --------------------------------------------------------------------------
def sold_strategy_names(item: LineItem) -> list[str]:
    """The targeting the client bought on this product, as the order lists it.

    One cell, several strategies, and no agreement on the separator - the
    export writes commas, semicolons, slashes and newlines depending on who
    typed it.
    """
    raw = (item.sold_strategies or "").strip()
    if not raw:
        return []
    parts = re.split(r"[;,\n|/]+", raw)
    seen: list[str] = []
    # On Mobile Conquesting, Cross Platform is the audience it builds for
    # other products to retarget, never a strategy that serves there.
    mobile = "mobile conquesting" in (item.product or "").lower()
    for part in parts:
        name = part.strip(" -\t")
        if mobile and sheets.match_key(name) == "cross platform":
            continue
        if name and name.lower() not in {p.lower() for p in seen}:
            seen.append(name)
    return seen


@dataclass
class ObservedStrategy:
    """Targeting the feed is reporting under a product, and its share.

    What is actually running is knowable without anybody typing it. The
    split that is missing is the *sold* one - how much of the product each
    targeting was bought for - and the running shares are the obvious first
    draft of it.
    """

    label: str
    match_key: str | None
    delivered: float = 0.0
    share: float = 0.0
    # True when a sold row already claims this targeting.
    claimed: bool = False
    # True when the order says the client bought this targeting. A strategy
    # running that nobody bought, or bought and not running, are both worth
    # seeing - and only the order can say which is which.
    sold: bool = False
    # What the feed actually called it. The label above is the targeting -
    # "M - Retargeting" - which is how the buying team writes it; the feed
    # writes "FB - Retargeting Facebook Premium", and both are worth having.
    raw_labels: list[str] = field(default_factory=list)
    # What it cost, at the rate this strategy is set up at - which is the
    # product's, except on a merged-CPM product where each half has its own.
    spend: float = 0.0
    cpm: float | None = None
    days: int = 0
    # Performance, which is the other half of why a buyer opens this tab.
    impressions: float = 0.0
    clicks: float = 0.0
    conversions: float = 0.0

    @property
    def ctr(self) -> float | None:
        return (self.clicks / self.impressions) if self.impressions else None

    @property
    def per_day(self) -> float:
        return (self.delivered / self.days) if self.days else 0.0

    @property
    def spend_per_day(self) -> float:
        return (self.spend / self.days) if self.days else 0.0


@dataclass
class StrategyBlock:
    """One product, and the targeting bought under it.

    The hand-kept sheet is laid out this way - a product heading, its
    strategies beneath, then a Total row - because that is the grain a buyer
    adjusts at. A line item under-pacing says nothing about which targeting
    to push; this does.
    """

    line_item: LineItem
    label: str
    code: str
    hex: str
    text_hex: str
    rows: list[PacingRow] = field(default_factory=list)
    terms: list[StrategyTerms] = field(default_factory=list)
    total: PacingRow | None = None
    # Delivery under this product that no sold strategy accounts for.
    unclaimed: float = 0.0
    unclaimed_labels: list[str] = field(default_factory=list)
    # Every targeting the feed reports under this product, with its share.
    observed: list[ObservedStrategy] = field(default_factory=list)
    # What the order says the client bought on this product.
    sold_names: list[str] = field(default_factory=list)
    # Bought, but nothing running under it.
    not_running: list[str] = field(default_factory=list)

    @property
    def observed_total(self) -> float:
        return sum(o.delivered for o in self.observed)

    @property
    def observed_spend(self) -> float:
        return sum(o.spend for o in self.observed)

    @property
    def observed_clicks(self) -> float:
        return sum(o.clicks for o in self.observed)

    @property
    def observed_conversions(self) -> float:
        return sum(o.conversions for o in self.observed)

    @property
    def observed_ctr(self) -> float | None:
        impressions = sum(o.impressions for o in self.observed)
        return (self.observed_clicks / impressions) if impressions else None

    @property
    def observed_days(self) -> int:
        return max((o.days for o in self.observed), default=0)

    @property
    def observed_per_day(self) -> float:
        days = self.observed_days
        return (self.observed_total / days) if days else 0.0

    @property
    def observed_spend_per_day(self) -> float:
        days = self.observed_days
        return (self.observed_spend / days) if days else 0.0

    @property
    def rate(self) -> float:
        item = self.line_item
        return item.goal_cpm or item.goal_cpc or item.goal_cpe or 0.0


def term_keys(term: StrategyTerms) -> list[str]:
    """The delivery groups a strategy row claims: its own targeting, then
    any a buyer linked to it by hand."""
    own = sheets.match_key(term.label) or term.label.lower()
    linked = [k.strip() for k in (term.linked_keys or "").splitlines() if k.strip()]
    return [own] + [k for k in linked if k != own]


def channel_of(text: str | None) -> str | None:
    """"ctv", "video" or None, from a row label or a feed name."""
    t = (text or "").strip().lower()
    if t.startswith("ctv - ") or any(
        re.search(r"\b" + re.escape(w) + r"\b", t) for w in ratecard.CTV_WORDS
    ):
        return "ctv"
    if t.startswith("v - ") or any(
        re.search(r"\b" + re.escape(w) + r"\b", t) for w in ratecard.VIDEO_WORDS
    ):
        return "video"
    return None


def series_channel(series: "StrategySeries") -> str | None:
    """The half a delivery line ran on: the feed's product, else its name."""
    return channel_of(series.product) or next(
        (c for c in (channel_of(n) for n in sorted(series.names)) if c), None
    )


def claim(term: StrategyTerms, ran: dict[str, "StrategySeries"],
          taken: set[str] | frozenset = frozenset()):
    """(the delivery a row claims merged into one series or None, keys used).

    Delivery an earlier row already claimed (`taken`) is left out, so two
    rows with the same targeting don't both count the same serve.
    """
    own, *linked = term_keys(term)
    keys = []
    # A "CTV - " row takes CTV delivery and a "V - " row takes video, on a
    # CTV + Video line where both halves run the same targeting.
    want = channel_of(term.label)
    # Its targeting's first DSP line still free: "keyword", else "keyword#2".
    n = 1
    while True:
        k = own if n == 1 else f"{own}#{n}"
        if k not in ran:
            if n > 1:
                break
        elif k not in taken and (want is None or series_channel(ran[k]) in (None, want)):
            keys.append(k)
            break
        n += 1
        if n > 50:
            break
    keys += [k for k in linked if k in ran and k not in taken and k not in keys]
    if not keys:
        return None, []
    if len(keys) == 1:
        return ran[keys[0]], keys
    return _merge([ran[k] for k in keys]), keys


def _merge(parts: list["StrategySeries"]) -> "StrategySeries":
    first = parts[0]
    out = StrategySeries(
        line_item_id=first.line_item_id,
        label=first.label,
        product=first.product,
        by_date={},
        metrics_by_date={},
    )
    for series in parts:
        for date, value in series.by_date.items():
            out.by_date[date] = out.by_date.get(date, 0.0) + value
        for date, values in series.metrics_by_date.items():
            bucket = out.metrics_by_date.setdefault(date, [0.0, 0.0, 0.0, 0.0])
            for index in range(4):
                bucket[index] += values[index]
        out.total += series.total
        out.impressions += series.impressions
        out.clicks += series.clicks
        out.cost += series.cost
        out.conversions += series.conversions
        out.names |= series.names
        out.campaigns |= series.campaigns
    return out


def group_by_targeting(
    product: str | None, running: list["StrategySeries"]
) -> list[tuple[str, str, "StrategySeries", list[str]]]:
    """Roll a product's delivery up by the targeting that ran it.

    The feed reports a campaign per audience and names each one in full;
    the buying team works in targeting. Used by the breakout and by the
    drafting both, so the two cannot end up calling the same thing by
    different names - which they did, and the drafted rows then matched
    nothing on the page they were drafted from.

    Returns (key, label, merged series, the feed's own names).
    """
    merged: dict[str, StrategySeries] = {}
    raw: dict[str, list[str]] = defaultdict(list)
    combined = combined_strategy(product)
    # Two DSP lines with the same targeting (a Keyword line per market) are
    # two rows, not one: the first keeps the targeting's key, the next get
    # "<key>#2", "#3". The same line reported under more than one id still
    # merges, by its name.
    named: dict[tuple[str, str], str] = {}
    per_base: dict[str, int] = defaultdict(int)
    by_label: dict[str, str] = {}
    series_key: dict[int, str] = {}

    def base_of(series) -> str:
        if combined:
            return COMBINED_KEY
        # The strategy's own name first: StackAdapt types every line
        # "Video" and AdLib types a Content line "Behavioral", so the name
        # is what says the targeting and what lines the two DSPs up.
        key = next(
            (k for k in (sheets.match_key(n) for n in sorted(series.names)) if k),
            None,
        ) or sheets.match_key(series.label)
        if key is None and _does_category_targeting(product):
            # Labelled category targeting (an audience list with no
            # targeting word), so it pairs with the Category row too.
            key = "category"
        return key or series.label.lower()

    def name_of(series) -> str:
        if combined:
            return ""
        # By name, across DSPs: the same strategy on AdLib and StackAdapt
        # is one line, and a Meta campaign rebuilt under a new id is too.
        # A trailing " - <line item id>" is naming, so it is dropped.
        return (
            "|".join(sorted({_NAME_ID_TAIL.sub("", n).strip().lower()
                             for n in series.names}))
            or series.label.strip().lower()
        )

    # Numbered by which line started first, then by name, so a line keeps
    # its number (and the split row that claims it) when another overtakes it.
    for series in sorted(
        running,
        key=lambda s: (not s.names, min(s.by_date) if s.by_date else dt.date.max,
                       name_of(s)),
    ):
        base, name = base_of(series), name_of(series)
        key = named.get((base, name))
        if key is None and not series.names:
            # Unnamed delivery joins the first line it shares a label with.
            key = by_label.get(series.label.strip().lower())
        if key is None:
            per_base[base] += 1
            key = base if per_base[base] == 1 else f"{base}#{per_base[base]}"
            named[(base, name)] = key
        by_label.setdefault(series.label.strip().lower(), key)
        series_key[id(series)] = key

    for series in running:
        key = series_key[id(series)]
        raw[key].append(series.label)
        existing = merged.get(key)
        if existing is None:
            merged[key] = StrategySeries(
                line_item_id=series.line_item_id,
                label=series.label,
                product=series.product,
                by_date=dict(series.by_date),
                total=series.total,
                impressions=series.impressions,
                clicks=series.clicks,
                cost=series.cost,
                conversions=series.conversions,
                metrics_by_date={
                    date: list(values) for date, values in series.metrics_by_date.items()
                },
                names=set(series.names),
                campaigns=set(series.campaigns),
            )
            continue
        existing.names |= series.names
        existing.campaigns |= series.campaigns
        for date, value in series.by_date.items():
            existing.by_date[date] = existing.by_date.get(date, 0.0) + value
        for date, values in series.metrics_by_date.items():
            bucket = existing.metrics_by_date.setdefault(date, [0.0, 0.0, 0.0, 0.0])
            for index in range(4):
                bucket[index] += values[index]
        existing.total += series.total
        existing.impressions += series.impressions
        existing.clicks += series.clicks
        existing.cost += series.cost
        existing.conversions += series.conversions

    return [
        (key, strategy_label(product, key.split("#")[0], series.label), series,
         sorted(set(raw[key])))
        for key, series in merged.items()
    ]


def _found_by(order: Order, client_name, line_item_id, campaign_name,
              delivery_order=None) -> str:
    """Why this campaign is on the list."""
    reasons = []
    if order.client and client_name == order.client.name:
        reasons.append("client")
    order_id = order.external_order_id
    if order_id and campaign_name and order_id in str(campaign_name):
        reasons.append("named for this order")
    if not reasons:
        reasons.append(
            "order id" if delivery_order is None or delivery_order == order_id
            else "line item id")
    return " · ".join(reasons)


# Products the platform runs as one campaign and reports as one line.
# Performance Max serves search themes, categories and retargeting out of a
# single campaign and gives back no split, so every row that arrives under
# it is the same row - and breaking it out by whatever the feed happened to
# name a row invented a "Retargeting" line that nobody bought.
COMBINED_STRATEGY = {
    "performancemaxads": "Search Theme/Category/Retargeting",
    "performancemaxadsmgmt": "Search Theme/Category/Retargeting",
}
COMBINED_KEY = "combined"


def combined_strategy(product: str | None) -> str | None:
    """The one strategy label this product reports under, if it has one."""
    entry = products.lookup(product)
    name = entry.name if entry else (product or "")
    return COMBINED_STRATEGY.get(products._key(name))


def strategy_label(product: str | None, key: str, fallback: str) -> str:
    """What to call a strategy: the product, then the targeting.

    The feed writes "FB - Home Improvement Center/Interior Design Facebook
    Premium"; the buying team writes "FB - Premium", and every sheet they
    keep is in the second form. Showing the first made the strategy tab
    unreadable and impossible to line up against their own numbers.

    Where nothing matches a known targeting the feed's own name is kept -
    a name nobody recognises is better than a wrong one that looks tidy.
    """
    combined = combined_strategy(product)
    if combined:
        return combined
    code = products.abbreviation(product)
    targeting = sheets.TARGETING_LABELS.get(key)
    if not targeting and _does_category_targeting(product):
        # An audience list with no targeting word in it is category
        # targeting: "M - Air Conditioning & Heating Mobile" is Mobile
        # Conquesting's category targeting, not a strategy of its own. The
        # feed's own name stays visible under it, so a genuinely new kind of
        # targeting shows up as something to correct rather than vanishing.
        targeting = sheets.TARGETING_LABELS["category"]
    if not targeting:
        return fallback
    return f"{code} - {targeting}" if code else targeting


# Products bought against an audience. Search and Performance Max are not:
# an unrecognised strategy on one of those is a search term or an asset
# group, and calling it a category would be wrong rather than merely vague.
NO_CATEGORY_TARGETING = {
    "payperclickads", "linkedinads", "performancemaxads",
    "performancemaxadsmgmt", "searchengineoptimization", "livechat",
    "websitevisitorid", "onlinereputationmanagement",
}


def _does_category_targeting(product: str | None) -> bool:
    entry = products.lookup(product)
    if entry is None:
        return False
    return products._key(entry.name) not in NO_CATEGORY_TARGETING


def _strategy_line_item(term: StrategyTerms, line_items: list[LineItem]) -> LineItem | None:
    """Which product a strategy runs under.

    Its own, when a buyer has said so. Otherwise the product its label names,
    matched against the products actually on this order rather than against
    every product that exists - "D - Behavioral" on an order with no Display
    line belongs to nothing, and guessing would be worse than saying so.
    """
    if term.line_item_id:
        found = next((li for li in line_items if li.id == term.line_item_id), None)
        if found is not None:
            return found

    wanted = products.product_for_strategy(term.label)
    if not wanted:
        return None
    key = products._key(wanted)
    return next(
        (li for li in line_items if products._key(li.product or "") == key), None
    )


@timing.timed("strategy blocks")
def strategy_blocks(session, view: "OrderView") -> list[StrategyBlock]:
    """Per-strategy pacing, grouped under the product each runs in.

    Each row is computed by the same function that computes a line item's,
    against a stand-in carrying the strategy's own sold figures and its
    product's dates. Writing the arithmetic a second time here is how the
    two would come to disagree.
    """
    order = view.order
    line_items = [r.line_item for r in view.rows if r.line_item is not None]
    if not line_items:
        return []

    terms = sorted(
        session.execute(
            select(StrategyTerms).where(StrategyTerms.order_id == order.id)
        ).scalars(),
        key=lambda t: (t.sort_order, t.id),
    )


    by_product: dict[int, list[StrategyTerms]] = defaultdict(list)
    for term in terms:
        item = _strategy_line_item(term, line_items)
        if item is not None:
            by_product[item.id].append(term)

    blocks: list[StrategyBlock] = []
    for item in line_items:
        entry = products.lookup(item.product)
        block = StrategyBlock(
            line_item=item,
            label=item.product or item.name,
            code=products.abbreviation(item.product),
            hex=entry.hex if entry else "#002D58",
            text_hex=entry.text_hex if entry else "#FFFFFF",
            terms=by_product.get(item.id, []),
        )

        money = (item.pacing_type or order.pacing_type or "impression") != "impression"
        grouped = group_by_targeting(
            item.product, view.strategies.get(item.id, [])
        )
        ran = {key: series for key, _, series, _ in grouped}
        claimed: set[str] = set()
        for term in block.terms:
            series, keys = claim(term, ran, claimed)
            claimed.update(keys)
            points = [
                DailyPoint(
                    date=date,
                    impressions=value if not money else 0.0,
                    cost=value if money else 0.0,
                )
                for date, value in sorted((series.by_date if series else {}).items())
            ]
            # A row's total follows its monthly share of the product's total.
            # Totals were drafted from the product as it stood that day; when
            # the product's flight or total moved later, the stored totals
            # kept the old length and every row read as far ahead.
            total_target = term.total_target
            p_monthly = (item.monthly_spend if money else item.monthly_impressions)
            p_total = (item.total_spend if money else item.total_impressions)
            if term.monthly_target and p_monthly and p_total:
                total_target = term.monthly_target * p_total / p_monthly
            # A stand-in for the strategy: its own sold figures, its
            # product's flight and pacing type.
            ghost = LineItem(
                name=term.label,
                product=item.product,
                pacing_type=item.pacing_type,
                start_date=item.start_date,
                end_date=item.end_date,
                monthly_impressions=term.monthly_target,
                total_impressions=total_target,
                goal_cpm=term.rate,
                monthly_spend=term.monthly_target,
                total_spend=total_target,
                goal_cpc=term.rate,
            )
            row = compute_row(ghost, order, points, view.as_of)
            row.label = term.label
            row.strategy_id = term.id
            block.rows.append(row)

        for key, label, series, _ in grouped:
            if key not in claimed:
                block.unclaimed += series.total
                block.unclaimed_labels.append(label)

        running = sum(series.total for _, _, series, _ in grouped)
        rate = item.goal_cpm or item.goal_cpc or item.goal_cpe or 0.0
        # What the order says was bought, keyed on targeting so it pairs with
        # what ran however either side spells it.
        block.sold_names = sold_strategy_names(item)
        sold_keys = {
            sheets.match_key(name) or name.lower(): name
            for name in block.sold_names
        }
        block.observed = sorted(
            (
                ObservedStrategy(
                    label=label,
                    match_key=key if sheets.TARGETING_LABELS.get(key) else None,
                    delivered=series.total,
                    share=(series.total / running) if running else 0.0,
                    claimed=key in claimed,
                    sold=key in sold_keys,
                    raw_labels=raw,
                    # Impressions bought at a CPM cost that much; a spend
                    # product's delivery is already money. On a merged-CPM
                    # product - CTV + Video, Amazon Video & CTV - the rate
                    # is the half this strategy is actually set up at, not
                    # the blended one the line was bought at.
                    spend=series.total if money else (
                        series.total
                        * (ratecard.merged_strategy_cpm(item.product, label) or rate)
                        / 1000.0
                    ),
                    cpm=None if money else (
                        ratecard.merged_strategy_cpm(item.product, label) or rate
                    ),
                    days=len([v for v in series.by_date.values() if v]),
                    clicks=series.clicks,
                    conversions=series.conversions,
                    impressions=series.impressions,
                )
                for key, label, series, raw in grouped
            ),
            key=lambda o: -o.delivered,
        )

        # The product's own row, not a sum over its strategies. The goal is
        # the overall one - there is no requirement that a sold split exists,
        # and summing an empty split said every product had a goal of zero.
        block.total = next(
            (r for r in view.rows if r.line_item_id == item.id),
            total_row(block.rows, item.pacing_type or order.pacing_type or "impression"),
        )
        seen_keys = {
            sheets.match_key(o.label) or o.label.lower() for o in block.observed
        }
        block.not_running = [
            name
            for key, name in sold_keys.items()
            if key not in seen_keys
        ]
        blocks.append(block)

    return blocks


@dataclass
class DraftResult:
    orders_seen: int = 0
    orders_drafted: int = 0
    strategies_added: int = 0
    orders_without_delivery: int = 0

    def summary(self) -> str:
        parts = [
            f"{self.orders_drafted} orders given a split",
            f"{self.strategies_added} strategies drafted",
        ]
        if self.orders_without_delivery:
            parts.append(
                f"{self.orders_without_delivery} had nothing to draft from"
            )
        return ", ".join(parts) + f" (of {self.orders_seen} missing one)"


# Orders per batch. Each one costs a handful of queries and a page's worth of
# objects, and this runs in the web worker beside whatever else it is serving.
DRAFT_BATCH = 50

# A line that served within this many days counts as running.
RUNNING_DAYS = 7


def fill_lone_rows(session) -> int:
    """A product with one split row and no goals on it gets the product's.

    A row drafted before the product's goals loaded (a PPC line whose ad
    spend arrived later) was written blank and stayed blank. One row is the
    whole product, so its goals are not a guess. Returns rows filled.
    """
    counts = (
        select(StrategyTerms.line_item_id)
        .where(StrategyTerms.line_item_id.is_not(None))
        .group_by(StrategyTerms.line_item_id)
        .having(func.count() == 1)
    )
    filled = 0
    for term in session.execute(
        select(StrategyTerms).where(
            StrategyTerms.line_item_id.in_(counts),
            or_(StrategyTerms.monthly_target.is_(None), StrategyTerms.monthly_target == 0),
            or_(StrategyTerms.total_target.is_(None), StrategyTerms.total_target == 0),
        )
    ).scalars():
        item = session.get(LineItem, term.line_item_id)
        if item is None:
            continue
        kind = item.pacing_type or (item.order.pacing_type if item.order else None) or "impression"
        if kind == "impression":
            monthly, total, rate = item.monthly_impressions, item.total_impressions, item.goal_cpm
        elif kind == "click":
            monthly, total, rate = item.monthly_spend, item.total_spend, item.goal_cpc
        else:
            monthly, total, rate = item.client_monthly_budget, item.client_total_budget, item.goal_cpe
        if not (monthly or total):
            continue
        term.monthly_target, term.total_target = monthly, total
        if term.rate is None:
            term.rate = rate
        filled += 1
    session.flush()
    return filled


def add_extra_lines(session, as_of: dt.date | None = None) -> int:
    """Give a second DSP line of a targeting the split already has its own row.

    A Keyword line per market: the order lists Keyword once, the split has
    one Keyword row, and the second line would otherwise sit outside the
    split as "not sold". Rows are added with no goals for a buyer to fill.
    A running line with the same targeting as a row already there (a High CTR
    copy) is linked to that row instead. Returns how many rows were added.
    """
    as_of = as_of or latest_delivery_date(session) or dt.date.today()
    order_ids = list(
        session.execute(
            select(Order.id)
            .where(
                func.lower(func.coalesce(Order.order_type, "")) == PACEABLE_ORDER_TYPE,
                Order.active.is_(True),
                or_(Order.end_date.is_(None), Order.end_date >= as_of),
                Order.id.in_(select(StrategyTerms.order_id).distinct()),
            )
            .order_by(Order.id)
        ).scalars()
    )
    added = 0
    for start in range(0, len(order_ids), DRAFT_BATCH):
        batch = order_ids[start : start + DRAFT_BATCH]
        terms_by_item: dict[int, list[StrategyTerms]] = defaultdict(list)
        for term in session.execute(
            select(StrategyTerms)
            .where(StrategyTerms.order_id.in_(batch))
            .order_by(StrategyTerms.sort_order, StrategyTerms.id)
        ).scalars():
            if term.line_item_id:
                terms_by_item[term.line_item_id].append(term)
        items = list(
            session.execute(
                select(LineItem).where(LineItem.id.in_(list(terms_by_item)))
            ).scalars()
        )
        items = [
            li for li in items
            if products.is_paced(li.product) and not combined_strategy(li.product)
        ]
        series: dict[int, list[StrategySeries]] = {}
        for metric in ("impressions", "cost"):
            wanted = [
                li for li in items
                if ("impressions" if (li.pacing_type or li.order.pacing_type
                                      or "impression") == "impression" else "cost")
                == metric
            ]
            if wanted:
                series.update(strategy_series(session, wanted, metric=metric))

        for item in items:
            terms = terms_by_item[item.id]
            grouped = group_by_targeting(item.product, series.get(item.id, []))
            ran = {k: s for k, _, s, _ in grouped}
            claimed: set[str] = set()
            for term in terms:
                # A second line of the row's own targeting linked by hand
                # before it could have its own row gets one now.
                own, *linked = term_keys(term)
                keep = [k for k in linked if k.split("#")[0] != own]
                if len(keep) != len(linked):
                    term.linked_keys = "\n".join(keep) or None
                _, keys = claim(term, ran, claimed)
                claimed.update(keys)
                # Linked by hand counts as placed, even with no serve today.
                claimed.update(term_keys(term)[1:])
            # Auto rows from before that duplicate a row's targeting, with no
            # goals: fold their link into that row and drop them.
            for t in list(terms):
                if t.source != "running, not in split" or t.monthly_target or t.total_target:
                    continue
                twin = next((o for o in terms if o is not t and term_keys(o)[0] == term_keys(t)[0]), None)
                if twin is None:
                    continue
                extra = [k for k in term_keys(t)[1:] if k not in term_keys(twin)]
                if extra:
                    twin.linked_keys = "\n".join(term_keys(twin)[1:] + extra)
                session.delete(t)
                terms.remove(t)
            if not terms:
                continue
            owners = {term_keys(t)[0]: t for t in reversed(terms)}
            labels = {t.label for t in terms}
            next_sort = max((t.sort_order or 0) for t in terms) + 1
            for key in sorted(ran):
                if key in claimed or "#" not in key:
                    continue
                owner = owners.get(key.split("#")[0])
                if owner is None or not sheets.match_key(owner.label):
                    continue
                n = 2
                while f"{owner.label} {n}" in labels:
                    n += 1
                label = f"{owner.label} {n}"
                labels.add(label)
                session.add(StrategyTerms(
                    order_id=item.order_id, line_item_id=item.id, label=label,
                    match_key=owner.match_key, sort_order=next_sort,
                    source="second line",
                ))
                next_sort += 1
                claimed.add(key)
                added += 1
            # Any other line still running that no row claims (a retargeting
            # campaign the order never listed) gets its own row, linked to it.
            recent = as_of - dt.timedelta(days=RUNNING_DAYS)
            label_of = {k: label for k, label, _, _ in grouped}
            for key in sorted(ran):
                line = ran[key]
                if key in claimed or line.total <= 0:
                    continue
                if not line.by_date or max(line.by_date) < recent:
                    continue
                base = label_of.get(key) or line.label
                # Same targeting as a row already on the line (a High CTR copy
                # of a campaign, say): the serve joins that row, not a new one.
                twin = owners.get(sheets.match_key(base) or "")
                if twin is not None:
                    twin.linked_keys = "\n".join(
                        [k for k in (twin.linked_keys or "").splitlines() if k.strip()] + [key])
                    claimed.add(key)
                    continue
                label, n = base, 1
                while label in labels:
                    n += 1
                    label = f"{base} {n}"
                labels.add(label)
                term = StrategyTerms(
                    order_id=item.order_id, line_item_id=item.id, label=label,
                    match_key=sheets.match_key(label), sort_order=next_sort,
                    source="running, not in split",
                )
                if term_keys(term)[0] != key:
                    term.linked_keys = key
                session.add(term)
                next_sort += 1
                claimed.add(key)
                added += 1
        session.flush()
        session.expunge_all()
    return added


def retarget_orphan_rows(session, as_of: dt.date | None = None) -> int:
    """Point a row left behind by a misread targeting at the line it meant.

    AdLib types an AI or Content line "Behavioral", so splits drafted from
    that read got a second Behavioral row for it. Read by name, the line is
    AI and the second row claims nothing. Each such row takes an unclaimed
    line, in order, until the lines run out; one with no goals left after
    that is removed. Returns rows moved or removed.
    """
    as_of = as_of or latest_delivery_date(session) or dt.date.today()
    order_ids = list(
        session.execute(
            select(Order.id)
            .where(
                func.lower(func.coalesce(Order.order_type, "")) == PACEABLE_ORDER_TYPE,
                Order.active.is_(True),
                or_(Order.end_date.is_(None), Order.end_date >= as_of),
                Order.id.in_(select(StrategyTerms.order_id).distinct()),
            )
            .order_by(Order.id)
        ).scalars()
    )
    moved = 0
    for start in range(0, len(order_ids), DRAFT_BATCH):
        batch = order_ids[start : start + DRAFT_BATCH]
        terms_by_item: dict[int, list[StrategyTerms]] = defaultdict(list)
        for term in session.execute(
            select(StrategyTerms)
            .where(StrategyTerms.order_id.in_(batch))
            .order_by(StrategyTerms.sort_order, StrategyTerms.id)
        ).scalars():
            if term.line_item_id:
                terms_by_item[term.line_item_id].append(term)
        items = [
            li for li in session.execute(
                select(LineItem).where(LineItem.id.in_(list(terms_by_item)))
            ).scalars()
            if products.is_paced(li.product) and not combined_strategy(li.product)
        ]
        series: dict[int, list[StrategySeries]] = {}
        for metric in ("impressions", "cost"):
            wanted = [
                li for li in items
                if ("impressions" if (li.pacing_type or li.order.pacing_type
                                      or "impression") == "impression" else "cost")
                == metric
            ]
            if wanted:
                series.update(strategy_series(session, wanted, metric=metric))
        for item in items:
            terms = terms_by_item[item.id]
            grouped = group_by_targeting(item.product, series.get(item.id, []))
            ran = {k: s for k, _, s, _ in grouped}
            labels = {k: label for k, label, _, _ in grouped}
            claimed: set[str] = set()
            owners: set[str] = set()
            orphans: list[StrategyTerms] = []
            for term in terms:
                _, keys = claim(term, ran, claimed)
                claimed.update(keys)
                claimed.update(term_keys(term)[1:])
                own = term_keys(term)[0]
                if keys:
                    owners.add(own)
                elif own in owners and not term.linked_keys:
                    orphans.append(term)
            free = [k for k in ran if k not in claimed and "#" not in k]
            taken = {t.label for t in terms}
            # A repeat with no goals, no delivery and nothing left to take
            # is a leftover; it goes.
            for term in orphans[len(free):]:
                if term.monthly_target is None and term.total_target is None:
                    session.delete(term)
                    moved += 1
            for term, key in zip(orphans, free):
                label = labels[key]
                base, n = label, 1
                while label in taken:
                    n += 1
                    label = f"{base} {n}"
                taken.add(label)
                term.label = label
                term.match_key = key
                moved += 1
        session.flush()
        session.expunge_all()
    return moved


def draft_missing_splits(session, as_of: dt.date | None = None) -> DraftResult:
    """Draft a sold split for every product that has none.

    The split is the only thing that says which targeting to push when a
    product is under-pacing, and nearly every order on the book is missing
    it. Doing that a product at a time, by hand, across a thousand orders is
    not work anybody is going to finish.

    The order's strategies decide the rows (bought and not yet serving still
    gets one, split the setup guide's way); a product whose order lists none
    is apportioned by the shares actually running. Rows stay editable. It is a first draft for a buyer to
    correct, not an answer - which is why it only ever fills a gap and never
    touches a row that already exists.
    """
    as_of = as_of or latest_delivery_date(session) or dt.date.today()
    result = DraftResult()

    # Only Insertion Orders that are still running: pacing a finished order
    # by strategy answers nothing anybody is going to act on.
    candidates = list(
        session.execute(
            select(Order.id)
            .where(
                func.lower(func.coalesce(Order.order_type, "")) == PACEABLE_ORDER_TYPE,
                Order.active.is_(True),
                or_(Order.end_date.is_(None), Order.end_date >= as_of),
                ~Order.id.in_(select(StrategyTerms.order_id).distinct()),
            )
            .order_by(Order.id)
        ).scalars()
    )
    result.orders_seen = len(candidates)

    for start in range(0, len(candidates), DRAFT_BATCH):
        batch = candidates[start : start + DRAFT_BATCH]
        orders = list(
            session.execute(
                select(Order)
                .where(Order.id.in_(batch))
                .options(selectinload(Order.line_items), selectinload(Order.client))
            ).scalars()
        )
        line_items = [
            li
            for order in orders
            for li in order.line_items
            if products.is_paced(li.product)
        ]
        if not line_items:
            result.orders_without_delivery += len(orders)
            continue

        # One pass over the batch rather than a full order view per order.
        # Built per order, the whole book took a hundred seconds and held a
        # worker for all of it; the shares are all this needs.
        series: dict[int, list[StrategySeries]] = {}
        for metric in ("impressions", "cost"):
            wanted = [
                li for li in line_items
                if (
                    "impressions"
                    if (li.pacing_type or li.order.pacing_type or "impression")
                    == "impression"
                    else "cost"
                ) == metric
            ]
            if wanted:
                series.update(strategy_series(session, wanted, metric=metric))

        for order in orders:
            added = 0
            for item in order.line_items:
                if not products.is_paced(item.product):
                    continue
                added += _draft_from_order(session, item) or _draft_item(
                    session, item, series.get(item.id, [])
                )
            if added:
                result.orders_drafted += 1
                result.strategies_added += added
            else:
                result.orders_without_delivery += 1

        # Written out and let go of between batches. Holding a thousand
        # orders and their line items in one session is how the last
        # sweeping action over the whole book took the worker down.
        session.flush()
        session.expunge_all()

    return result


def _draft_from_order(session, item: LineItem) -> int:
    """The order's strategies, split the setup guide's way, for a product
    with no rows. 0 when the order lists none."""
    import details  # details imports views

    if session.execute(
        select(func.count())
        .select_from(StrategyTerms)
        .where(StrategyTerms.line_item_id == item.id)
    ).scalar():
        return 0
    if any(
        isinstance(p, StrategyTerms) and p.line_item_id == item.id
        for p in session.new
    ):
        return 0
    money = (item.pacing_type or item.order.pacing_type or "impression") != "impression"
    plan = details.plan_split(item, money)
    return details.write_plan(session, item, plan) if plan else 0


def _draft_item(
    session, item: LineItem, running: list["StrategySeries"]
) -> int:
    """Apportion one product's sold figures by what is running under it."""
    grouped = [
        (label, series)
        for _, label, series, _ in group_by_targeting(item.product, running)
        if series.total > 0
    ]
    total_run = sum(series.total for _, series in grouped)
    if not grouped or not total_run:
        return 0

    # What this product already has. Rows added earlier in this same run are
    # not flushed yet, so the session's pending objects are counted too -
    # without that, two products on one order running the same targeting each
    # tried to write the same row.
    taken = {
        label
        for label in session.execute(
            select(StrategyTerms.label).where(StrategyTerms.line_item_id == item.id)
        ).scalars()
    }
    if taken:
        return 0
    taken |= {
        pending.label
        for pending in session.new
        if isinstance(pending, StrategyTerms) and pending.line_item_id == item.id
    }

    monthly = (
        item.monthly_impressions or item.monthly_spend or item.client_monthly_budget
    )
    total = item.total_impressions or item.total_spend or item.client_total_budget
    rate = item.goal_cpm or item.goal_cpc or item.goal_cpe

    added = 0
    for label, entry in sorted(grouped, key=lambda pair: -pair[1].total):
        # A second line with the same targeting gets its own row.
        base, n = label, 1
        while label in taken:
            n += 1
            label = f"{base} {n}"
        share = entry.total / total_run
        session.add(
            StrategyTerms(
                order_id=item.order_id,
                line_item_id=item.id,
                label=label,
                match_key=sheets.match_key(entry.label),
                monthly_target=(monthly * share) if monthly else None,
                total_target=(total * share) if total else None,
                rate=rate,
                sort_order=added,
                source="drafted from delivery",
                added_by_hand=True,
            )
        )
        taken.add(label)
        added += 1
    return added


def _draft_block(session, block: "StrategyBlock") -> int:
    """Apportion one product's sold figures by what is running under it."""
    if block.terms:
        return 0
    running = [o for o in block.observed if o.delivered > 0]
    if not running:
        return 0

    item = block.line_item
    monthly = (
        item.monthly_impressions or item.monthly_spend or item.client_monthly_budget
    )
    total = item.total_impressions or item.total_spend or item.client_total_budget
    rate = item.goal_cpm or item.goal_cpc or item.goal_cpe

    # What this product already has. Rows added earlier in this same run are
    # not flushed yet, so the session's pending objects are counted too -
    # without that, two products on one order running the same targeting each
    # tried to write the same row.
    taken = {
        label
        for label in session.execute(
            select(StrategyTerms.label).where(
                StrategyTerms.line_item_id == item.id
            )
        ).scalars()
    }
    taken |= {
        pending.label
        for pending in session.new
        if isinstance(pending, StrategyTerms) and pending.line_item_id == item.id
    }

    added = 0
    for observed in running:
        if observed.label in taken:
            continue
        session.add(
            StrategyTerms(
                order_id=item.order_id,
                line_item_id=item.id,
                label=observed.label,
                match_key=observed.match_key,
                monthly_target=(monthly * observed.share) if monthly else None,
                total_target=(total * observed.share) if total else None,
                rate=rate,
                sort_order=len(taken) + added,
                source="drafted from delivery",
                added_by_hand=True,
            )
        )
        taken.add(observed.label)
        added += 1
    return added


SA_ALERT_LABELS = {"high_cpm_overshare": "High CPM over share", "low_ecpm": "Low eCPM"}


@timing.timed("sa alerts")
def sa_alerts(db, external_ids) -> list:
    """StackAdapt alerts from the newest nightly run for these line items."""
    from models import SaAlert

    ids = [i for i in external_ids if i and not i.startswith("name:")]
    if not ids:
        return []
    newest = db.execute(select(func.max(SaAlert.run_date))).scalar()
    if newest is None:
        return []
    return list(db.execute(
        select(SaAlert)
        .where(SaAlert.run_date == newest, SaAlert.external_line_item_id.in_(ids))
        .order_by(SaAlert.external_line_item_id, SaAlert.kind, SaAlert.id)
    ).scalars())


# --- linking campaigns by their names ---------------------------------------
# Products a feed line can stand in for: a Meta campaign is what a Meta Lead
# line bought, CTV and Video both feed a CTV + Video line.
_FAMILY = {
    "MC": {"MC", "MCE"}, "MCE": {"MC", "MCE"},
    "M": {"M", "ML"}, "ML": {"M", "ML"},
    "CTV": {"CTV", "CV", "SMC"}, "V": {"V", "CV"}, "CV": {"CV", "CTV", "V"},
    "PM": {"PM"}, "AV": {"AV"}, "AD": {"AD"},
}
_ORDER_IN_NAME = re.compile(r"#\s*(\d{4,6})\b")
AUTO_LINK_DAYS = 30
_DEAD = {"cancelled", "canceled", "declined", "rejected"}


def _fits(feed_product: str | None, line_product: str | None) -> bool:
    feed = products.lookup(feed_product)
    line = products.lookup(line_product)
    if feed is None or line is None:
        return False
    return line.abbreviation in _FAMILY.get(feed.abbreviation, {feed.abbreviation})


def auto_link_campaigns(session, as_of: dt.date | None = None) -> int:
    """Link campaigns that reach no line item, by what their names say.

    A campaign named for its order ("Jennifer's Auto #54063") goes to that
    order's one paced line item of the campaign's product. A campaign with
    no order number goes to its client's one live line item of that product.
    More than one fit and it is left for a buyer. Nothing a buyer linked or
    unticked is touched. Returns the links made.
    """
    as_of = as_of or latest_delivery_date(session) or dt.date.today()
    since = as_of - dt.timedelta(days=AUTO_LINK_DAYS)
    items = [
        li for li in session.execute(
            select(LineItem).join(Order, Order.id == LineItem.order_id).where(
                or_(Order.end_date.is_(None), Order.end_date >= since)
            )
        ).scalars()
        if products.is_paced(li.product)
        and (li.status or "").strip().lower() not in _DEAD
    ]
    if not items:
        return 0
    join = _delivery_join(session, items)
    known = set(session.execute(
        select(CampaignLink.data_source, CampaignLink.campaign_id)
    ).tuples())

    campaigns: dict[tuple[str, str], dict] = {}
    for (source, campaign, order_id, li_id, name, product, client,
         first, last) in session.execute(
        select(
            DailyDelivery.data_source, DailyDelivery.campaign_id,
            DailyDelivery.external_order_id, DailyDelivery.external_line_item_id,
            func.max(DailyDelivery.campaign_name), func.max(DailyDelivery.product),
            func.max(DailyDelivery.client_name),
            func.min(DailyDelivery.date), func.max(DailyDelivery.date),
        )
        .where(DailyDelivery.date >= since)
        .where(or_(DailyDelivery.impressions > 0, DailyDelivery.cost > 0))
        .group_by(
            DailyDelivery.data_source, DailyDelivery.campaign_id,
            DailyDelivery.external_order_id, DailyDelivery.external_line_item_id,
        )
    ):
        if not source or not campaign or (source, campaign) in known:
            continue
        c = campaigns.setdefault((source, campaign), {
            "reached": False, "name": name, "product": product,
            "client": client, "first": first, "last": last,
        })
        if join.resolve(order_id, li_id, source, campaign, last) is not None:
            c["reached"] = True
        c["first"] = min(c["first"], first)
        c["last"] = max(c["last"], last)

    by_order: dict[str, list[LineItem]] = defaultdict(list)
    by_client: dict[str, list[LineItem]] = defaultdict(list)
    for li in items:
        if li.order and li.order.external_order_id:
            by_order[li.order.external_order_id.strip()].append(li)
        if li.order and li.order.client and li.order.client.name:
            by_client[li.order.client.name].append(li)

    def overlaps(li: LineItem, first: dt.date, last: dt.date) -> bool:
        start = li.start_date or li.order.start_date
        end = li.end_date or li.order.end_date
        return (start is None or start <= last) and (end is None or end >= first)

    made = 0
    for (source, campaign), c in campaigns.items():
        if c["reached"]:
            continue
        m = _ORDER_IN_NAME.search(c["name"] or "")
        pool = by_order.get(m.group(1), []) if m else by_client.get(c["client"] or "", [])
        fits = [li for li in pool
                if _fits(c["product"], li.product) and overlaps(li, c["first"], c["last"])]
        if not m and len({li.order_id for li in fits}) != 1:
            continue
        if len(fits) != 1:
            continue
        session.add(CampaignLink(
            line_item_id=fits[0].id, data_source=source, campaign_id=campaign,
            campaign_name=(c["name"] or "")[:400] or None, linked_by="auto (name)",
        ))
        made += 1
    session.flush()
    return made
