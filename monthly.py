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
    monthly_serve: float = 0.0
    # Month to date: what should have served by now (1st through the latest
    # full day), and pacing reads against that instead of the whole month.
    on_pace: float = 0.0
    mtd: bool = False
    note: str | None = None
    # PPC, PMax, LinkedIn, YouTube: the paid media buyer's own row (kiri 12/15).
    paid_media: bool = False

    @property
    def ae(self) -> str | None:
        return ", ".join(sorted(self.aes)) or None

    @property
    def rz_ids(self) -> str | None:
        return ", ".join(sorted({rz for rz, _ in self.migrated})) or None

    @property
    def adtini_ids(self) -> str | None:
        return ", ".join(sorted({a for _, a in self.migrated})) or None

    @property
    def pacing(self) -> float | None:
        goal = self.on_pace if self.mtd else self.monthly_goal
        if not goal:
            return None
        return 1 - self.monthly_serve / goal


def _first_name(name: str | None) -> str:
    return (name or "").split(" ")[0] if name else ""


def report(session, month: dt.date) -> list[ReportRow]:
    """The month's rows, worked out line by line as of the month's last day
    (or the latest served day, mid-month). Line by line, not from the
    overview's order totals, because an order with impression and spend
    lines totals only one kind and the report needs both."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    import products
    import team as team_sheet
    import views
    from models import Client, Order
    from orderbook import PACEABLE_ORDER_TYPE
    from pacing.engine import compute_row

    first, last = month_bounds(month)
    latest = views.latest_delivery_date(session)
    as_of = min(last, latest) if latest else last

    orders = list(session.execute(
        select(Order).join(Client, Client.id == Order.client_id)
        .where(Order.active.is_(True))
        .where((Order.end_date.is_(None)) | (Order.end_date >= first))
        .where((Order.start_date.is_(None)) | (Order.start_date <= last))
        .options(selectinload(Order.line_items), selectinload(Order.client))
    ).scalars())
    orders = [o for o in orders
              if (o.order_type or "").strip().lower() == PACEABLE_ORDER_TYPE]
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
            if not products.is_paced(li.product) or not counts_for_month(li.status):
                continue
            row = compute_row(li, order, daily.get(li.id, []), as_of, totals=totals.get(li.id))
            found.append((order, team, row, is_paid_media(li.product)))
    rows = build(found, month, migrated, mtd=as_of < last)
    counted = {line.line_item_id for _, _, line, _ in found if _in_month(line, first, last)}
    add_unmatched_serve(session, rows, orders, items, first, as_of, counted)
    rows.sort(key=_worst_first)
    return rows


def add_unmatched_serve(session, rows, orders, items, first: dt.date, as_of: dt.date,
                        counted: set | None = None) -> None:
    """Credit the month's delivery that no line claims to its client's
    impression row. Delivery filed under an old line id, with no order id,
    or with no line id at all (Meta) otherwise reads as 0 (kiri 12/14 vs
    Laura's Nov file: Lowden 0 vs 33,541), or claimed by a line the report
    leaves out, reads as 0."""
    from sqlalchemy import func, or_, select

    import products
    import views
    from models import DailyDelivery
    from pacing.calendar import month_through

    if not rows or not orders:
        return
    join = views._delivery_join(session, items)
    # A line the report shows already took its serve from its own source.
    # The same line id again under another source is a second report of
    # the same ads (Social Mirror on SA: Nova and StackAdapt both count the
    # tag; Visit Virginia's Blue Ridge 647,056 + 284,709), not more serve.
    # Social Mirror only: a migrating Display line serving on AdLib and SA is
    # two buys, both real (San Bernardino Teachers lost 460K when this
    # covered every product).
    shown_ids = {li.external_id for li in items
                 if li.external_id and (counted is None or li.id in counted)
                 and products.abbreviation(li.product).upper() in ("SM", "SMC")}
    by_order = {o.external_order_id: o for o in orders if o.external_order_id}
    by_name = {_key(o.client.name): o for o in orders}
    names = sorted({o.client.name for o in orders if o.client.name})
    through = month_through(as_of)
    stmt = (
        select(
            DailyDelivery.external_order_id, DailyDelivery.external_line_item_id,
            DailyDelivery.data_source, DailyDelivery.campaign_id,
            DailyDelivery.client_name, func.sum(DailyDelivery.impressions),
        )
        .where(DailyDelivery.date >= first, DailyDelivery.date <= through)
        .where(or_(DailyDelivery.external_order_id.in_(list(by_order)),
                   DailyDelivery.client_name.in_(names)))
        .group_by(DailyDelivery.external_order_id, DailyDelivery.external_line_item_id,
                  DailyDelivery.data_source, DailyDelivery.campaign_id,
                  DailyDelivery.client_name)
    )
    extra: dict[tuple, float] = {}
    for order_id, line_id, source, campaign, client_name, imps in session.execute(stmt):
        src = (source or "").lower()
        youtube = "youtube" in src
        if not imps or (src.startswith("google ads") and not youtube):
            continue
        if join and (source, campaign) in join.shared:
            continue
        # Claimed by a line the report shows: already in its serve. A line the
        # report drops (ended before the month, no monthly goal) claims
        # nothing: Lowden's Nov serve sat on its old line 124772.
        if line_id and line_id in shown_ids:
            continue
        target = join.resolve(order_id, line_id, source, campaign) if join else None
        if target is not None and (counted is None or target in counted):
            continue
        # The client's own name first: one RZ order can carry two clients
        # (Colonial Cup Inside / Outside 50-miles share order 55945).
        order = by_name.get(_key(client_name)) or by_order.get(order_id)
        if order is None:
            continue
        key = (_key(order.client.market or ""), _key(order.client.name), youtube)
        extra[key] = extra.get(key, 0.0) + float(imps)
    if not extra:
        return
    best: dict[tuple, ReportRow] = {}
    for row in rows:
        if row.is_money:
            continue
        key = (_key(row.partner), _key(row.client), row.paid_media)
        if key not in best or row.monthly_goal > best[key].monthly_goal:
            best[key] = row
    for key, imps in extra.items():
        row = best.get(key)
        if row is not None:
            row.monthly_serve += imps


_TEST = ("test_", "dummy")


def is_test_client(name: str | None, partner: str | None = None) -> bool:
    """Beta/test and dummy clients (test_Forrest Design Group_beta-2026...)."""
    for text in (name, partner):
        low = (text or "").strip().lower()
        if low.startswith(_TEST) or "dummy" in low or low.startswith("f1_child"):
            return True
    return False


def counts_for_month(item_status: str | None) -> bool:
    """Laura's steps blank the monthly goal of cancelled lines and lines that
    never launched (pending approval / launch); RFP lines were never sold."""
    status = (item_status or "").strip().lower()
    return not (
        "cancel" in status or status.startswith("rfp")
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


def _worst_first(r):
    return (r.pacing is None, -(r.pacing or 0), r.partner, r.client)


def _calendar(line, attr: str) -> float:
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
        if migrated and rz_id in migrated:
            row.migrated.add((rz_id, migrated[rz_id]))
        if getattr(order, "ae", None):
            row.aes.update(a.strip() for a in order.ae.split(",") if a.strip())
        if line.start_date and (row.start is None or line.start_date < row.start):
            row.start = line.start_date
        if line.end_date and (row.end is None or line.end_date > row.end):
            row.end = line.end_date
        row.total_goal += line.total_target or 0
        row.monthly_goal += line.month_goal or 0
        # The calendar month only: a one-month flight that runs Oct 6 - Nov 3
        # serves its October days in October's report, not November's.
        row.monthly_serve += _calendar(line, "month_to_date")
        row.on_pace += _calendar(line, "month_on_pace")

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


def _sheet(ws, rows: list[ReportRow]) -> None:
    ws.append(HEADERS)
    for cell in ws[1]:
        cell.font, cell.fill = HEAD, HEAD_FILL
    for row in rows:
        ws.append([
            row.partner, row.client, row.trainer, row.buyer, row.ae,
            row.rz_ids, row.adtini_ids, row.start,
            row.end, row.total_goal, row.monthly_goal, row.monthly_serve,
            row.pacing, row.note,
        ])
        n = ws.max_row
        fmt = MONEY if row.is_money else COUNT
        for col in (10, 11, 12):
            ws.cell(n, col).number_format = fmt
        for col in (8, 9):
            ws.cell(n, col).number_format = DATE
        ws.cell(n, 13).number_format = PCT
        if row.note:
            ws.cell(n, 13).fill = PURPLE
    widths = [28, 34, 16, 12, 22, 12, 14, 11, 11, 13, 13, 13, 9, 40]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def workbook(rows: list[ReportRow]) -> Workbook:
    book = Workbook()
    master = book.active
    master.title = "MASTER"
    _sheet(master, rows)
    trainers = sorted({r.trainer for r in rows if r.trainer})
    for trainer in trainers:
        _sheet(book.create_sheet(trainer[:31]), [r for r in rows if r.trainer == trainer])
    missing = [r for r in rows if not r.trainer]
    if missing:
        _sheet(book.create_sheet("No Trainer"), missing)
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
