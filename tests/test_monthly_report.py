"""Laura's monthly impressions report built from the app's data."""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import monthly
from models import Base, Client, DailyDelivery, LineItem, Order

NOV = dt.date(2026, 11, 1)


def _order(session, client, oid, *, start, end, monthly_impr, total_impr, served_per_day,
           days, ae=None, product="Display Ads"):
    order = Order(client_id=client.id, external_order_id=oid, name=f"{client.name} #{oid}",
                  pacing_type="impression", order_type="Insertion Order", status="IO Live",
                  start_date=start, end_date=end, buyer="Carly Smith", ae=ae)
    session.add(order)
    session.flush()
    item = LineItem(order_id=order.id, external_id=f"L{oid}", name=product, product=product,
                    monthly_impressions=monthly_impr, total_impressions=total_impr,
                    start_date=start, end_date=end, goal_cpm=2.5)
    session.add(item)
    session.flush()
    for day in days:
        session.add(DailyDelivery(
            date=day, data_source="Display", campaign_id=f"C{oid}", strategy_id=f"S{oid}-{day}",
            client_name=client.name, external_order_id=oid, external_line_item_id=f"L{oid}",
            product=product, impressions=served_per_day, clicks=0.0, cost=0.0, conversions=0.0))
    session.flush()
    return order


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as handle:
        yield handle


def nov_days(first=1, last=30):
    return [dt.date(2026, 11, d) for d in range(first, last + 1)]


def test_rows_pacing_ae_and_trainer(session, monkeypatch):
    monkeypatch.setattr(monthly, "_trainers", lambda: {"woof boom muncie, in": "Allison"})
    client = Client(name="Lowden Jewelers", market="Woof Boom Muncie, IN")
    session.add(client)
    session.flush()
    _order(session, client, "100", start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31),
           monthly_impr=30_000, total_impr=360_000, served_per_day=500, days=nov_days(),
           ae="Pat Jones")
    rows = monthly.report(session, NOV)
    assert len(rows) == 1
    r = rows[0]
    assert r.partner == "Woof Boom Muncie, IN" and r.trainer == "Allison"
    assert r.buyer == "Carly" and r.ae == "Pat Jones"
    assert r.monthly_goal == pytest.approx(30_000)
    assert r.monthly_serve == pytest.approx(15_000)
    assert r.pacing == pytest.approx(0.5)
    assert r.note is None


def test_mid_month_notes_and_old_orders_out(session):
    client = Client(name="New Co", market="Some Partner")
    session.add(client)
    session.flush()
    _order(session, client, "200", start=dt.date(2026, 11, 16), end=dt.date(2027, 3, 31),
           monthly_impr=30_000, total_impr=150_000, served_per_day=500, days=nov_days(16))
    ended = Client(name="Done Co", market="Some Partner")
    session.add(ended)
    session.flush()
    _order(session, ended, "300", start=dt.date(2026, 1, 1), end=dt.date(2026, 10, 31),
           monthly_impr=30_000, total_impr=300_000, served_per_day=1000,
           days=[dt.date(2026, 10, 30)])
    rows = monthly.report(session, NOV)
    assert [r.client for r in rows] == ["New Co"]
    # the month's goal is prorated to the 15 days it ran, so it only has a
    # note when it still fell 10%+ short
    assert rows[0].monthly_goal == pytest.approx(15_000)
    assert rows[0].note == "Launched mid-month"


def test_workbook_tabs(session, monkeypatch):
    monkeypatch.setattr(monthly, "_trainers", lambda: {"p1": "Katie"})
    a = Client(name="A", market="P1")
    b = Client(name="B", market="P2")
    session.add_all([a, b])
    session.flush()
    for c, oid in ((a, "1"), (b, "2")):
        _order(session, c, oid, start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31),
               monthly_impr=30_000, total_impr=360_000, served_per_day=1000, days=nov_days())
    book = monthly.workbook(monthly.report(session, NOV))
    assert book.sheetnames == ["MASTER", "Katie", "No Account Director"]
    assert [c.value for c in book["MASTER"][1]] == monthly.HEADERS
    assert book["MASTER"].max_row == 3




from tests.test_details import site  # noqa: E402,F401  (fixture; runs migrations)


