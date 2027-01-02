"""Summing delivery in the database instead of fetching every day of it.

The overview shows no daily figures, so adding them up in Python meant
pulling a third of a million rows to render a page of a hundred and fifty
orders. The database sums them in one row per line item instead.

The shortcut only holds while everything a line item ran falls inside its
flight, because the flight differs per line item and the database cannot
window it in the same pass. Delivery outside the flight has to go back to
the slow path, and these check that it does - a row that quietly counted
over-delivery from after its end date would read as on pace when it is not.
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import views
from models import Base, Client, DailyDelivery, LineItem, Order
from pacing.engine import compute_row

AS_OF = dt.date(2026, 9, 20)


def _build(session, *, flight_end: dt.date, delivery_days: list[dt.date]):
    client = Client(name="Acme")
    session.add(client)
    session.flush()
    order = Order(
        client_id=client.id,
        external_order_id="900",
        name="Acme #900",
        pacing_type="impression",
        order_type="Insertion Order",
        status="IO Live",
        start_date=dt.date(2026, 8, 1),
        end_date=flight_end,
    )
    session.add(order)
    session.flush()
    item = LineItem(
        order_id=order.id,
        external_id="7001",
        name="Display Ads",
        product="Display Ads",
        monthly_impressions=30_000.0,
        total_impressions=90_000.0,
        goal_cpm=2.5,
    )
    session.add(item)
    session.flush()
    for day in delivery_days:
        session.add(
            DailyDelivery(
                date=day,
                data_source="Display",
                campaign_id="CMP-1",
                strategy_id=f"S-{day}",
                client_name="Acme",
                external_order_id="900",
                external_line_item_id="7001",
                product="Display Ads",
                impressions=1_000.0,
                clicks=10.0,
                cost=2.5,
                conversions=1.0,
            )
        )
    session.flush()
    return order, item


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as handle:
        yield handle


def _both_ways(session, order, item):
    """The summed row and the day-by-day row, for comparison."""
    totals, spilled = views._totals_by_line_item(session, [item], AS_OF)
    daily = views._daily_by_line_item(session, [item])
    slow = compute_row(item, order, daily.get(item.id, []), AS_OF)
    fast = compute_row(
        item, order, daily.get(item.id, []), AS_OF, totals=totals.get(item.id)
    )
    return slow, fast, totals, spilled


def test_delivery_inside_the_flight_takes_the_fast_path(session):
    days = [dt.date(2026, 8, 1) + dt.timedelta(days=n) for n in range(40)]
    order, item = _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=days)

    slow, fast, totals, spilled = _both_ways(session, order, item)

    assert spilled == [], "nothing ran outside the flight"
    assert item.id in totals
    assert (fast.to_date, fast.month_to_date) == (slow.to_date, slow.month_to_date)
    assert (fast.impressions, fast.clicks, fast.cost) == (
        slow.impressions, slow.clicks, slow.cost
    )
    assert fast.pacing_pct == slow.pacing_pct


def test_delivery_past_the_end_date_goes_back_to_the_slow_path(session):
    """The case the shortcut cannot answer, and must not guess at.

    A campaign that kept running after its end date would otherwise have
    that over-delivery counted as if it were sold, reading as on pace.
    """
    days = [dt.date(2026, 8, 1) + dt.timedelta(days=n) for n in range(40)]
    order, item = _build(session, flight_end=dt.date(2026, 8, 20), delivery_days=days)

    slow, fast, totals, spilled = _both_ways(session, order, item)

    assert [s.id for s in spilled] == [item.id]
    assert item.id not in totals, "it must not be answered from the summed path"
    # 20 days inside the flight, not the 40 that ran.
    assert slow.to_date == 20_000
    assert slow.to_date < 40_000


def test_the_two_paths_agree_on_the_whole_overview(session):
    """Whatever route a row takes, the page reads the same."""
    days = [dt.date(2026, 8, 1) + dt.timedelta(days=n) for n in range(40)]
    _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=days)

    rows = views.overview(session, as_of=AS_OF)
    assert len(rows) == 1
    assert rows[0].total.to_date == 40_000
    assert rows[0].total.impressions == 40_000


def test_a_completed_product_still_counts_toward_the_orders_goal(session):
    """Live, paused and completed count (kiri 11/9); only pending is left out."""
    days = [dt.date(2026, 8, 1) + dt.timedelta(days=n) for n in range(40)]
    order, _ = _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=days)
    session.add(
        LineItem(
            order_id=order.id, external_id="7002", name="Search Ads",
            product="Search Ads", monthly_impressions=500_000.0,
            total_impressions=1_000_000.0, goal_cpm=5.0,
            start_date=dt.date(2026, 8, 1), end_date=dt.date(2026, 8, 31),
        )
    )
    session.flush()

    rows = views.overview(session, as_of=AS_OF)
    assert rows[0].total.total_target == 1_090_000


def test_a_pending_product_is_left_out_of_the_orders_goal(session):
    days = [dt.date(2026, 8, 1) + dt.timedelta(days=n) for n in range(40)]
    order, _ = _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=days)
    session.add(
        LineItem(
            order_id=order.id, external_id="7003", name="Meta", product="Meta Display & Video Ads",
            status="IO Pending Launch: Element(s) Missing",
            monthly_impressions=20_000.0, total_impressions=240_000.0, goal_cpm=3.5,
        )
    )
    session.flush()
    rows = views.overview(session, as_of=AS_OF)
    assert rows[0].total.total_target == 90_000


def test_ctr_compares_the_last_week_and_flags_stackadapt_under_adlib(session):
    order, item = _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=[])
    def add(day, source, clicks):
        session.add(DailyDelivery(
            date=day, data_source=source, campaign_id=source, strategy_id=f"{source}-{day}",
            client_name="Acme", external_order_id="900", external_line_item_id="7001",
            product="Display Ads", impressions=1_000.0, clicks=clicks,
        ))
    for n in range(14):
        day = AS_OF - dt.timedelta(days=n)
        # The last 7 days on StackAdapt at 0.2%, the 7 before on AdLib at 0.5%.
        add(day, "StackAdapt" if n < 7 else "Adlib Database", 2.0 if n < 7 else 5.0)
    session.flush()

    ctr = views.overview(session, as_of=AS_OF)[0].ctr
    assert ctr.last7 == pytest.approx(0.2)
    assert ctr.prior7 == pytest.approx(0.5)
    assert ctr.change == pytest.approx(-0.3)
    assert ctr.both and ctr.sa_under
    assert ctr.adlib_ctr == pytest.approx(0.5)
    assert ctr.stackadapt_ctr == pytest.approx(0.2)


def test_ctr_leaves_out_ctv_and_audio(session):
    order, item = _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=[])
    for ext, product in (("7002", "Connected TV Ads"), ("7003", "Online Audio Ads"),
                         ("7004", "CTV + Video Ads")):
        session.add(LineItem(
            order_id=order.id, external_id=ext, name=product, product=product,
            monthly_impressions=30_000.0, total_impressions=90_000.0, goal_cpm=20.0,
        ))
    session.flush()

    def add(li, feed, clicks):
        session.add(DailyDelivery(
            date=AS_OF, data_source="StackAdapt", campaign_id=f"{li}-{feed}",
            strategy_id=f"{li}-{feed}", client_name="Acme", external_order_id="900",
            external_line_item_id=li, product=feed, impressions=1_000.0, clicks=clicks,
        ))
    add("7001", "Display", 4.0)
    add("7002", "CTV", 50.0)
    add("7003", "Online Audio", 50.0)
    add("7004", "CTV", 50.0)    # the CTV half of CTV + Video
    add("7004", "Video", 2.0)   # the video half counts
    session.flush()

    ctr = views.overview(session, as_of=AS_OF)[0].ctr
    assert ctr.last7 == pytest.approx(0.3)


def test_a_finished_line_with_no_serve_on_record_is_left_out_of_the_total(session):
    """Keystone 26760: a 2022 line with its goal and none of its serve read
    the order's total as 47% beside a running line at 103%."""
    days = [dt.date(2026, 8, 1) + dt.timedelta(days=n) for n in range(40)]
    order, item = _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=days)
    session.add(LineItem(
        order_id=order.id, external_id="5001", name="Display Ads", product="Display Ads",
        status="IO Completed", start_date=dt.date(2022, 8, 4), end_date=dt.date(2026, 8, 20),
        monthly_impressions=100_000.0, total_impressions=2_800_000.0, goal_cpm=1.0,
    ))
    session.flush()
    session.expire_all()

    row = views.overview(session, as_of=AS_OF, include_ended=True)[0]
    assert row.total.total_target == 90_000


