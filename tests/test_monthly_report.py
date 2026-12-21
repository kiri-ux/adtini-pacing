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
    # kiri 12/15: the full monthly goal (Laura's report), the prorated one
    # beside it for a look; a mid-month start under pace gets the note
    assert rows[0].monthly_goal == pytest.approx(30_000)
    assert rows[0].prorated_goal == pytest.approx(15_000)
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
    assert book.sheetnames == ["MASTER", "Katie", "No Trainer"]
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


def test_rz_ids_on_every_row_adtini_only_when_migrated(session):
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
    assert rows["Stayed Co"].rz_ids == "600" and rows["Stayed Co"].adtini_ids is None
    assert rows["Stayed Co"].products == ["Display Ads"]
    book = monthly.workbook(list(rows.values()))
    head = [c.value for c in book["MASTER"][1]]
    assert head[5:7] == ["RZ Order ID", "adtini Order ID"]


def test_dead_lines_left_out():
    assert monthly.counts_for_month("IO Live") and monthly.counts_for_month("IO Complete")
    assert monthly.counts_for_month(None)
    for s in ("Cancelled", "RFP Complete", "IO Pending Launch", "IO Pending Approval"):
        assert not monthly.counts_for_month(s)


def test_flight_inside_one_month_owes_its_total():
    import datetime as dt
    from pacing.engine import PacingRow, goal_in_window
    row = PacingRow(1, "x", "impressions", dt.date(2026, 12, 7), dt.date(2026, 12, 13))
    row.total_target = row.monthly_target = 75000
    assert goal_in_window(row, row.start_date, row.end_date) == 75000


def test_one_month_flight_over_two_months_counts_only_this_month(session):
    """kiri 12/14 vs Laura's Nov file: a one-month flight Oct 6 - Nov 3 put
    its whole October serve in November (RLCC 206,757 vs 14,479)."""
    client = Client(name="RLCC", market="WVUA")
    session.add(client)
    session.flush()
    days = [dt.date(2026, 10, d) for d in range(6, 32)] + nov_days(1, 3)
    _order(session, client, "900", start=dt.date(2026, 10, 6), end=dt.date(2026, 11, 3),
           monthly_impr=200000, total_impr=200000, served_per_day=1000.0, days=days)
    rows = monthly.report(session, NOV)
    assert len(rows) == 1
    assert rows[0].monthly_goal == 200000
    assert rows[0].monthly_serve == 3000


def _stray(session, day, *, order_id, line_id, client, imps, source="Facebook & Instagram Targeting",
           campaign_name=None):
    session.add(DailyDelivery(campaign_name=campaign_name,
        date=day, data_source=source, campaign_id=f"X{line_id}{day}{campaign_name}", strategy_id=f"X{day}",
        client_name=client, external_order_id=order_id, external_line_item_id=line_id,
        product="Meta", impressions=imps, clicks=0.0, cost=0.0, conversions=0.0))


def test_delivery_no_line_claims_goes_to_the_client(session):
    """Lowden: Nov serve sat on old line 124772, the app read 0. Charleston
    Coliseum: no order id. Google Ads impressions stay out (spend paced)."""
    lowden = Client(name="Lowden Jewelers", market="Woof Boom")
    coli = Client(name="Charleston Coliseum", market="WVUA")
    session.add_all([lowden, coli])
    session.flush()
    _order(session, lowden, "37135", start=NOV, end=dt.date(2026, 12, 31),
           monthly_impr=80000, total_impr=160000, served_per_day=0.0, days=[])
    _order(session, coli, "500", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=100000, total_impr=100000, served_per_day=1000.0, days=nov_days())
    for day in nov_days(1, 10):
        _stray(session, day, order_id="37135", line_id="124772", client="Lowden Jewelers", imps=100.0)
        _stray(session, day, order_id=None, line_id="139866", client="Charleston Coliseum", imps=50.0)
        _stray(session, day, order_id="37135", line_id="9", client="Lowden Jewelers", imps=999.0,
               source="Google Ads Search")
    session.flush()
    rows = {r.client: r for r in monthly.report(session, NOV)}
    assert rows["Lowden Jewelers"].monthly_serve == 1000
    assert rows["Charleston Coliseum"].monthly_serve == 30000 + 500


