"""RZ moves an order to another client, or a line to another order: the
order book follows (kiri 12/21, line 137621 stuck on San Bernardino Teachers)."""
from __future__ import annotations

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from tests.test_orders_file import csv, HEAD, line
from ingest.orders import normalize
from models import Base, Client, LineItem, Order
from orderbook import import_orders


def _session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return Session(engine)


def _load(session, *rows):
    return import_orders(session, normalize(csv("\n".join([HEAD] + list(rows)))))


def _oid(n):
    return f'"<a href=""/client/iotool/dist/#/items/viewOrder/{n}"">{n}</a>"'


def _lid(n):
    return f'"<a href=""/client/iotool/dist/#/items/viewLineItem/{n}"">{n}</a>"'


def test_an_order_moved_to_another_client_follows_it():
    s = _session()
    _load(s, line(client="San Bernardino Teachers", bu="David Morgan", oid=_oid(57001), id=_lid(137621)))
    result = _load(s, line(client="ShowREADY.", bu="David James Group", oid=_oid(57001), id=_lid(137621)))
    s.flush()
    order = s.execute(select(Order).where(Order.external_order_id == "57001")).scalar_one()
    assert order.client.name == "ShowREADY."
    assert order.client.market == "David James Group"
    assert result.orders_moved == 1
    assert len(order.line_items) == 1


def test_a_line_moved_to_another_order_follows_it():
    s = _session()
    _load(s, line(oid=_oid(57001), id=_lid(137621)))
    result = _load(s, line(client="ShowREADY.", bu="David James Group", oid=_oid(57999), id=_lid(137621)))
    s.flush()
    items = s.execute(select(LineItem).where(LineItem.external_id == "137621")).scalars().all()
    assert len(items) == 1
    assert items[0].order.external_order_id == "57999"
    assert items[0].order.client.name == "ShowREADY."
    old = s.execute(select(Order).where(Order.external_order_id == "57001")).scalar_one()
    assert old.line_items == []
    assert result.line_items_moved == 1


def test_an_unchanged_import_moves_nothing():
    s = _session()
    _load(s, line(oid=_oid(57001), id=_lid(137621)))
    result = _load(s, line(oid=_oid(57001), id=_lid(137621)))
    assert result.orders_moved == 0 and result.line_items_moved == 0
