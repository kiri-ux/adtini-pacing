"""Laura's monthly impressions report ("HAZ" pull), built from the app's data.

Today it is an RZ dashboard download and an hour of Excel steps (Confluence
"How to Pull Monthly Impressions from Orders Data"). The same answer is
already here: every order's monthly goal and what it served that month.

One row per partner + client + buyer + kind (impressions or spend), the
grain of Laura's MASTER tab, then one tab per account director (trainer).

- Pacing = 100% - monthly serve / monthly goal, like her sheet: positive is
  under, negative is over.
- "Launched mid-month" / "Ended mid-month" notes go on rows 10%+ off whose
  flight started after the 5th or ended before the last 5 days.
- AE is the RZ salesperson on the order. Blank where the order has none.
"""
from __future__ import annotations

import calendar
import csv
import datetime as dt
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

TRAINERS = Path(__file__).parent / "data" / "partner_trainers.csv"

HEADERS = [
    "Partner", "Client", "Trainer", "Buyer", "AE", "RZ Order ID",
    "adtini Order ID", "Start Date",
    "End Date", "Total Goal", "Monthly Goal", "Monthly Serve", "Pacing", "Notes",
]
NAVY = "FF123A63"
PURPLE = PatternFill("solid", fgColor="FFD9D2E9")
# Pacing ink, from Laura's Nov file: the % off sets the color, either way.
#   black  under by < 10% or over by < 50%
#   blue   under 10-60%   or over 50-75%
#   red    under > 60%    or over > 75%
#   purple mid-month launch/end (under-pacing only)
FLAG_INK = {"mid": "FF9900FF", "off": "FF4285F4", "far": "FFEA4335"}
# Off pace for the month: 10%+ behind or 50%+ ahead (kiri 12/17). Red when
# the line is also off pace overall (start to date), blue when it isn't.
UNDER_AT, OVER_AT = 0.10, -0.50
HEAD = Font(bold=True, color="FFFFFFFF", size=10)
HEAD_FILL = PatternFill("solid", fgColor=NAVY)
COUNT = "#,##0"
MONEY = "$#,##0.00"
PCT = "0.00%"
DATE = "m/d/yyyy"


def _key(name: str | None) -> str:
    return " ".join((name or "").lower().split())


@lru_cache(maxsize=1)
def _trainers() -> dict[str, str]:
    if not TRAINERS.exists():
        return {}
    with TRAINERS.open(newline="") as fh:
        return {_key(r["partner"]): r["trainer"].strip() for r in csv.DictReader(fh)
                if r.get("partner") and r.get("trainer")}


def trainer_for(partner: str | None) -> str | None:
    found = _trainers().get(_key(partner))
    return None if not found or found.upper() == "N/A" else found


def month_bounds(month: dt.date) -> tuple[dt.date, dt.date]:
    first = month.replace(day=1)
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def last_month(today: dt.date | None = None) -> dt.date:
    today = today or dt.date.today()
    return (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1)


@dataclass
class ReportRow:
    partner: str
    client: str
    buyer: str
    is_money: bool
    trainer: str | None = None
    aes: set[str] = field(default_factory=set)
    # Filled only for orders migrated to adtini: (RZ order id, adtini order).
    migrated: set[tuple[str, str]] = field(default_factory=set)
    start: dt.date | None = None
    end: dt.date | None = None
    total_goal: float = 0.0
    monthly_goal: float = 0.0
    # The monthly goal spread over the days the flight runs in the month:
    # page only, for a look (kiri 12/15); the report keeps the full goal.
    prorated_goal: float = 0.0
    monthly_serve: float = 0.0
    # Month to date: what should have served by now (1st through the latest
    # full day), and pacing reads against that instead of the whole month.
    on_pace: float = 0.0
    mtd: bool = False
    note: str | None = None
    # PPC, PMax, LinkedIn, YouTube: the paid media buyer's own row (kiri 12/15).
    paid_media: bool = False
    # Every RZ order on the row, and its products in order (page pills).
    orders: set[str] = field(default_factory=set)
    products: list[str] = field(default_factory=list)
    lines: int = 0
    # The lines' whole flights to date: what served vs what should have.
    flight_served: float = 0.0
    flight_on_pace: float = 0.0

    @property
    def ae(self) -> str | None:
        return ", ".join(sorted(self.aes)) or None

    @property
    def rz_ids(self) -> str | None:
        return ", ".join(sorted(self.orders | {rz for rz, _ in self.migrated})) or None

    @property
    def adtini_ids(self) -> str | None:
        return ", ".join(sorted({a for _, a in self.migrated})) or None

    @property
    def pacing(self) -> float | None:
        goal = self.on_pace if self.mtd else self.monthly_goal
        if not goal:
            return None
        return 1 - self.monthly_serve / goal

    @property
    def flag(self) -> str:
        """mid | off | far | '' : the pacing color (purple, blue, red, black)."""
        p = self.pacing
        if p is None:
            return ""
        if self.note and p >= UNDER_AT:
            return "mid"
        if p > UNDER_AT or p < OVER_AT:
            return "off" if self.on_track_overall else "far"
        return ""

    @property
    def overall_pacing(self) -> float | None:
        """Start-to-date pacing, positive behind: (should - served) / should."""
        if not self.flight_on_pace:
            return None
        return (self.flight_on_pace - self.flight_served) / self.flight_on_pace

    @property
    def on_track_overall(self) -> bool:
        p = self.overall_pacing
        return p is None or OVER_AT <= p <= UNDER_AT