def test_delivery_on_a_line_the_report_drops_goes_to_the_client(session):
    """Lowden 12/15: Nov serve sat on old line 124772 (same order, ended in
    Oct), so the join claimed it and the report still read 0."""
    lowden = Client(name="Lowden Jewelers", market="Woof Boom")
    session.add(lowden)
    session.flush()
    order = _order(session, lowden, "37135", start=NOV, end=dt.date(2026, 12, 31),
                   monthly_impr=80000, total_impr=160000, served_per_day=0.0, days=[])
    session.add(LineItem(order_id=order.id, external_id="124772", name="Old", product="Display Ads",
                         monthly_impressions=80000, total_impressions=800000,
                         start_date=dt.date(2026, 1, 1), end_date=dt.date(2026, 10, 31)))
    for day in nov_days(1, 10):
        _stray(session, day, order_id="37135", line_id="124772", client="Lowden Jewelers", imps=100.0)
    session.flush()
    rows = {r.client: r for r in monthly.report(session, NOV)}
    assert rows["Lowden Jewelers"].monthly_serve == 1000


def test_test_and_dummy_clients_left_out():
    assert monthly.is_test_client("test_Forrest Design Group_beta-2026_StackAdapt")
    assert monthly.is_test_client("Acme", "Dummy Partner")
    assert monthly.is_test_client("dummy_7")
    assert not monthly.is_test_client("Forrest Design Group", "WVUA")


def test_paid_media_lines_get_their_own_row(session, monkeypatch):
    """kiri 12/15: PMB lines (PPC, PMax, LinkedIn, YouTube) are a different
    buyer who gives their own notes."""
    import team as team_sheet
    monkeypatch.setattr(team_sheet, "_sheet", lambda: {"wvua": ("Carly", "Taylor")})
    client = Client(name="Acme", market="WVUA")
    session.add(client)
    session.flush()
    _order(session, client, "1", start=NOV, end=dt.date(2026, 11, 30), monthly_impr=1000,
           total_impr=1000, served_per_day=10.0, days=nov_days())
    _order(session, client, "2", start=NOV, end=dt.date(2026, 11, 30), monthly_impr=2000,
           total_impr=2000, served_per_day=20.0, days=nov_days(), product="YouTube Video Ads")
    rows = sorted(monthly.report(session, NOV), key=lambda r: r.paid_media)
    assert [(r.buyer, r.paid_media, r.monthly_goal) for r in rows] == [
        ("Carly", False, 1000), ("Taylor", True, 2000)]