def test_team_initials_come_from_the_partner_sheet():
    import team
    t = team.team_for("7 Mountains PA State College", "Amin Vora")
    assert (t.buyer.initials, t.paid_media.initials) == ("AV", "HM")
    t = team.team_for("Some New Partner", "Jane Doe")
    assert t.buyer.name == "Jane Doe" and t.paid_media is None
    assert team.full_name("Renn", ["Renn Smith", "Amin Vora"]) == "Renn Smith"
    t = team.team_for("AGM Albuquerque")
    assert t.buyer.initials == "DR" and t.buyer.color
    assert team.team_for("Ampersand").paid_media.initials == "BB"


def test_only_the_people_who_run_the_orders_products_show():
    import team
    p = "7 Mountains PA State College"
    t = team.team_for(p, "Amin Vora", codes=["D"])
    assert t.buyer.initials == "AV" and t.paid_media is None
    t = team.team_for(p, "Amin Vora", codes=["PM", "PPC"])
    assert t.buyer is None and t.paid_media.initials == "HM"
    t = team.team_for(p, "Amin Vora", codes=["D", "PPC"])
    assert t.buyer and t.paid_media
    t = team.team_for(p, "Amin Vora", codes=["SM", "M"])
    assert t.buyer.initials == "AV" and t.paid_media is None
    t = team.team_for(p, "Amin Vora", codes=[])
    assert t.buyer and t.paid_media