def _first_name(name: str | None) -> str:
    return (name or "").split(" ")[0] if name else ""


def is_report_order(order) -> bool:
    """Insertion Orders, plus orders RZ still types "Request for Proposal"
    after they went live (status IO ...). Laura's file has those: Redding Kia
    55012, Park at Sorrento 56343, Novel Dental 54141 (kiri 12/21)."""
    from orderbook import PACEABLE_ORDER_TYPE

    kind = (order.order_type or "").strip().lower()
    if kind == PACEABLE_ORDER_TYPE:
        return True
    status = (order.status or "").strip().lower()
    return (kind.startswith("request for proposal") or kind == "rfp") and status.startswith("io ")


def _overlaps(start, end, first: dt.date, last: dt.date) -> bool:
    return not (end and end < first) and not (start and start > last)


def _order_in_month(order, first: dt.date, last: dt.date) -> bool:
    """The order's dates or any line's touch the month. A renewal can move the
    order's dates past a line that ran this month (Monday Motorbikes 57224:
    order now 12/14, line 140071 ran 11/10 on, 185,672 in Nov)."""
    if _overlaps(order.start_date, order.end_date, first, last):
        return True
    return any(_overlaps(li.start_date or order.start_date, li.end_date or order.end_date,
                         first, last) for li in order.line_items)


def report_orders(session, first: dt.date, last: dt.date) -> list:
    """Active report orders whose dates, or any line's, touch the month."""
    from sqlalchemy import exists, or_, select
    from sqlalchemy.orm import selectinload

    from models import Client, LineItem, Order

    line_in_month = exists().where(
        LineItem.order_id == Order.id,
        (LineItem.end_date.is_(None)) | (LineItem.end_date >= first),
        (LineItem.start_date.is_(None)) | (LineItem.start_date <= last),
    )
    order_in_month = (((Order.end_date.is_(None)) | (Order.end_date >= first))
                      & ((Order.start_date.is_(None)) | (Order.start_date <= last)))
    orders = session.execute(
        select(Order).join(Client, Client.id == Order.client_id)
        .where(Order.active.is_(True))
        .where(or_(order_in_month, line_in_month))
        .options(selectinload(Order.line_items), selectinload(Order.client))
    ).scalars()
    return [o for o in orders if is_report_order(o) and _order_in_month(o, first, last)]