def test_one_order_two_clients_credit_by_client_name(session):
    """Colonial Cup Inside / Outside share RZ order 55945; Outside read 0."""
    inside = Client(name="Colonial Cup Inside", market="Gillis")
    outside = Client(name="Colonial Cup Outside", market="Gillis")
    session.add_all([inside, outside])
    session.flush()
    _order(session, inside, "55945", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    _order(session, outside, "55945-b", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    for day in nov_days(1, 10):
        _stray(session, day, order_id="55945", line_id="135959", client="Colonial Cup Inside", imps=10.0)
        _stray(session, day, order_id="55945", line_id="135960", client="Colonial Cup Outside", imps=20.0)
    session.flush()
    rows = {r.client: r.monthly_serve for r in monthly.report(session, NOV)}
    assert rows == {"Colonial Cup Inside": 100, "Colonial Cup Outside": 200}


def test_test_campaign_under_a_real_client_is_left_out(session):
    """Visit Virginia's Blue Ridge 12/15: the SA campaign was a test
    (test_Visit Virginia's Blue Ridge - Social Mirror Ads - 135308) under the
    real client name. kiri: AdLib + SA at once is normal; tests don't count."""
    client = Client(name="VVBR", market="Wheeler")
    session.add(client)
    session.flush()
    _order(session, client, "55732", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=10.0, days=nov_days(),
           product="Social Mirror Ads")
    # An RFP copy of the order carries the same line id, so the join can't
    # tie the id-only rows to one line (as live).
    rfp = _order(session, client, "53246", start=NOV, end=dt.date(2026, 11, 30),
                 monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[],
                 product="Social Mirror Ads")
    rfp.line_items[0].external_id = "L55732"
    session.flush()
    for day in nov_days(1, 10):
        _stray(session, day, order_id=None, line_id="L55732", client="VVBR", imps=5.0,
               source="StackAdapt", campaign_name="test_VVBR - Social Mirror Ads - L55732")
        _stray(session, day, order_id=None, line_id="L55732", client="VVBR", imps=7.0,
               source="StackAdapt", campaign_name="VVBR - Social Mirror - L55732")
    session.flush()
    rows = monthly.report(session, NOV)
    assert sum(r.monthly_serve for r in rows) == 300 + 70


def test_display_line_on_two_buys_keeps_both(session):
    """San Bernardino Teachers 12/15: a Display line serving on AdLib and SA
    during migration is two buys; the SA rows (no order id) still count."""
    client = Client(name="SBTA", market="X")
    session.add(client)
    session.flush()
    _order(session, client, "1", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=10.0, days=nov_days())
    rfp = _order(session, client, "2", start=NOV, end=dt.date(2026, 11, 30),
                 monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    rfp.line_items[0].external_id = "L1"
    session.flush()
    for day in nov_days(1, 10):
        _stray(session, day, order_id=None, line_id="L1", client="SBTA", imps=5.0,
               source="StackAdapt")
    session.flush()
    assert sum(r.monthly_serve for r in monthly.report(session, NOV)) == 350


def test_shown_line_serve_filed_under_another_client_moves(session):
    """Colonial Cup 12/15: both line ids sit in Inside's order 55945, so
    Inside claimed Outside's serve; RZ files each under its own client."""
    inside = Client(name="Colonial Cup Inside", market="Gillis")
    outside = Client(name="Colonial Cup Outside", market="Gillis")
    session.add_all([inside, outside])
    session.flush()
    order = _order(session, inside, "55945", start=NOV, end=dt.date(2026, 11, 30),
                   monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    session.add(LineItem(order_id=order.id, external_id="135960", name="Outside", product="Display Ads",
                         monthly_impressions=1000, total_impressions=1000,
                         start_date=NOV, end_date=dt.date(2026, 11, 30)))
    _order(session, outside, "9", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    for day in nov_days(1, 10):
        _stray(session, day, order_id="55945", line_id="135960", client="Colonial Cup Outside", imps=20.0)
    session.flush()
    rows = {r.client: r.monthly_serve for r in monthly.report(session, NOV)}
    assert rows == {"Colonial Cup Inside": 0, "Colonial Cup Outside": 200}


def test_serve_stays_when_the_named_client_has_no_row(session):
    """Chappellete Winery 12/16: RZ files the serve under "Chappellet
    Winery", a twin client whose order has no lines in the month. Moving it
    there dropped it from the report (0 vs Laura's 225k)."""
    ours = Client(name="Chappellete Winery", market="Lotus")
    twin = Client(name="Chappellet Winery", market="Lotus")
    session.add_all([ours, twin])
    session.flush()
    _order(session, ours, "55925", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    _order(session, twin, "", start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31),
           monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    twin_line = session.query(LineItem).join(Order).filter(Order.client_id == twin.id).one()
    twin_line.start_date, twin_line.end_date = dt.date(2026, 1, 1), dt.date(2026, 1, 31)
    our_line = session.query(LineItem).join(Order).filter(Order.client_id == ours.id).one()
    for day in nov_days(1, 10):
        _stray(session, day, order_id="55925", line_id=our_line.external_id,
               client="Chappellet Winery", imps=10.0)
    session.flush()
    rows = {r.client: r.monthly_serve for r in monthly.report(session, NOV)}
    assert rows == {"Chappellete Winery": 100}


def test_line_the_sync_moved_counts_in_the_months_it_ran(session):
    """Dunham Columbia 137856: RZ 10/2-12/28 with monthly = total, so the
    sync starts it 12/1; Laura counts it in Nov at its full monthly goal."""
    client = Client(name="Dunham - Columbia", market="X")
    session.add(client)
    session.flush()
    order = _order(session, client, "56569", start=dt.date(2026, 10, 2), end=dt.date(2026, 12, 28),
                   monthly_impr=83333, total_impr=83333, served_per_day=100.0, days=nov_days())
    li = order.line_items[0]
    li.start_date, li.rz_start_date = dt.date(2026, 12, 1), dt.date(2026, 10, 2)
    session.flush()
    rows = monthly.report(session, NOV)
    assert [(r.client, r.monthly_goal, r.monthly_serve) for r in rows] == [
        ("Dunham - Columbia", 83333, 3000)]


def test_serve_after_the_line_ends_still_counts_in_the_month(session):
    """Gary's Termite 118535 ended 11/2 but AdLib served all November;
    Laura's file counts the month's serve (kiri 12/16)."""
    client = Client(name="Gary's Termite", market="X")
    session.add(client)
    session.flush()
    _order(session, client, "50551", start=dt.date(2026, 1, 1), end=dt.date(2026, 11, 2),
           monthly_impr=166666, total_impr=1666660, served_per_day=100.0, days=nov_days())
    rows = monthly.report(session, NOV)
    assert [(r.client, r.monthly_serve) for r in rows] == [("Gary's Termite", 3000)]


def test_stored_copy_round_trips(session, monkeypatch):
    monkeypatch.setattr(monthly, "_trainers", lambda: {})
    client = Client(name="Lowden Jewelers", market="Woof Boom Muncie, IN")
    session.add(client)
    session.flush()
    _order(session, client, "100", start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31),
           monthly_impr=30_000, total_impr=360_000, served_per_day=500, days=nov_days(),
           ae="Pat Jones")
    rows = monthly.report(session, NOV)
    assert monthly.load_stored(session, NOV) is None
    monthly.store(session, NOV, rows, "stamp1", "abc1234")
    session.flush()
    stamp, build, back, frozen = monthly.load_stored(session, NOV)
    assert not frozen
    assert (stamp, build) == ("stamp1", "abc1234")
    assert back == rows
    monthly.store(session, NOV, rows, "stamp2", "abc1234")  # overwrite, no dup row
    session.flush()
    assert monthly.load_stored(session, NOV)[0] == "stamp2"


def test_prebuild_stores_last_and_this_month(session, monkeypatch):
    from contextlib import contextmanager
    monkeypatch.setattr(monthly, "_trainers", lambda: {})

    @contextmanager
    def scope():
        yield session
        session.flush()

    done = monthly.prebuild(scope, "abc1234", today=dt.date(2026, 12, 15))
    assert done == [NOV, dt.date(2026, 12, 1)]
    assert monthly.load_stored(session, NOV)[1] == "abc1234"
    assert monthly.load_stored(session, dt.date(2026, 12, 1)) is not None


def test_november_stays_open_december_locks(session, monkeypatch):
    """kiri 12/16: Nov is only for lining up with Laura's file; Dec on locks."""
    from contextlib import contextmanager
    monkeypatch.setattr(monthly, "_trainers", lambda: {})

    @contextmanager
    def scope():
        yield session
        session.flush()

    monthly.prebuild(scope, "abc1234", today=dt.date(2026, 12, 17))
    assert monthly.load_stored(session, NOV)[3] is False
    monthly.prebuild(scope, "abc1234", today=dt.date(2027, 1, 2))
    assert monthly.load_stored(session, dt.date(2026, 12, 1))[3] is True


def test_typed_notes_save_and_go_in_the_download(session, monkeypatch):
    monkeypatch.setattr(monthly, "_trainers", lambda: {})
    client = Client(name="Lowden Jewelers", market="Woof Boom Muncie, IN")
    session.add(client)
    session.flush()
    _order(session, client, "100", start=dt.date(2026, 11, 10), end=dt.date(2026, 12, 31),
           monthly_impr=30_000, total_impr=60_000, served_per_day=500, days=nov_days(10),
           ae="Pat Jones")
    rows = monthly.report(session, NOV)
    key = monthly.row_key(rows[0])
    monthly.save_note(session, NOV, key, "client paused 11/20")
    session.flush()
    notes = monthly.load_notes(session, NOV)
    assert notes == {key: "client paused 11/20"}
    ws = monthly.workbook(rows, notes)["MASTER"]
    assert ws.cell(2, 5).value == "Pat Jones"  # AE stays in the download
    assert ws.cell(2, 14).value == "Launched mid-month; client paused 11/20"
    monthly.save_note(session, NOV, key, "  ")
    session.flush()
    assert monthly.load_notes(session, NOV) == {}


def test_page_note_route_and_buyer_filter(site):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    assert c.post("/monthly/note", json={"month": "2026-11", "key": "a|b|c||", "body": "hi"}).status_code == 200
    assert c.post("/monthly/note", json={"month": "bad", "key": "x"}).status_code == 400
    r = c.get("/export/monthly-impressions.xlsx?month=2026-11&buyer=Nobody")
    assert r.status_code == 200 and "Nobody" in r.headers["Content-Disposition"]


def test_pacing_flags_follow_laura_colors():
    row = monthly.ReportRow(partner="p", client="c", buyer="b", is_money=False,
                            monthly_goal=1000)
    # kiri 12/17: same monthly cutoffs (10% behind / 50% ahead); red when
    # the line is off pace overall too, blue when overall is on track.
    row.flight_on_pace = 10000
    for overall, color in ((9500, "off"), (5000, "far"), (16000, "far")):
        row.flight_served = overall
        for serve, flag in ((950, ""), (800, color), (300, color), (1400, ""),
                            (1600, color), (1800, color)):
            row.monthly_serve = serve
            assert row.flag == flag, (overall, serve)
    row.monthly_serve, row.note = 800, "Launched mid-month"
    assert row.flag == "mid"
    import products
    assert products.lookup("Amazon Premium CTV + Video Ads").abbreviation == "AV"


def test_cancelled_line_counts_in_a_month_it_ran(session):
    for name, oid, days in (("Ran Co", "801", nov_days(1, 10)), ("Never Co", "802", [])):
        c = Client(name=name, market="LMSD")
        session.add(c)
        session.flush()
        o = _order(session, c, oid, start=dt.date(2026, 11, 1), end=dt.date(2026, 11, 30),
                   monthly_impr=30_000, total_impr=30_000, served_per_day=1000, days=days)
        o.line_items[0].status = "Cancelled"
    session.flush()
    rows = {r.client: r for r in monthly.report(session, NOV)}
    assert "Never Co" not in rows
    assert rows["Ran Co"].monthly_serve == 10_000


def test_a_november_copy_frozen_before_the_rule_still_rebuilds(session, monkeypatch):
    from models import MonthlyReport
    monkeypatch.setattr(monthly, "_trainers", lambda: {})
    monthly.store(session, NOV, [], "old", "old", freeze=True)
    session.flush()
    assert session.get(MonthlyReport, NOV).frozen
    assert monthly.load_stored(session, NOV)[3] is False
    monthly.store(session, NOV, [], "new", "b2")
    session.flush()
    assert monthly.load_stored(session, NOV)[:2] == ("new", "b2")


def test_ppc_spend_on_an_old_line_goes_to_the_clients_ppc_row(session):
    """PR by the Book: RZ's PPC campaign still says line 123362, the line is
    129839 now, so the PPC row read $0 (Laura: $2,141)."""
    client = Client(name="PR by the Book", market="PR")
    session.add(client)
    session.flush()
    order = Order(client_id=client.id, external_order_id="51956", name="PR by the Book #51956",
                  order_type="Insertion Order", status="IO Live",
                  start_date=dt.date(2026, 5, 1), end_date=dt.date(2027, 3, 31), buyer="Hana Lee")
    session.add(order)
    session.flush()
    session.add(LineItem(order_id=order.id, external_id="129839", name="PPC", product="Pay-Per-Click Ads", pacing_type="click",
                         monthly_spend=2125, total_spend=23375, status="IO Live",
                         start_date=dt.date(2026, 5, 1), end_date=dt.date(2027, 3, 31)))
    for day in nov_days(1, 10):
        session.add(DailyDelivery(
            date=day, data_source="Google Ads Search", campaign_id="G1", strategy_id=f"G{day}",
            client_name="PR by the Book", external_order_id="51956", external_line_item_id="123362",
            product="PPC", impressions=500.0, clicks=10.0, cost=100.0, conversions=0.0))
        _stray(session, day, order_id="51956", line_id="123362", client="PR by the Book", imps=7.0,
               source="Google Ads Search YouTube")
    session.flush()
    rows = [r for r in monthly.report(session, NOV) if r.client == "PR by the Book"]
    money = [r for r in rows if r.is_money]
    assert len(money) == 1 and money[0].monthly_serve == 1000


def test_order_id_missing_its_last_digit_still_joins_the_line(session):
    """Wildwood: Meta came in as order 5521 (RZ dropped a digit off 55211),
    joined a stray copy of line 133912 and the real line read 0."""
    client = Client(name="Wake Magnet", market="Curtis")
    session.add(client)
    session.flush()
    order = _order(session, client, "55211", start=NOV, end=dt.date(2026, 11, 30),
                   monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    order.line_items[0].external_id = "133912"
    adopted = Client(name="Wake Magnet - Wildwood", market="Curtis")
    session.add(adopted)
    session.flush()
    stray = Order(client_id=adopted.id, external_order_id="5521", name="Wake Magnet # 5521",
                  order_type="Insertion Order", status="Unmatched")
    session.add(stray)
    session.flush()
    session.add(LineItem(order_id=stray.id, external_id="133912", name="Meta", product="Meta"))
    for day in nov_days(1, 10):
        _stray(session, day, order_id="5521", line_id="133912", client="Wake Magnet - Wildwood", imps=50.0)
    session.flush()
    rows = {r.client: r.monthly_serve for r in monthly.report(session, NOV)}
    assert rows["Wake Magnet"] == 500


def test_campaign_name_beats_the_feeds_client_name(session):
    """Stay Your Way: SA files Wichita's campaign under McPherson's name
    (one advertiser per domain); the line and RZ say Wichita."""
    wichita = Client(name="Stay Your Way Greater Wichita", market="Lockwood")
    mcp = Client(name="Stay Your Way McPherson KS", market="Lockwood")
    session.add_all([wichita, mcp])
    session.flush()
    _order(session, wichita, "53969", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    _order(session, mcp, "53466", start=NOV, end=dt.date(2026, 11, 30),
           monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    for day in nov_days(1, 10):
        _stray(session, day, order_id="53969", line_id="L53969", client="Stay Your Way McPherson KS",
               imps=30.0, source="StackAdapt",
               campaign_name="Stay Your Way Greater Wichita - CTV - 129829")
    session.flush()
    rows = {r.client: r.monthly_serve for r in monthly.report(session, NOV)}
    assert rows == {"Stay Your Way Greater Wichita": 300, "Stay Your Way McPherson KS": 0}


def test_pending_cancellation_is_still_live():
    assert monthly.counts_for_month("IO Live: Pending Cancellation")
    assert not monthly.is_cancelled("IO Live: Pending Cancellation")
    assert monthly.is_cancelled("Cancelled") and not monthly.counts_for_month("Cancelled")


def test_a_live_order_rz_still_types_rfp_counts(session):
    # Redding Kia 55012: typed Request for Proposal in RZ but IO Live and serving (kiri 12/21)
    client = Client(name="Redding Kia", market="Results Media Solutions Redding")
    session.add(client)
    session.flush()
    order = _order(session, client, "55012", start=dt.date(2026, 8, 14), end=dt.date(2027, 9, 30),
                   monthly_impr=150_000, total_impr=1_800_000, served_per_day=5_000,
                   days=nov_days())
    order.order_type = "Request for Proposal"
    rfp = Client(name="Never Sold", market="Results Media Solutions Redding")
    session.add(rfp)
    session.flush()
    pitch = _order(session, rfp, "55013", start=dt.date(2026, 11, 1), end=dt.date(2026, 11, 30),
                   monthly_impr=50_000, total_impr=50_000, served_per_day=0, days=[])
    pitch.order_type, pitch.status = "Request for Proposal", "RFP Pending"
    session.flush()
    rows = monthly.report(session, NOV)
    assert [r.client for r in rows] == ["Redding Kia"]
    assert rows[0].monthly_serve == pytest.approx(150_000)


def test_a_line_that_ran_counts_after_a_renewal_moves_the_order_dates(session):
    # Monday Motorbikes 57224: order now dated 12/14, line 140071 ran from 11/10
    client = Client(name="Monday Motorbikes", market="BlueC")
    session.add(client)
    session.flush()
    order = _order(session, client, "57224", start=dt.date(2026, 11, 10), end=dt.date(2027, 1, 10),
                   monthly_impr=400_000, total_impr=1_200_000, served_per_day=9_000,
                   days=nov_days(10, 30))
    order.start_date, order.end_date = dt.date(2026, 12, 14), dt.date(2026, 12, 20)
    session.flush()
    rows = monthly.report(session, NOV)
    assert len(rows) == 1 and rows[0].monthly_serve == pytest.approx(9_000 * 21)


def test_delivery_filed_under_another_order_id_joins_its_line(session):
    """NRF: LinkedIn line 139356 is on order 57067 but its campaign is named
    "#57076", so the delivery missed the line (impressions went to the
    impression row, spend to no row)."""
    client = Client(name="NRF", market="David James Group")
    session.add(client)
    session.flush()
    order = _order(session, client, "57067", start=NOV, end=dt.date(2026, 11, 30),
                   monthly_impr=1000, total_impr=1000, served_per_day=0.0, days=[])
    order.line_items[0].external_id = "139356"
    stub_client = Client(name="NRF LinkedIn", market="David James Group")
    session.add(stub_client)
    session.flush()
    stub = Order(client_id=stub_client.id, external_order_id="57076", name="NRF # 57076",
                 order_type="Insertion Order", status="Unmatched")
    session.add(stub)
    session.flush()
    session.add(LineItem(order_id=stub.id, external_id="139356", name="LinkedIn", product="LinkedIn"))
    for day in nov_days(1, 10):
        _stray(session, day, order_id="57076", line_id="139356", client="NRF", imps=40.0)
    session.flush()
    lines = {x["order"]: x["report_serve"] for x in monthly.why_batch(session, NOV, "NRF")}
    assert lines["57067"] == 400


def test_serve_under_an_adopted_client_name_goes_to_the_orders_client(session):
    """Save More: ended line 135965 served 24,814 in Nov filed under the
    adopted client "LMSD - Save More San Diego", which has no row."""
    client = Client(name="Local Media San Diego", market="Local Media San Diego")
    session.add(client)
    session.flush()
    order = _order(session, client, "55948", start=dt.date(2026, 10, 1), end=dt.date(2026, 11, 30),
                   monthly_impr=1000, total_impr=2000, served_per_day=0.0, days=[])
    session.add(LineItem(order_id=order.id, external_id="135965", name="Old", product="Display Ads",
                         monthly_impressions=1000, total_impressions=1000,
                         start_date=dt.date(2026, 9, 2), end_date=dt.date(2026, 10, 2)))
    adopted = Client(name="LMSD - Save More San Diego", market="Local Media San Diego")
    session.add(adopted)
    session.flush()
    session.add(Order(client_id=adopted.id, external_order_id="55948", name="LMSD - Save More",
                      order_type="Insertion Order", status="Unmatched"))
    for day in nov_days(1, 10):
        _stray(session, day, order_id="55948", line_id="135965",
               client="LMSD - Save More San Diego", imps=20.0, source="Adlib Database")
    session.flush()
    rows = {r.client: r.monthly_serve for r in monthly.report(session, NOV)}
    assert rows["Local Media San Diego"] == 200