def test_a_line_whose_serve_starts_weeks_late_is_partial():
    import datetime as dt
    from types import SimpleNamespace as NS

    import views

    rows = [NS(first_served=dt.date(2026, 3, 1), start_date=dt.date(2026, 1, 1),
               status="IO Live", state="running", end_date=dt.date(2026, 12, 31))]
    got = views.missing_serve(rows)
    assert got == (dt.date(2026, 1, 1), dt.date(2026, 2, 28))
    rows[0].first_served = dt.date(2026, 1, 5)
    assert views.missing_serve(rows) is None


def test_delivery_for_a_known_line_item_is_not_adopted_twice(session):
    """Rooterman 135309: rows with a blank order id but a line item id already
    on an order made a second, goal-less Unmatched order."""
    from orderbook import adopt_unmatched_delivery
    order, item = _build(session, flight_end=dt.date(2026, 10, 31), delivery_days=[])
    # An earlier run's duplicate, with only an auto push note on it.
    from models import DayNote
    dup = Order(client_id=order.client_id, name="Acme - Display - 7001", status="Unmatched",
                pacing_type="impression", order_type="Insertion Order")
    session.add(dup)
    session.flush()
    session.add(LineItem(order_id=dup.id, external_id="7001", name="Display", product="Display Ads"))
    session.add(DayNote(order_id=dup.id, date=AS_OF, body="High CTR copy added: AI", author="StackAdapt push"))
    session.add(DailyDelivery(
        date=AS_OF, data_source="StackAdapt", campaign_id="C9", strategy_id="S9",
        client_name="Acme", external_order_id=None, external_line_item_id="7001",
        order_level_name="Acme - Display - 7001", product="Display Ads", impressions=10.0,
    ))
    session.flush()

    result = adopt_unmatched_delivery(session)
    assert result.orders_added == 0 and result.orders_removed == 1
    assert session.query(Order).filter(Order.status == "Unmatched").count() == 0


def test_an_order_with_nothing_launched_is_not_behind():
    """Ask Me NC starts 3/1/27, with a line cancelled in November: it read
    0 of 1,422,186 and 100% behind in December."""
    import types
    def row(status, start, end):
        line = types.SimpleNamespace(
            id=1, external_id="1", product="Social Mirror Ads", status=status, start_date=start, end_date=end,
            monthly_impressions=222200.0, total_impressions=222200.0, goal_cpm=2.0, months_running=1,
            goal_cpm_source=None, restricted=False, pacing_type=None, label=None, name=None)
        return views.compute_row(line, types.SimpleNamespace(
            start_date=dt.date(2026, 11, 1), end_date=dt.date(2027, 3, 31), pacing_type="impression", client=None, status=status),
            [], dt.date(2026, 12, 31))
    rows = [row("Cancelled", dt.date(2026, 11, 1), dt.date(2026, 12, 31)),
            row("IO Pending Launch", dt.date(2027, 3, 1), dt.date(2027, 3, 31))]
    total = views.header_total(rows, "impression")
    assert total.total_target == 222200 and total.month_goal == 0 and total.month_pacing_pct is None