def report(session, month: dt.date) -> list[ReportRow]:
    """The month's rows, worked out line by line as of the month's last day
    (or the latest served day, mid-month). Line by line, not from the
    overview's order totals, because an order with impression and spend
    lines totals only one kind and the report needs both."""
    import products
    import team as team_sheet
    import views
    from pacing.engine import compute_row

    first, last = month_bounds(month)
    latest = views.latest_delivery_date(session)
    as_of = min(last, latest) if latest else last

    orders = report_orders(session, first, last)
    items = [li for o in orders for li in o.line_items if products.is_paced(li.product)]
    totals, spilled = views._totals_by_line_item(session, items, as_of)
    daily = views._daily_by_line_item(session, spilled) if spilled else {}
    known = tuple(sorted(b for b in {o.buyer for o in orders} if b))
    migrated = adtini_ids_by_rz(session)

    found = []
    for order in orders:
        if is_test_client(order.client.name, order.client.market):
            continue
        team = team_sheet.team_for(order.client.market, order.buyer, known)
        for li in order.line_items:
            cancelled = is_cancelled(li.status)
            if not products.is_paced(li.product) or (
                    not cancelled and not counts_for_month(li.status)):
                continue
            row = compute_row(rz_dated(li), order, daily.get(li.id, []), as_of,
                              totals=totals.get(li.id))
            if li.id in daily:
                # Delivery outside the flight: count every day of the month
                # it ran, like Laura's file (Gary's Termite served 164k in
                # Nov after its 11/2 end date).
                row.month_serve_override = _month_days(row, daily[li.id], first, as_of)
            # Cancelled lines count in a month they ran in (kiri 12/16).
            if cancelled and not _calendar(row, "month_to_date"):
                continue
            found.append((order, team, row, is_paid_media(li.product), li.product))
    rows = build(found, month, migrated, mtd=as_of < last)
    shown = {
        line.line_item_id: (_key(order.client.market or ""), _key(order.client.name), paid,
                            line.is_money)
        for order, _, line, paid, *_ in found if _in_month(line, first, last)
    }
    add_unmatched_serve(session, rows, orders, items, first, as_of, shown)
    rows.sort(key=_worst_first)
    return rows


def add_unmatched_serve(session, rows, orders, items, first: dt.date, as_of: dt.date,
                        shown: dict | None = None) -> None:
    """Credit the month's delivery to the client RZ files it under.

    - Delivery no shown line claims (old line id, no order id, Meta with no
      line id, a line the report leaves out) goes to its client's impression
      row (kiri 12/14 vs Laura's Nov file: Lowden 0 vs 33,541).
    - Delivery a shown line claims but filed under another report client
      moves to that client (Colonial Cup Inside / Outside share order 55945).
    - Test campaigns (campaign or order name test_) never count, even under
      a real client name (Visit Virginia's Blue Ridge SA test, kiri 12/15).
    - AdLib and SA running at once during migration both count.
    """
    from sqlalchemy import func, or_, select

    import views
    from models import DailyDelivery
    from pacing.calendar import month_through

    if not rows or not orders:
        return
    shown = shown or {}
    join = views._delivery_join(session, items)
    # A real order beats an adopted copy that shares its id.
    by_order = {o.external_order_id: o for o in sorted(orders, key=lambda o: o.status != "Unmatched")
                if o.external_order_id}
    by_name = {_key(o.client.name): o for o in orders}
    names = sorted({o.client.name for o in orders if o.client.name})
    through = month_through(as_of)
    stmt = (
        select(
            DailyDelivery.external_order_id, DailyDelivery.external_line_item_id,
            DailyDelivery.data_source, DailyDelivery.campaign_id,
            DailyDelivery.client_name, DailyDelivery.campaign_name,
            DailyDelivery.order_level_name, func.sum(DailyDelivery.impressions),
            func.sum(DailyDelivery.cost),
        )
        .where(DailyDelivery.date >= first, DailyDelivery.date <= through)
        .where(or_(DailyDelivery.external_order_id.in_(list(by_order)),
                   DailyDelivery.client_name.in_(names)))
        .group_by(DailyDelivery.external_order_id, DailyDelivery.external_line_item_id,
                  DailyDelivery.data_source, DailyDelivery.campaign_id,
                  DailyDelivery.client_name, DailyDelivery.campaign_name,
                  DailyDelivery.order_level_name)
    )
    best: dict[tuple, ReportRow] = {}
    for row in rows:
        if row.is_money:
            continue
        key = (_key(row.partner), _key(row.client), row.paid_media)
        if key not in best or row.monthly_goal > best[key].monthly_goal:
            best[key] = row
    # PPC spend no shown line claims (a renewal whose RZ campaign still
    # carries the old line id: PR by the Book "#51956 PPC - 123362", line
    # now 129839) goes to the client's PPC row, like Laura's SPEND tab.
    import products as _products

    ppc_rows: dict[tuple, ReportRow] = {}
    for row in rows:
        if row.is_money and any(_products.abbreviation(p).upper() == "PPC" for p in row.products):
            key = (_key(row.partner), _key(row.client))
            if key not in ppc_rows or row.monthly_goal > ppc_rows[key].monthly_goal:
                ppc_rows[key] = row
    ppc_extra: dict[tuple, float] = {}
    extra: dict[tuple, float] = {}

    def add(key, imps):
        extra[key] = extra.get(key, 0.0) + imps

    for (order_id, line_id, source, campaign, client_name, campaign_name, order_name,
         imps, cost) in session.execute(stmt):
        src = (source or "").lower()
        if (src.startswith("google ads") and "youtube" not in src
                and "performance max" not in src and cost):
            if not (join and (source, campaign) in join.shared):
                target = join.resolve(order_id, line_id, source, campaign) if join else None
                order = by_name.get(_key(client_name)) or by_order.get(order_id)
                test = any((n or "").strip().lower().startswith("test_")
                           for n in (campaign_name, order_name))
                if target not in shown and order is not None and not test:
                    k = (_key(order.client.market or ""), _key(order.client.name))
                    ppc_extra[k] = ppc_extra.get(k, 0.0) + float(cost)
        if not imps:
            continue
        test = any((n or "").strip().lower().startswith("test_")
                   for n in (campaign_name, order_name))
        src = (source or "").lower()
        youtube = "youtube" in src
        if join and (source, campaign) in join.shared:
            continue
        target = join.resolve(order_id, line_id, source, campaign) if join else None
        named = by_name.get(_key(client_name))
        if target is not None and target in shown:
            market, client, paid, money = shown[target]
            if money:
                continue
            if test:
                add((market, client, paid), -float(imps))
            elif (named is not None and _key(named.client.name) != client
                  and client not in _key(campaign_name)):
                # The campaign's own name wins over the feed's client field:
                # StackAdapt has one advertiser per domain, so Stay Your Way
                # Greater Wichita's SA campaigns came in under McPherson's
                # client name and 15.6k moved to the wrong client (12/18).
                # Only to a client with a row this month: a twin order with
                # no lines in the month (Chappellet vs Chappellete, 12/16)
                # would swallow the serve.
                dest = (_key(named.client.market or ""), _key(named.client.name), paid)
                if dest in best:
                    add((market, client, paid), -float(imps))
                    add(dest, float(imps))
            continue
        if test or (src.startswith("google ads") and not youtube):
            continue
        # The client's own name first: one RZ order can carry two clients.
        # A name with no row this month (an adopted copy, "LMSD - Save More
        # San Diego") falls back to the order's client: 24,814 in Nov on
        # Save More's ended line 135965 went to no row (12/21).
        keys = [(_key(o.client.market or ""), _key(o.client.name), youtube)
                for o in (named, by_order.get(order_id)) if o is not None]
        if keys:
            add(next((k for k in keys if k in best), keys[0]), float(imps))
    for key, cost in ppc_extra.items():
        row = ppc_rows.get(key)
        if row is not None:
            row.monthly_serve += cost
    if not extra:
        return
    for key, imps in extra.items():
        row = best.get(key)
        if row is not None:
            row.monthly_serve = max(row.monthly_serve + imps, 0.0)


