"""Orders made in adtini (no RZ id) become pacing orders."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ingest import adtini_native
from models import AdtiniOrder, Base, Client, DailyDelivery, LineItem, Order

CBX = {
    "adtini_order": "979584", "legacy_id": "", "partner": "Local Media San Diego",
    "client": "Cross Border Express", "order_status": "IO Live", "order_is_io": "yes",
    "main_buyer": "Nicolette Alessi", "account_executive": "Kim Torik",
    "start_date": "12/02/2026", "end_date": "01/31/2027", "cpm_type": "Retail",
    "products_json": json.dumps([{
        "product_id": "550889", "status": "IO Live", "product": "Social Mirror Ads",
        "impressions": "333,332", "total_budget": "$8,000", "legacy_id": "",
        "order_name": "CBX SD to MX", "flights": [
            {"start": "12/2/26", "end": "12/31/26", "budget": "$4,000"},
            {"start": "1/1/27", "end": "1/31/27", "budget": "$4,000"}],
    }]),
}


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as handle:
        yield handle


def test_rows_for():
    rows = adtini_native.rows_for(CBX)
    assert len(rows) == 1
    r = rows[0]
    assert r["external_order_id"] == "979584" and r["external_line_item_id"] == "550889"
    assert r["start_date"] == dt.date(2026, 12, 2) and r["end_date"] == dt.date(2027, 1, 31)
    assert r["total_impressions"] == 333_332 and r["monthly_impressions"] == pytest.approx(166_666)
    assert r["ae"] == "Kim Torik" and r["order_type"] == "Insertion Order"


def test_migrated_orders_are_not_native():
    assert adtini_native.is_native(CBX)
    assert not adtini_native.is_native({**CBX, "legacy_id": "56406"})


def test_sync_imports_and_skips_rz_copies(session):
    session.add(AdtiniOrder(adtini_order="979584", legacy_id=None, client=CBX["client"],
                            event="backfill", payload=json.dumps(CBX)))
    # made in adtini but also keyed in RZ, serving under the RZ id
    excel = {**CBX, "adtini_order": "103345", "client": "Excel Winter"}
    session.add(AdtiniOrder(adtini_order="103345", legacy_id=None, client="Excel Winter",
                            event="backfill", payload=json.dumps(excel)))
    c = Client(name="Excel Winter")
    session.add(c)
    session.flush()
    session.add(Order(client_id=c.id, external_order_id="57599", name="Excel Winter #57599",
                      order_type="Insertion Order", status="IO Live",
                      start_date=dt.date(2026, 12, 4), end_date=dt.date(2027, 1, 29)))
    session.flush()
    adtini_native.sync(session)
    session.flush()
    ids = set(session.execute(select(Order.external_order_id)).scalars())
    assert ids == {"57599", "979584"}
    order = session.execute(select(Order).where(Order.external_order_id == "979584")).scalar_one()
    assert order.ae == "Kim Torik"
    assert [li.external_id for li in order.line_items] == ["550889"]


def test_served_under_adtini_id_wins_over_rz_copy(session):
    payload = {**CBX, "client": "Excel Winter"}
    session.add(AdtiniOrder(adtini_order="979584", legacy_id=None, client="Excel Winter",
                            event="backfill", payload=json.dumps(payload)))
    c = Client(name="Excel Winter")
    session.add(c)
    session.flush()
    session.add(Order(client_id=c.id, external_order_id="57599", name="x",
                      start_date=dt.date(2026, 12, 4), end_date=dt.date(2027, 1, 29)))
    session.add(DailyDelivery(date=dt.date(2026, 12, 8), data_source="Adlib Database",
                              campaign_id="1", strategy_id="1", external_order_id="979584",
                              external_line_item_id="550889", impressions=10.0, clicks=0.0,
                              cost=0.0, conversions=0.0))
    session.flush()
    assert adtini_native.sync(session) == 1


def test_a_renewal_named_after_its_rz_order_still_imports(session):
    # adtini 497874 renews RZ 54466 for 2027 and kept its name
    name = "HomeFed - SweetBay (PPC) #54466"
    c = Client(name="HomeFed - SweetBay (PPC)")
    session.add(c)
    session.flush()
    session.add(Order(client_id=c.id, external_order_id="54466", name=name,
                      start_date=dt.date(2026, 7, 1), end_date=dt.date(2026, 12, 31)))
    product = {"product_id": "111111", "product": "Pay-Per-Click Ads", "order_name": name,
               "total_budget": "$3,000", "flights": [{"start": "1/1/27", "end": "1/31/27"}]}
    renewal = {**CBX, "adtini_order": "497874", "client": c.name, "products_json": json.dumps([product])}
    for o in (renewal, CBX):
        session.add(AdtiniOrder(adtini_order=o["adtini_order"], client=o["client"], payload=json.dumps(o)))
    session.flush()
    adtini_native.sync(session)
    names = dict(session.execute(select(Order.external_order_id, Order.name)).all())
    assert names["497874"] == "HomeFed - SweetBay (PPC) #497874"
    assert names["54466"] == name and "979584" in names


def test_one_bad_order_does_not_lose_the_rest(session):
    c = Client(name="Aaa")
    session.add(c)
    session.flush()
    session.add(Order(client_id=c.id, external_order_id="54466", name="Taken",
                      start_date=dt.date(2026, 7, 1), end_date=dt.date(2026, 11, 30)))
    product = {**json.loads(CBX["products_json"])[0], "product_id": "222222", "order_name": "Taken"}
    bad = {**CBX, "adtini_order": "100001", "client": "Aaa", "products_json": json.dumps([product])}
    for o in (bad, CBX):
        session.add(AdtiniOrder(adtini_order=o["adtini_order"], client=o["client"], payload=json.dumps(o)))
    session.flush()
    assert adtini_native.sync(session) == 1
    ids = set(session.execute(select(Order.external_order_id)).scalars())
    assert ids == {"54466", "979584"}
