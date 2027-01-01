"""Give stored delivery rows with a blank order id the order their line item
sits on (feed zero rows carried a blank order id from 10/1, and the merge kept
the blank). One month per transaction so no single statement holds a deploy or
a sweep; safe to run again, it only touches rows still blank."""
from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import text

import rollups
from db import session_scope

FROM = dt.date(2026, 9, 1)

_SQL = text("""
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
      AND daily_delivery.date >= :start AND daily_delivery.date < :stop
""")


def _months(start: dt.date, today: dt.date):
    day = start.replace(day=1)
    while day <= today:
        nxt = dt.date(day.year + (day.month == 12), day.month % 12 + 1, 1)
        yield day, nxt
        day = nxt


def fill_blank_order_ids(log: logging.Logger | None = None,
                         start: dt.date = FROM,
                         today: dt.date | None = None) -> int:
    log = log or logging.getLogger("ingest")
    total = 0
    for first, stop in _months(start, today or dt.date.today()):
        with session_scope() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET LOCAL statement_timeout = '300s'"))
            n = session.execute(_SQL, {"start": first, "stop": stop}).rowcount or 0
            if n:
                rollups.changed(session, [first])
        if n:
            log.info("order ids: %d blank rows filled for %s", n, first.strftime("%Y-%m"))
        total += n
    return total
