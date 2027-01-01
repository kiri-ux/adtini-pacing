"""Delivery saved month by month, so a page adds up a few rows per line instead of its whole history.

`delivery_months` holds one row per month, order id, line id, source, campaign and product. `delivery_months_done`
lists the months that match the daily rows. Every write to `daily_delivery` calls `changed()` in its own transaction,
which takes the month off that list; pages read the days of any month that isn't on it. `roll()` runs after each load
and puts the missing months back. The current month is never rolled."""
from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import and_, case, delete, func, insert, literal, or_, select, text

from models import DailyDelivery, DeliveryMonth, DeliveryMonthDone

KEYS = ("external_order_id", "external_line_item_id", "data_source", "campaign_id", "product")
SUMS = ("impressions", "clicks", "cost", "conversions")
_LOCK = 20270101


def month_of(day: dt.date) -> dt.date:
    return dt.date(day.year, day.month, 1)


def after(month: dt.date) -> dt.date:
    return dt.date(month.year + (month.month == 12), month.month % 12 + 1, 1)


def _lock(session, shared: bool) -> None:
    """A load holds this until it commits, so a month is never rolled around rows still being written."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text(f"SELECT pg_advisory_xact_lock{'_shared' if shared else ''}({_LOCK})"))


def changed(session, days) -> None:
    """These days' rows were written: their months are read day by day until the next roll."""
    months = {month_of(d) for d in days}
    if months:
        _lock(session, shared=True)
        session.execute(delete(DeliveryMonthDone).where(DeliveryMonthDone.month.in_(months)))


def done(session, *, before: dt.date | None = None, since: dt.date | None = None) -> set[dt.date]:
    """Saved months that end before `before`'s month and start on or after `since`."""
    months = set(session.execute(select(DeliveryMonthDone.month)).scalars())
    return {m for m in months
            if (before is None or m < month_of(before)) and (since is None or m >= since)}


def days_not_in(months: set[dt.date]):
    """The daily rows outside these months, as date ranges the date index can use."""
    if not months:
        return literal(True)
    day, ranges, start = DailyDelivery.date, [], None
    for m in sorted(months):
        if start is None:
            ranges.append(day < m)
        elif start < m:
            ranges.append(and_(day >= start, day < m))
        start = after(m)
    ranges.append(day >= start)
    return or_(*ranges)


def roll(session_scope, log: logging.Logger | None = None, today: dt.date | None = None) -> int:
    """Save every finished month that isn't saved yet, newest first, one transaction each."""
    log = log or logging.getLogger("ingest")
    this_month = month_of(today or dt.date.today())
    with session_scope() as session:
        first = session.execute(select(func.min(DailyDelivery.date))).scalar()
        have = done(session)
    missing, m = [], month_of(first) if first else this_month
    while m < this_month:
        if m not in have:
            missing.append(m)
        m = after(m)
    D = DailyDelivery
    keys = [getattr(D, k) for k in KEYS]
    for m in reversed(missing):
        with session_scope() as session:
            _lock(session, shared=False)
            session.execute(delete(DeliveryMonth).where(DeliveryMonth.month == m))
            session.execute(insert(DeliveryMonth).from_select(
                ["month", *KEYS, *SUMS, "first_day", "last_day", "first_impressions", "first_cost"],
                select(literal(m, DeliveryMonth.month.type), *keys,
                       *[func.coalesce(func.sum(getattr(D, s)), 0.0) for s in SUMS],
                       func.min(D.date), func.max(D.date),
                       func.min(case((D.impressions != 0, D.date))), func.min(case((D.cost != 0, D.date))))
                .where(D.date >= m, D.date < after(m)).group_by(*keys),
                include_defaults=False,
            ))
            if session.get(DeliveryMonthDone, m) is None:
                session.add(DeliveryMonthDone(month=m))
    if missing:
        log.info("saved months: %d added (%s to %s)", len(missing), missing[0], missing[-1])
    return len(missing)