_TEST = ("test_", "dummy")


def is_test_client(name: str | None, partner: str | None = None) -> bool:
    """Beta/test and dummy clients (test_Forrest Design Group_beta-2026...)."""
    for text in (name, partner):
        low = (text or "").strip().lower()
        if low.startswith(_TEST) or "dummy" in low or low.startswith("f1_child"):
            return True
    return False


def is_cancelled(item_status: str | None) -> bool:
    """Cancelled, but not "IO Live: Pending Cancellation", which is still
    live and on Laura's report (Discount Dock 60k/mo, 12/18)."""
    status = (item_status or "").strip().lower()
    return "cancel" in status and "pending cancel" not in status


def counts_for_month(item_status: str | None) -> bool:
    """Laura's steps blank the monthly goal of cancelled lines and lines that
    never launched (pending approval / launch); RFP lines were never sold."""
    status = (item_status or "").strip().lower()
    return not (
        is_cancelled(status) or status.startswith("rfp")
        or "pending approval" in status or "pending launch" in status
    )


def adtini_ids_by_rz(session) -> dict[str, str]:
    """RZ order id -> adtini order, for orders migrated to adtini (the
    adtini poller's orders that carry a legacy RZ id)."""
    from sqlalchemy import select

    from models import AdtiniOrder

    out: dict[str, str] = {}
    for adtini, legacy in session.execute(
        select(AdtiniOrder.adtini_order, AdtiniOrder.legacy_id)
        .where(AdtiniOrder.legacy_id.isnot(None))
    ):
        legacy = (legacy or "").strip()
        if legacy:
            out[legacy] = adtini
    return out