def test_route_downloads(site):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    r = c.get("/export/monthly-impressions.xlsx?month=2026-11")
    assert r.status_code == 200
    assert "Monthly Impressions" in r.headers["Content-Disposition"]
    assert c.get("/export/monthly-impressions.xlsx?month=nope").status_code == 400
    page = c.get("/").get_data(as_text=True)
    assert "Monthly Impressions" in page


def test_rz_order_carries_ae():
    from ingest import rz_orders

    order = {"id": "1", "client_id": ["9", "Acme"], "salesperson_id": ["44", "Pat Jones"],
             "lineItems": [{"id": "L1", "product_name": "Display Ads"}]}
    assert rz_orders.rows_for(order)[0]["ae"] == "Pat Jones"
    order["salesperson_id"] = [None]
    assert rz_orders.rows_for(order)[0]["ae"] is None


def test_route_takes_export_token(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    monkeypatch.setattr(app_module.settings, "app_password", "pw", raising=False)
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    c = app_module.app.test_client()
    assert c.get("/export/monthly-impressions.xlsx?month=2026-11").status_code == 302
    r = c.get("/export/monthly-impressions.xlsx?month=2026-11", headers={"X-Export-Token": "t"})
    assert r.status_code == 200


def test_zero_serve_debug(session):
    client = Client(name="Quiet Co", market="P")
    session.add(client)
    session.flush()
    _order(session, client, "400", start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31),
           monthly_impr=30_000, total_impr=360_000, served_per_day=1, days=[dt.date(2026, 10, 1)])
    d = monthly.zero_serve_debug(session, NOV)
    assert d["count"] == 1 and d["lines"][0]["order_rows_ever"] == 1


def test_backfill_gives_blank_delivery_its_order(session):
    import importlib.util
    from pathlib import Path
    from sqlalchemy import text

    client = Client(name="Win-River", market="Adapt Media")
    session.add(client)
    session.flush()
    _order(session, client, "22778", start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31),
           monthly_impr=30_000, total_impr=360_000, served_per_day=0, days=[])
    session.add(DailyDelivery(date=dt.date(2026, 11, 3), data_source="Adlib Database", campaign_id="3271",
                              strategy_id="73780", client_name="Win-River", external_order_id=None,
                              external_line_item_id="L22778", product="Display Ads",
                              impressions=998.0, clicks=0.0, cost=0.0, conversions=0.0))
    session.flush()
    path = Path(__file__).parent.parent / "migrations" / "versions" / "0040_backfill_delivery_order_ids.py"
    spec = importlib.util.spec_from_file_location("m0040", path)
    mod = importlib.util.module_from_spec(spec)

    class Op:
        @staticmethod
        def execute(sql):
            session.execute(text(sql))

    import alembic  # the module does `from alembic import op`
    real = getattr(alembic, "op", None)
    alembic.op = Op
    try:
        spec.loader.exec_module(mod)
        mod.upgrade()
    finally:
        if real is not None:
            alembic.op = real
    got = session.execute(text("select external_order_id from daily_delivery")).scalar()
    assert got == "22778"
    rows = monthly.report(session, NOV)
    assert rows[0].monthly_serve == pytest.approx(998)


def test_ids_only_for_migrated_orders(session):
    from models import AdtiniOrder

    for name, oid in (("Moved Co", "500"), ("Stayed Co", "600")):
        c = Client(name=name, market="LMSD")
        session.add(c)
        session.flush()
        _order(session, c, oid, start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31),
               monthly_impr=30_000, total_impr=360_000, served_per_day=1000, days=nov_days())
    session.add(AdtiniOrder(adtini_order="A777", legacy_id="500", partner="LMSD", payload="{}"))
    session.flush()
    rows = {r.client: r for r in monthly.report(session, NOV)}
    assert rows["Moved Co"].rz_ids == "500" and rows["Moved Co"].adtini_ids == "A777"
    assert rows["Stayed Co"].rz_ids is None and rows["Stayed Co"].adtini_ids is None
    book = monthly.workbook(list(rows.values()))
    head = [c.value for c in book["MASTER"][1]]
    assert head[5:7] == ["RZ Order ID", "adtini Order ID"]
