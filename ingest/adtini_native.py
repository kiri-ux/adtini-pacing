"""Orders made in adtini (no RZ id) into the order book.

The order book is built from RZ, so an order made in adtini after its partner
moved had delivery in the feed (under its adtini order and product ids) and
nothing to land on. The adtini poller already posts those orders here
(`AdtiniOrder`); this turns the ones with no legacy RZ id into the same rows
`rz_orders.rows_for` makes, and imports them the same way.

Orders migrated from RZ are left alone: RZ still carries them under their RZ
ids, and importing them twice would double their goals.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re

log = logging.getLogger("ingest")

NUMBER = re.compile(r"[^0-9.\-]")


def _number(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = NUMBER.sub("", str(value))
    if text in {"", "-", "."}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _date(value) -> dt.date | None:
    text = str(value or "").strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _months_touched(start: dt.date, end: dt.date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month + 1


def _products(order: dict) -> list[dict]:
    found = order.get("products")
    if isinstance(found, list):
        return found
    try:
        return json.loads(order.get("products_json") or "[]")
    except ValueError:
        return []


def is_native(order: dict) -> bool:
    """Made in adtini: no legacy RZ id on the order or any product."""
    if str(order.get("legacy_id") or "").strip():
        return False
    return not any(str(p.get("legacy_id") or "").strip() for p in _products(order))


def _order_name(given, client: str, oid: str) -> str:
    """The order's name, always carrying its own number. A renewal copied from
    an RZ order keeps the old name ("... (PPC) #54466" on order 497874), which
    is taken already by the order it renews."""
    name = str(given or "").strip()
    numbers = re.findall(r"#\s*(\d{4,7})\b", name)
    if not name or (numbers and oid not in numbers):
        return f"{client} #{oid}"
    return name


def rows_for(order: dict) -> list[dict]:
    """One normalized row per product, shaped like `rz_orders.rows_for`."""
    oid = str(order.get("adtini_order") or "").strip()
    client = str(order.get("client") or "").strip()
    if not oid or not client:
        return []
    order_start = _date(order.get("start_date"))
    order_end = _date(order.get("end_date"))
    rows = []
    for p in _products(order):
        pid = str(p.get("product_id") or "").strip()
        if not pid:
            continue
        flights = [f for f in (p.get("flights") or []) if isinstance(f, dict)]
        starts = [d for d in (_date(f.get("start")) for f in flights) if d]
        ends = [d for d in (_date(f.get("end")) for f in flights) if d]
        start = min(starts) if starts else (_date(p.get("start")) or order_start)
        end = max(ends) if ends else order_end
        total_impr = _number(p.get("impressions"))
        monthly_impr = None
        if total_impr and start and end:
            monthly_impr = total_impr / _months_touched(start, end)
        total_budget = _number(p.get("total_budget")) or _number(p.get("flights_total"))
        monthly_budget = _number(p.get("monthly_budget"))
        rows.append({
            "client_name": client,
            "business_unit": str(order.get("partner") or "").strip() or None,
            "external_order_id": oid,
            "external_line_item_id": pid,
            "order_name": _order_name(p.get("order_name"), client, oid),
            "product": str(p.get("product") or "").strip() or None,
            "status": str(order.get("order_status") or "").strip() or None,
            "item_status": str(p.get("status") or "").strip() or None,
            "buyer": str(order.get("main_buyer") or "").strip() or None,
            "order_buyer": str(order.get("main_buyer") or "").strip() or None,
            "ae": str(order.get("account_executive") or "").strip() or None,
            "order_start_date": order_start,
            "order_end_date": order_end,
            "start_date": start,
            "end_date": end,
            "order_type": "Insertion Order" if str(order.get("order_is_io") or "").lower() == "yes" else None,
            "notes": None,
            "monthly_impressions": monthly_impr,
            "total_impressions": total_impr,
            "months_running": None,
            "total_campaign_budget": total_budget,
            "monthly_budget": monthly_budget,
            "client_total_budget": total_budget,
            "client_monthly_budget": monthly_budget,
            "rate_card": str(order.get("cpm_type") or "").strip() or None,
            "sold_strategies": None,
            "restricted": None,
        })
    return rows


def _shadowed_by_rz(session, order: dict, rows: list[dict]) -> bool:
    """Some orders made in adtini were also keyed into RZ (Excel Winter is
    RZ 57599) and serve under the RZ ids. Importing those too would count
    their goals twice. Take the adtini copy when the feed serves under its
    adtini id; otherwise only when the client has no running RZ order."""
    from sqlalchemy import func, select

    from models import Client, DailyDelivery, Order

    oid = str(order.get("adtini_order") or "").strip()
    served = session.execute(
        select(func.count()).select_from(DailyDelivery)
        .where(DailyDelivery.external_order_id == oid)
    ).scalar()
    if served:
        return False
    start = min((r["start_date"] for r in rows if r.get("start_date")), default=None)
    stmt = (
        select(func.count()).select_from(Order).join(Client, Client.id == Order.client_id)
        .where(func.lower(Client.name) == str(order.get("client") or "").strip().lower())
        .where(Order.external_order_id != oid)
    )
    if start:
        stmt = stmt.where((Order.end_date.is_(None)) | (Order.end_date >= start))
    return bool(session.execute(stmt).scalar())


def sync(session) -> int:
    """Import every native adtini order the poller has sent. Returns line rows read."""
    from sqlalchemy import select

    from ingest.rz_orders import frame_for
    from models import AdtiniOrder
    from orderbook import import_orders

    count, failed = 0, 0
    cache: dict = {}
    # One payload at a time: each carries adtini's page JSON (~0.5 MB), and
    # all of them at once is more than the nightly job has.
    ids = session.execute(
        select(AdtiniOrder.adtini_order, AdtiniOrder.legacy_id)
        .order_by(AdtiniOrder.adtini_order)
    ).all()
    for adtini_order, legacy_id in ids:
        payload = session.execute(
            select(AdtiniOrder.payload).where(AdtiniOrder.adtini_order == adtini_order)
        ).scalar()
        try:
            order = json.loads(payload or "{}")
        except ValueError:
            continue
        order.setdefault("adtini_order", adtini_order)
        order.setdefault("legacy_id", legacy_id)
        if not is_native(order):
            continue
        found = rows_for(order)
        if found and not _shadowed_by_rz(session, order, found):
            try:
                with session.begin_nested():  # one bad order must not lose the rest
                    import_orders(session, frame_for(found), cache)
                    session.flush()
                count += len(found)
            except Exception:
                failed += 1
                cache.clear()  # may hold rows that were rolled back
                log.exception("adtini order %s not imported", adtini_order)
    log.info("adtini orders: %d native product lines imported, %d orders failed", count, failed)
    return count