def is_paid_media(product: str | None) -> bool:
    import products
    from team import PAID_MEDIA_CODES

    return products.abbreviation(product).upper() in PAID_MEDIA_CODES


def _in_month(line, first: dt.date, last: dt.date) -> bool:
    if line.start_date and line.start_date > last:
        return False
    if line.end_date and line.end_date < first:
        return False
    return bool(line.month_goal)


class _RzDated:
    """A line item read with RZ's own start date (see LineItem.rz_start_date),
    without touching the stored row."""

    def __init__(self, item):
        self._item = item
        self.start_date = item.rz_start_date

    def __getattr__(self, name):
        return getattr(self._item, name)


def rz_dated(item):
    """The line as RZ dates it, when the sync moved its start later."""
    rz = getattr(item, "rz_start_date", None)
    if rz and item.start_date and rz < item.start_date:
        return _RzDated(item)
    return item


def _worst_first(r):
    return (r.pacing is None, -(r.pacing or 0), r.partner, r.client)


def _month_days(row, days, first: dt.date, as_of: dt.date) -> float:
    from pacing.calendar import month_through
    from pacing.engine import PACING_EVENT, _primary_attr

    attr = _primary_attr(row.pacing_type)
    gross = row.client_cost_ratio if row.pacing_type == PACING_EVENT else 1.0
    through = month_through(as_of)
    return sum((getattr(p, attr) or 0) for p in days if first <= p.date <= through) * gross


def _calendar(line, attr: str) -> float:
    if attr == "month_to_date" and getattr(line, "month_serve_override", None) is not None:
        return line.month_serve_override
    if getattr(line, "single_month", False):
        return getattr(line, "calendar_" + attr, 0) or 0
    return getattr(line, attr, 0) or 0


def build(found, month: dt.date, migrated: dict[str, str] | None = None,
          mtd: bool = False) -> list[ReportRow]:
    """Group (order, team, line pacing row) into the report's rows."""
    first, last = month_bounds(month)
    grouped: dict[tuple, ReportRow] = {}
    for entry in found:
        order, team, line = entry[:3]
        paid = bool(entry[3]) if len(entry) > 3 else False
        product = entry[4] if len(entry) > 4 else None
        if not _in_month(line, first, last):
            continue
        partner = order.client.market or ""
        buyer = (team.buyer.short if team and team.buyer and team.buyer.short
                 else _first_name(order.buyer))
        if paid and team and team.paid_media:
            buyer = team.paid_media.short or _first_name(team.paid_media.name)
        key = (_key(partner), _key(order.client.name), _key(buyer), line.is_money, paid)
        row = grouped.get(key)
        if row is None:
            row = grouped[key] = ReportRow(
                partner=partner, client=order.client.name, buyer=buyer,
                is_money=line.is_money, trainer=trainer_for(partner), mtd=mtd,
                paid_media=paid,
            )
        rz_id = order.external_order_id or ""
        if rz_id:
            row.orders.add(rz_id)
        row.lines += 1
        if product and product not in row.products:
            row.products.append(product)
        if migrated and rz_id in migrated:
            row.migrated.add((rz_id, migrated[rz_id]))
        if getattr(order, "ae", None):
            row.aes.update(a.strip() for a in order.ae.split(",") if a.strip())
        if line.start_date and (row.start is None or line.start_date < row.start):
            row.start = line.start_date
        if line.end_date and (row.end is None or line.end_date > row.end):
            row.end = line.end_date
        row.total_goal += line.total_target or 0
        # The line's full monthly goal, never prorated (kiri 12/15, Laura's
        # report): mid-month starts/ends get the mid-month note instead.
        row.monthly_goal += line.monthly_target or line.month_goal or 0
        row.prorated_goal += line.by_days_goal or 0
        # The calendar month only: a one-month flight that runs Oct 6 - Nov 3
        # serves its October days in October's report, not November's.
        row.monthly_serve += _calendar(line, "month_to_date")
        row.on_pace += _calendar(line, "month_on_pace")
        row.flight_served += line.to_date or 0
        row.flight_on_pace += line.on_pace or 0

    out = list(grouped.values())
    for row in out:
        if row.pacing is None or row.pacing < 0.10:
            continue
        if row.start and row.start > first.replace(day=5):
            row.note = "Launched mid-month"
        elif row.end and row.end < last - dt.timedelta(days=5):
            row.note = "Ended mid-month"
    # Laura's order: worst under-pacing first.
    out.sort(key=_worst_first)
    return out


def why_missing(session, month: dt.date, q: str, limit: int = 40) -> list[dict]:
    """Every line on orders whose client name holds q, and whether this
    month's report keeps it (and if not, the first filter that drops it)."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    import products
    import views
    from models import Client, Order
    from pacing.engine import compute_row

    first, last = month_bounds(month)
    latest = views.latest_delivery_date(session)
    as_of = min(last, latest) if latest else last
    orders = session.execute(
        select(Order).join(Client, Client.id == Order.client_id)
        .where(Client.name.ilike(f"%{q}%"))
        .options(selectinload(Order.line_items), selectinload(Order.client))
    ).scalars().all()[:limit]
    out = []
    for o in orders:
        for li in o.line_items:
            why = path = None
            if not o.active:
                why = "order not active"
            elif not is_report_order(o):
                why = f"order type {o.order_type!r}, status {o.status!r}"
            elif not _order_in_month(o, first, last):
                why = "order and line dates outside month"
            elif is_test_client(o.client.name, o.client.market):
                why = "test client"
            elif not products.is_paced(li.product):
                why = f"product not paced {li.product!r}"
            elif not counts_for_month(li.status):
                why = f"line status {li.status!r}"
            row = None
            if why is None:
                try:
                    tot, spilled = views._totals_by_line_item(session, [li], as_of)
                    days = (views._daily_by_line_item(session, spilled).get(li.id, [])
                            if spilled else [])
                    row = compute_row(rz_dated(li), o, days, as_of, totals=tot.get(li.id))
                    path = (f"spilled, {len(days)} days, first {days[0].date if days else None}"
                            if spilled else ("totals" if li.id in tot else "no delivery"))
                except Exception as exc:  # noqa: BLE001
                    why = f"pacing error {exc}"
            if why is None and not _in_month(row, first, last):
                why = (f"line not in month (start {row.start_date}, end {row.end_date}, "
                       f"month goal {row.month_goal})")
            served = {}
            if li.external_id:
                from sqlalchemy import func as _f

                from models import DailyDelivery as _D
                for oid, src, n in session.execute(
                    select(_D.external_order_id, _D.data_source, _f.sum(_D.impressions))
                    .where(_D.external_line_item_id == li.external_id)
                    .where(_D.date >= first, _D.date <= last)
                    .group_by(_D.external_order_id, _D.data_source)
                ):
                    served[f"{oid or '-'}/{src}"] = round(n or 0)
            month_serve = None
            if row is not None:
                month_serve = round(_calendar(row, "month_to_date"))
            out.append({
                "served_in_month": served, "report_serve": month_serve, "path": path,
                "engine": None if row is None else {
                    "start": str(row.start_date), "end": str(row.end_date),
                    "month_goal": row.month_goal, "single": row.single_month,
                    "type": row.pacing_type, "to_date": row.to_date},
                "client": o.client.name, "order": o.external_order_id, "order_status": o.status,
                "order_type": o.order_type, "line": li.external_id, "product": li.product,
                "line_status": li.status, "start": str(li.start_date), "end": str(li.end_date),
                "monthly": li.monthly_impressions, "total": li.total_impressions,
                "dropped": why or "",
            })
    return out


def why_batch(session, month: dt.date, q: str) -> list[dict]:
    """Like why_missing, but each line's delivery is worked out in the same
    batch as the whole report (every paced line on every report order), since
    the join matches campaigns differently with more lines in view."""
    import products
    import views
    from pacing.engine import compute_row

    first, last = month_bounds(month)
    latest = views.latest_delivery_date(session)
    as_of = min(last, latest) if latest else last
    orders = report_orders(session, first, last)
    items = [li for o in orders for li in o.line_items if products.is_paced(li.product)]
    totals, spilled = views._totals_by_line_item(session, items, as_of)
    spilled_ids = {li.id for li in spilled}
    daily = views._daily_by_line_item(session, spilled) if spilled else {}
    ql = q.lower()
    out = []
    for o in orders:
        if ql not in (o.client.name or "").lower():
            continue
        for li in o.line_items:
            if not products.is_paced(li.product):
                continue
            row = compute_row(rz_dated(li), o, daily.get(li.id, []), as_of,
                              totals=totals.get(li.id))
            days = daily.get(li.id, [])
            out.append({
                "line": li.external_id, "order": o.external_order_id, "id": li.id,
                "status": li.status, "in_month": _in_month(row, first, last),
                "path": ("spilled" if li.id in spilled_ids
                         else "totals" if li.id in totals else "no delivery"),
                "days": len(days), "day_imps": round(sum(d.impressions for d in days)),
                "report_serve": round(_calendar(row, "month_to_date")),
            })
    return out


def row_key(row: ReportRow) -> str:
    """Stable id of a report row within a month, for typed notes."""
    return "|".join([row.partner or "", row.client or "", row.buyer or "",
                     "pmb" if row.paid_media else "", "$" if row.is_money else ""])


def load_notes(session, month: dt.date) -> dict[str, str]:
    from models import MonthlyNote
    return {n.row_key: n.body for n in session.query(MonthlyNote).filter_by(month=month)}


def save_note(session, month: dt.date, key: str, body: str) -> None:
    from models import MonthlyNote
    hit = session.get(MonthlyNote, (month, key))
    body = (body or "").strip()
    if not body:
        if hit is not None:
            session.delete(hit)
        return
    hit = hit or MonthlyNote(month=month, row_key=key)
    hit.body, hit.updated_at = body, dt.datetime.utcnow()
    session.add(hit)


def _notes_text(row: ReportRow, notes: dict[str, str] | None) -> str | None:
    typed = (notes or {}).get(row_key(row))
    return "; ".join(x for x in (row.note, typed) if x) or None


def _sheet(ws, rows: list[ReportRow], notes: dict[str, str] | None = None) -> None:
    ws.append(HEADERS)
    for cell in ws[1]:
        cell.font, cell.fill = HEAD, HEAD_FILL
    for row in rows:
        ws.append([
            row.partner, row.client, row.trainer, row.buyer, row.ae,
            row.rz_ids, row.adtini_ids, row.start,
            row.end, row.total_goal, row.monthly_goal, row.monthly_serve,
            row.pacing, _notes_text(row, notes),
        ])
        n = ws.max_row
        fmt = MONEY if row.is_money else COUNT
        for col in (10, 11, 12):
            ws.cell(n, col).number_format = fmt
        for col in (8, 9):
            ws.cell(n, col).number_format = DATE
        ws.cell(n, 13).number_format = PCT
        if row.flag:
            ws.cell(n, 13).font = Font(color=FLAG_INK[row.flag], bold=True)
    widths = [28, 34, 16, 12, 22, 12, 14, 11, 11, 13, 13, 13, 9, 40]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def workbook(rows: list[ReportRow], notes: dict[str, str] | None = None) -> Workbook:
    book = Workbook()
    master = book.active
    master.title = "MASTER"
    _sheet(master, rows, notes)
    trainers = sorted({r.trainer for r in rows if r.trainer})
    for trainer in trainers:
        _sheet(book.create_sheet(trainer[:31]), [r for r in rows if r.trainer == trainer], notes)
    missing = [r for r in rows if not r.trainer]
    if missing:
        _sheet(book.create_sheet("No Trainer"), missing, notes)
    return book


def zero_serve_debug(session, month: dt.date, limit: int = 60) -> dict:
    """Paced lines with a monthly goal but no serve that month, and what the
    delivery table holds for their order: to find why serve is missing."""
    from sqlalchemy import func, select

    import products
    from models import DailyDelivery, LineItem, Order

    first, last = month_bounds(month)
    items = session.execute(
        select(LineItem, Order).join(Order, Order.id == LineItem.order_id)
        .where(Order.active.is_(True))
        .where((LineItem.end_date.is_(None)) | (LineItem.end_date >= first))
        .where((LineItem.start_date.is_(None)) | (LineItem.start_date <= last))
    ).all()
    out = []
    for li, order in items:
        if not products.is_paced(li.product) or not (li.monthly_impressions or 0):
            continue
        in_month = session.execute(
            select(func.count(), func.sum(DailyDelivery.impressions))
            .where(DailyDelivery.external_order_id == order.external_order_id)
            .where(DailyDelivery.date >= first, DailyDelivery.date <= last)
        ).one()
        if in_month[0]:
            continue
        ever = session.execute(
            select(func.count(), func.min(DailyDelivery.date), func.max(DailyDelivery.date))
            .where(DailyDelivery.external_order_id == order.external_order_id)
        ).one()
        by_client = session.execute(
            select(func.count(), func.max(DailyDelivery.date),
                   func.min(DailyDelivery.external_order_id))
            .where(DailyDelivery.client_name == order.client.name)
            .where(DailyDelivery.date >= first, DailyDelivery.date <= last)
        ).one()
        out.append({
            "client": order.client.name, "partner": order.client.market,
            "order": order.external_order_id, "line": li.external_id,
            "product": li.product, "status": order.status, "item_status": li.status,
            "start": str(li.start_date), "end": str(li.end_date),
            "order_rows_ever": ever[0], "order_first": str(ever[1]), "order_last": str(ever[2]),
            "client_rows_in_month": by_client[0], "client_last": str(by_client[1]),
            "client_other_order": by_client[2],
        })
        if len(out) >= limit:
            break
    latest = session.execute(select(func.max(DailyDelivery.date), func.min(DailyDelivery.date))).one()
    return {"latest": str(latest[0]), "earliest": str(latest[1]), "count": len(out), "lines": out}


# --------------------------------------------------------------------------
# Stored copies: built by the nightly sweep, read by the page at once.
# --------------------------------------------------------------------------
def rows_to_json(rows: list[ReportRow]) -> str:
    import json
    from dataclasses import asdict

    out = []
    for row in rows:
        d = asdict(row)
        d["aes"] = sorted(row.aes)
        d["migrated"] = sorted(list(p) for p in row.migrated)
        d["orders"] = sorted(row.orders)
        d["start"] = row.start.isoformat() if row.start else None
        d["end"] = row.end.isoformat() if row.end else None
        out.append(d)
    return json.dumps(out)


def rows_from_json(text: str) -> list[ReportRow]:
    import json
    from dataclasses import fields

    names = {f.name for f in fields(ReportRow)}
    out = []
    for d in json.loads(text):
        d = {k: v for k, v in d.items() if k in names}
        d["aes"] = set(d.get("aes") or [])
        d["migrated"] = {tuple(p) for p in d.get("migrated") or []}
        d["orders"] = set(d.get("orders") or [])
        for k in ("start", "end"):
            d[k] = dt.date.fromisoformat(d[k]) if d.get(k) else None
        out.append(ReportRow(**d))
    return out


def data_stamp(session) -> str:
    from sqlalchemy import func

    from models import IngestedFile
    return str(session.query(func.max(IngestedFile.ingested_at)).scalar() or "")


# Nov 2026 stays open: it's only for lining the data up with Laura's file
# so Dec is right (kiri 12/16).
FIRST_LOCKED = dt.date(2026, 12, 1)
FREEZE_DAY = 2  # last month locks once this day of the new month is built


def load_stored(session, month: dt.date):
    """(data_stamp, build, rows, frozen) as last stored for the month, else None."""
    from models import MonthlyReport

    hit = session.get(MonthlyReport, month)
    if hit is None:
        return None
    try:
        # A month before FIRST_LOCKED never stays locked: Nov 2026 was frozen
        # by a sweep before that rule, which kept its old rows (all blue).
        frozen = bool(hit.frozen) and month >= FIRST_LOCKED
        return hit.data_stamp, hit.build, rows_from_json(hit.rows), frozen
    except Exception:  # an older shape: rebuild instead of breaking the page
        return None


def store(session, month: dt.date, rows: list[ReportRow], stamp: str, build: str,
          freeze: bool = False) -> None:
    from models import MonthlyReport

    hit = session.get(MonthlyReport, month) or MonthlyReport(month=month)
    if hit.frozen and month >= FIRST_LOCKED:
        return  # a closed month never changes
    hit.frozen = freeze
    hit.data_stamp, hit.build = stamp, build or ""
    hit.built_at = dt.datetime.utcnow()
    hit.rows = rows_to_json(rows)
    session.add(hit)


def prebuild(session_scope, build: str, log=None, today: dt.date | None = None) -> list[dt.date]:
    """Build and store last month and this month to date (the nightly sweep)."""
    today = today or dt.date.today()
    done = []
    previous = last_month(today)
    for month in (previous, today.replace(day=1)):
        with session_scope() as session:
            stored = load_stored(session, month)
            if stored is not None and stored[3]:
                continue  # locked
            stamp = data_stamp(session)
            rows = report(session, month)
            freeze = (month == previous and today.day >= FREEZE_DAY
                      and month >= FIRST_LOCKED)
            store(session, month, rows, stamp, build, freeze=freeze)
        done.append(month)
        if log:
            log.info("monthly report: %s stored (%d rows)%s", month, len(rows),
                     " and locked" if freeze else "")
    return done
