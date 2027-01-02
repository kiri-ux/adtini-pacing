"""The details grid: one product, built the way the Details tab is kept by hand.

Run dates, a column per day of the flight, a row per strategy, then the
monthly and to-date running totals against even pacing - and the weekly
check that the Updates sheet records.
"""
from __future__ import annotations

import datetime as dt
import importlib
import os
import subprocess
import sys

import pytest


@pytest.fixture()
def site(tmp_path):
    url = f"sqlite:///{tmp_path}/details.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url},
        check=True,
        capture_output=True,
    )
    os.environ["DATABASE_URL"] = url
    os.environ["APP_PASSWORD"] = ""

    import config

    config.get_settings.cache_clear()
    import db as db_module

    importlib.reload(db_module)
    import views
    import details
    import app as app_module

    importlib.reload(views)
    importlib.reload(details)
    importlib.reload(app_module)

    from models import Client, DailyDelivery, LineItem, Order

    with db_module.session_scope() as session:
        client = Client(name="Forrest Design Group")
        session.add(client)
        session.flush()
        order = Order(
            client_id=client.id,
            external_order_id="51200",
            name="Forrest Design Group #51200",
            pacing_type="impression",
            order_type="Insertion Order",
            status="IO Live",
            start_date=dt.date(2026, 10, 13),
            end_date=dt.date(2026, 11, 11),
        )
        session.add(order)
        session.flush()
        display = LineItem(
            order_id=order.id, external_id="99001", name="Display",
            product="Display Ads", sort_order=0,
            monthly_impressions=450_000.0, total_impressions=450_000.0,
            goal_cpm=2.04, sold_strategies="Behavioral, Retargeting",
        )
        session.add(display)
        session.flush()

        for day in range(13, 27):
            session.add(
                DailyDelivery(
                    date=dt.date(2026, 10, day),
                    data_source="StackAdapt",
                    campaign_id="CMP-9",
                    strategy_id=f"S-{day}",
                    client_name="Forrest Design Group",
                    external_order_id="51200",
                    external_line_item_id="99001",
                    product="Display Ads",
                    strategy_name="Display - Behavioral",
                    strategy_type="Behavioral",
                    impressions=10_000.0,
                    clicks=20.0,
                    cost=20.4,
                )
            )
        ids = (order.id, display.id)

    app_module.app.config["TESTING"] = True
    return app_module, ids


def test_the_grid_runs_the_whole_flight(site):
    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    page = client.get(f"/orders/{order_id}/details/{li_id}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    # Opens on the month the data runs through.
    assert "13-Oct" in html and "31-Oct" in html and "11-Nov" not in html
    html = client.get(f"/orders/{order_id}/details/{li_id}?days=all").get_data(as_text=True)
    assert "13-Oct" in html and "11-Nov" in html
    assert 'title="Add strategy"' in html


def test_monthly_rows_start_again_on_the_first(site):
    import db as db_module
    import details

    _, (order_id, li_id) = site
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)

    assert len(d.dates) == 30
    # 14 days of 10,000 in October; the month row carries it, the to-date
    # row keeps going.
    assert d.month_actual[dt.date(2026, 10, 26)] == 140_000
    assert d.td_actual[dt.date(2026, 10, 26)] == 140_000
    # The to-date target reaches the sold total on the last day.
    assert d.td_target[dt.date(2026, 11, 11)] == pytest.approx(450_000)
    # Sold one month over 13 Oct to 11 Nov: its month is the flight, so the
    # month rows run on through 1 Nov like the to-date ones.
    assert d.month_target[dt.date(2026, 11, 1)] == pytest.approx(d.td_target[dt.date(2026, 11, 1)])
    assert d.month_actual[dt.date(2026, 10, 26)] == d.td_actual[dt.date(2026, 10, 26)]
    # The daily goal is what is left over the days left in the flight.
    assert d.day_target[dt.date(2026, 10, 13)] == pytest.approx(450_000 / 30)
    assert d.day_target[dt.date(2026, 10, 27)] == pytest.approx(
        (450_000 - 140_000) / 16
    )


def test_build_split_follows_the_setup_guide(site):
    """Retargeting takes 5% of the monthly goal; the rest goes to the others."""
    import db as db_module
    from models import StrategyTerms

    from models import DailyDelivery

    app_module, (order_id, li_id) = site
    # Nothing delivered yet, so the guide decides the split.
    with db_module.session_scope() as session:
        session.query(DailyDelivery).delete()
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    client.post(f"/orders/{order_id}/details/{li_id}/build")

    with db_module.session_scope() as session:
        terms = {
            t.label: t
            for t in session.query(StrategyTerms).filter_by(line_item_id=li_id)
        }
    assert set(terms) == {"D - Behavioral", "D - Retargeting"}
    assert terms["D - Retargeting"].monthly_target == pytest.approx(22_500)
    assert terms["D - Behavioral"].monthly_target == pytest.approx(427_500)
    assert terms["D - Behavioral"].rate == 2.04

    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "D - Behavioral" in html


def test_build_split_keeps_a_bought_strategy_that_is_not_running(site):
    """Only Behavioral is serving; the order also bought Retargeting."""
    import db as db_module
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    app_module.app.test_client().post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        terms = {
            t.match_key: t.monthly_target
            for t in session.query(StrategyTerms).filter_by(line_item_id=li_id)
        }
    assert terms == {
        "behavioral": pytest.approx(427_500),
        "retargeting": pytest.approx(22_500),
    }


def test_build_split_follows_serve_when_the_order_lists_none(site):
    import db as db_module
    from models import LineItem, StrategyTerms

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        session.get(LineItem, li_id).sold_strategies = None
    app_module.app.test_client().post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        terms = session.query(StrategyTerms).filter_by(line_item_id=li_id).all()
        assert [(t.match_key, t.monthly_target) for t in terms] == [
            ("behavioral", pytest.approx(450_000))
        ]


def test_draft_missing_splits_uses_the_order(site):
    import db as db_module
    import views
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        views.draft_missing_splits(session, as_of=dt.date(2026, 10, 26))
    with db_module.session_scope() as session:
        keys = {
            t.match_key
            for t in session.query(StrategyTerms).filter_by(line_item_id=li_id)
        }
    assert keys == {"behavioral", "retargeting"}


def test_a_bought_strategy_shows_before_it_runs(site):
    import details
    import db as db_module

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        rows = {e.label: e for e in d.elements}
    assert set(rows) == {"D - Behavioral", "D - Retargeting"}
    assert rows["D - Retargeting"].ordered and not rows["D - Retargeting"].running
    assert rows["D - Behavioral"].running

    html = app_module.app.test_client().get(
        f"/orders/{order_id}/details/{li_id}"
    ).get_data(as_text=True)
    assert "Last serve: n/a" in html
    assert "not sold" not in html


def test_ctv_and_video_splits_two_thirds_to_video():
    import details
    from models import LineItem

    item = LineItem(
        name="CTV + Video", product="CTV + Video Ads",
        monthly_impressions=90_000.0, total_impressions=270_000.0,
        goal_cpm=7.0, sold_strategies="Behavioral, Retargeting",
    )
    plan = {p.label: p for p in details.plan_split(item, money=False)}
    video = sum(p.monthly for label, p in plan.items() if label.startswith("V "))
    ctv = sum(p.monthly for label, p in plan.items() if label.startswith("CTV "))
    assert video == pytest.approx(60_000)
    assert ctv == pytest.approx(30_000)
    assert "CTV - Retargeting" not in plan
    # 5% of the product's 90K, not of the video half's 60K.
    assert plan["V - Retargeting"].monthly == pytest.approx(4_500)
    assert plan["CTV - Behavioral"].total == pytest.approx(90_000)


def test_weekly_check_snapshots_pacing_and_logs_the_optimization(site):
    import db as db_module
    from models import DayNote, WeeklyCheck

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(
        f"/orders/{order_id}/details/{li_id}/check",
        data={
            "checked_on": "2026-10-27",
            "author": "Kiri",
            "tracking_conversions": "yes",
            "optimizations": "excluded gaming app categories",
        },
    )

    with db_module.session_scope() as session:
        check = session.query(WeeklyCheck).one()
        assert check.to_date == 140_000
        assert check.ctr == pytest.approx(0.002)
        assert check.tracking_conversions is True
        note = session.query(DayNote).one()
        assert note.line_item_id == li_id
        assert note.date == dt.date(2026, 10, 27)

    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "excluded gaming app categories" in html
    assert "Tracking conversions - none reported" in html


def test_pages_are_served_from_memory_until_something_changes(site):
    """Rendered once; a save or a new file drops it."""
    import db as db_module
    import pagecache
    from models import IngestedFile, Order

    app_module, (order_id, li_id) = site
    app_module.app.config["TESTING"] = False
    app_module._warmer_started = True
    pagecache.clear()
    try:
        client = app_module.app.test_client()
        url = f"/orders/{order_id}"
        first = client.get(url).get_data(as_text=True)
        assert "Forrest Design Group #51200" in first

        # Changed underneath, with nothing posted: still the stored page.
        with db_module.session_scope() as session:
            session.get(Order, order_id).name = "Renamed #51200"
        assert client.get(url).get_data(as_text=True) == first

        # A new file lands: the stamp moves and the page is rebuilt.
        with db_module.session_scope() as session:
            session.add(IngestedFile(s3_key="orders/new.csv", kind="orders"))
        pagecache._stamp = None
        # The last copy is served at once, and a fresh one queued behind it.
        assert client.get(url).get_data(as_text=True) == first
        assert pagecache._wanted.get_nowait().startswith(url)
        refreshed = client.get(url, headers={pagecache.REFRESH_HEADER: "1"})
        assert "Renamed #51200" in refreshed.get_data(as_text=True)
        assert "Renamed #51200" in client.get(url).get_data(as_text=True)

        # Anything posted drops every stored page.
        with db_module.session_scope() as session:
            session.get(Order, order_id).name = "Again #51200"
        client.post(f"/orders/{order_id}/notes", data={"body": "x"})
        assert "Again #51200" in client.get(url).get_data(as_text=True)
    finally:
        app_module.app.config["TESTING"] = True
        pagecache.clear()


def test_a_dropped_connection_is_retried_once(site):
    """The database cutting the connection mid-page rebuilds it, not an error."""
    from sqlalchemy.exc import OperationalError

    import pagecache

    app_module, (order_id, li_id) = site
    app_module.app.config["TESTING"] = False
    app_module._warmer_started = True
    pagecache.clear()
    real = app_module.details.details_view
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("SELECT", {}, Exception("SSL SYSCALL error: EOF detected"))
        return real(*args, **kwargs)

    app_module.details.details_view = flaky
    try:
        page = app_module.app.test_client().get(f"/orders/{order_id}/details/{li_id}")
        assert page.status_code == 200
        assert len(calls) == 2
    finally:
        app_module.details.details_view = real
        app_module.app.config["TESTING"] = True
        pagecache.clear()


def test_budgeting_expand_loads_each_products_grid(site):
    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    page = client.get(f"/orders/{order_id}").get_data(as_text=True)
    assert f"/orders/{order_id}/budgeting" in page
    assert "13-Oct" not in page  # the grids come with the expand, not the page

    grids = client.get(f"/orders/{order_id}/budgeting").get_data(as_text=True)
    assert "13-Oct" in grids and "11-Nov" not in grids
    assert 'title="Add strategy"' in grids


def test_budgeting_folds_the_products_that_are_not_live(site):
    """kiri 1/2: every product is listed, and one that isn't live loads when it's opened."""
    import db as db_module
    from models import LineItem

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    url = f"/orders/{order_id}/budgeting"
    assert "foldprod" not in client.get(url).get_data(as_text=True)
    with db_module.session_scope() as db:
        db.get(LineItem, li_id).status = "IO Pending Launch: Element Missing"
    page = client.get(url).get_data(as_text=True)
    assert f'class="foldprod" data-src="{url}?line={li_id}"' in page
    assert "IO Pending Launch: Element Missing" in page and "13-Oct" not in page
    one = client.get(f"{url}?line={li_id}").get_data(as_text=True)
    assert "13-Oct" in one and "foldprod" not in one


def test_budgeting_expand_steps_through_the_months(site):
    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    grids = client.get(f"/orders/{order_id}/budgeting").get_data(as_text=True)
    assert 'data-q="month=2026-11"' in grids and "October 2026" in grids

    nov = client.get(f"/orders/{order_id}/budgeting?month=2026-11").get_data(as_text=True)
    assert "11-Nov" in nov and "13-Oct" not in nov
    assert 'data-q="month=2026-10"' in nov

    whole = client.get(f"/orders/{order_id}/budgeting?days=all").get_data(as_text=True)
    assert "13-Oct" in whole and "11-Nov" in whole


def test_strategy_targets_save_and_show_on_hover(site):
    import db as db_module
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        term = session.query(StrategyTerms).filter_by(label="D - Behavioral").one()
        tid = term.id

    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert f'name="st-{tid}-label"' in html and "<select" in html
    assert "Demo settings" in html

    client.post(f"/orders/{order_id}/strategies/save", data={
        f"st-{tid}-label": "D - Behavioral",
        f"st-{tid}-targets": "Home Improvement\nInterior Design\n",
    })
    with db_module.session_scope() as session:
        assert session.get(StrategyTerms, tid).targets == "Home Improvement\nInterior Design"

    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "<li>Home Improvement</li><li>Interior Design</li>" in html


def test_running_cpm_is_last_weeks_internal_cost_against_the_card(site):
    import db as db_module
    import details

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id, as_of=dt.date(2026, 10, 26))
        # 20.40 cost per 10,000 impressions every day = $2.04 CPM.
        assert d.run_cpm == pytest.approx(2.04)
        assert all(e.run_cpm == pytest.approx(2.04) for e in d.elements if e.impressions)
        # Display: starting $1.00, max $2.50 on the card.
        assert d.card is not None and d.card.max_cpm == 2.50

    html = app_module.app.test_client().get(
        f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "Run. CPM" in html and "$2.04" in html


def test_running_cpm_only_counts_the_window():
    pts = [(dt.date(2026, 11, 1), 1000, 3.0)] + [
        (dt.date(2026, 11, d), 1000, 1.5) for d in range(3, 10)
    ]
    # Nov 3-9 is the 7-day window ending Nov 9; Nov 1 drops out.
    assert details_mod().run_cpm(pts, dt.date(2026, 11, 9)) == pytest.approx(1.5)
    assert details_mod().run_cpm([], dt.date(2026, 11, 9)) is None


def details_mod():
    import details
    return details


def test_an_unmatched_line_links_to_a_strategy_and_unlinks(site):
    import details
    import db as db_module
    from models import DailyDelivery, StrategyTerms

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        session.add(
            DailyDelivery(
                date=dt.date(2026, 10, 20), data_source="StackAdapt",
                campaign_id="CMP-9", strategy_id="S-X",
                client_name="Forrest Design Group", external_order_id="51200",
                external_line_item_id="99001", product="Display Ads",
                strategy_name="Forrest Site Visitors Pool",
                impressions=3_000.0, clicks=1.0, cost=6.0,
            )
        )
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")

    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        loose = next(e for e in d.elements if e.feed_key)
        retarget = session.query(StrategyTerms).filter_by(
            line_item_id=li_id, match_key="retargeting"
        ).one().id
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "Link to" in html

    client.post(
        f"/orders/{order_id}/details/{li_id}/link",
        data={"key": loose.feed_key, "term": str(retarget)},
    )
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        rows = {e.label: e for e in d.elements}
        assert not any(e.feed_key for e in d.elements)
        assert rows["D - Retargeting"].to_date == pytest.approx(3_000)
        assert rows["D - Retargeting"].linked

    client.post(
        f"/orders/{order_id}/details/{li_id}/link",
        data={"unlink": str(retarget), "key": loose.feed_key},
    )
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        assert any(e.feed_key for e in d.elements)


def test_media_budget_after_a_cpm_change():
    import details

    # 100K sold, 40K served for $80 at $2.00; CPM moves to $2.50.
    assert details.media_budget(80.0, 100_000, 40_000, 2.50) == pytest.approx(230.0)
    assert details.media_budget(80.0, 100_000, 40_000, None) is None


def test_cpm_flag_says_ahead_or_behind_on_the_cpm():
    import details

    assert details.cpm_flag(2.40, 2.00, 80, 100) == "High CPM: $2.40 vs $2.00"
    assert details.cpm_flag(1.60, 2.00, 120, 100) == "Low CPM: $1.60 vs $2.00"
    assert details.cpm_flag(2.40, 2.00, 100, 100) is None
    assert details.cpm_flag(1.60, 2.00, 80, 100) is None


def test_the_grid_shows_media_cost(site):
    import details
    import db as db_module

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        behavioral = next(e for e in d.elements if e.label == "D - Behavioral")
    # 14 days x $20.40 served; 427.5K - 140K left at $2.04.
    assert behavioral.media_spent == pytest.approx(14 * 20.4)
    assert behavioral.media_budget == pytest.approx(14 * 20.4 + 287_500 * 2.04 / 1000)
    assert d.media_spent == pytest.approx(14 * 20.4)
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "Total Budg." in html


def test_the_morning_sweep_drafts_missing_splits(site):
    """The cron drafts what the Data page's button would, after a load."""
    import importlib.util
    import logging
    import pathlib

    import db as db_module
    from models import DailyDelivery, StrategyTerms

    _, (order_id, li_id) = site
    with db_module.session_scope() as session:
        session.query(DailyDelivery).delete()
    spec = importlib.util.spec_from_file_location(
        "ingest_script", pathlib.Path("scripts/ingest.py")
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    script.draft_splits(logging.getLogger("test"))
    script.draft_splits(logging.getLogger("test"))  # fills gaps only

    with db_module.session_scope() as session:
        terms = {
            t.match_key: t.monthly_target
            for t in session.query(StrategyTerms).filter_by(line_item_id=li_id)
        }
    assert terms == {
        "behavioral": pytest.approx(427_500),
        "retargeting": pytest.approx(22_500),
    }


def test_split_button_matches_what_is_serving(site):
    """Only Behavioral is serving, so the button's shares are 100 / 0."""
    import details
    import db as db_module

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        by_label = {e.label: e.strategy_id for e in d.elements if e.sold}
        live = d.live_shares
    assert live[by_label["D - Behavioral"]] == pytest.approx(100)
    assert live[by_label["D - Retargeting"]] == pytest.approx(0)

    # One CPM for every row: the % is the serve share, with no button.
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert 'class="pctlive"' in html
    assert "Match serving" not in html

    # Different CPMs: the % stays editable, and a mix that moves the
    # budget is flagged.
    from models import StrategyTerms
    with db_module.session_scope() as session:
        rates = {"D - Behavioral": 2.0, "D - Retargeting": 6.0}
        for t in session.query(StrategyTerms).filter_by(line_item_id=li_id):
            t.rate = rates.get(t.label, t.rate)
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert 'data-live="100.0"' in html
    assert "Match serving" in html
    assert "CPMs differ by strategy" in html


def test_serve_gap_shows_the_last_serve():
    import details

    as_of = dt.date(2026, 11, 6)
    never = details.GridRow(label="R")
    fresh = details.GridRow(label="B", by_date={dt.date(2026, 11, 5): 10.0})
    stale = details.GridRow(
        label="C", by_date={dt.date(2026, 11, 2): 10.0, dt.date(2026, 11, 4): 0.0}
    )
    assert never.serve_gap(as_of) == "n/a"
    assert fresh.serve_gap(as_of) is None
    assert stale.serve_gap(as_of) == "11/2"


def test_grid_names_the_dsp_lines_and_totals_the_rows(site):
    import details
    import db as db_module

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        behavioral = next(e for e in d.elements if e.label == "D - Behavioral")
        assert behavioral.feed_names == ["Display - Behavioral"]
        # Each row's impressions left at its own CPM, added up.
        assert d.media_budget == pytest.approx(
            14 * 20.4 + (287_500 + 22_500) * 2.04 / 1000
        )
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "Display - Behavioral" in html


def test_row_total_follows_the_product_total(site):
    """A total drafted when the flight was shorter must not make the row
    read as far ahead."""
    import details
    import db as db_module
    from models import LineItem, StrategyTerms

    app_module, (order_id, li_id) = site
    app_module.app.test_client().post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        item = session.get(LineItem, li_id)
        ratio = item.total_impressions / item.monthly_impressions
        for t in session.query(StrategyTerms).filter_by(line_item_id=li_id):
            t.total_target = t.monthly_target * ratio / 2  # stale, half length
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        behavioral = next(e for e in d.elements if e.label == "D - Behavioral")
        assert behavioral.total == pytest.approx(behavioral.monthly * ratio)


def test_a_save_drops_only_its_orders_pages():
    """A save on one order left every other order to rebuild on refresh."""
    import pagecache

    pagecache.clear()
    stamp = ("t", 1)
    a, b, table = (pagecache.key(p, stamp) for p in ("/orders/1?", "/orders/2/budgeting?", "/?"))
    for k in (a, b, table):
        pagecache.put(k, b"page")
    pagecache.edited(1)
    assert pagecache.get(pagecache.key("/orders/1?", stamp)) is None
    assert pagecache.get(pagecache.key("/?", stamp)) is None
    assert pagecache.get(pagecache.key("/orders/2/budgeting?", stamp)) == b"page"
    assert pagecache.stale("/orders/2/budgeting?") == b"page"
    # A page built before the save does not get stored after it.
    pagecache.put(a, b"old")
    assert pagecache.get(pagecache.key("/orders/1?", stamp)) is None
    pagecache.edited()
    assert pagecache.get(pagecache.key("/orders/2/budgeting?", stamp)) is None
    pagecache.clear()


def test_the_warmer_builds_the_pilot_buyers_orders(site):
    import db as db_module
    from models import Order

    app_module, (order_id, _) = site
    with db_module.session_scope() as session:
        order = session.get(Order, order_id)
        order.buyer, order.active, order.end_date = "Laura Ostrowski", True, None
    with app_module.app.test_request_context():
        assert f"/orders/{order_id}" in app_module._warm_paths()
        assert f"/orders/{order_id}" not in app_module._warm_paths(full=False)


def test_unsplit_strategies_show_their_share_of_the_goal(site):
    import details
    import db as db_module

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        rows = {e.label: e for e in d.elements}
        r = d.row
        assert not any(e.sold for e in d.elements)
        ret, beh = rows["D - Retargeting"], rows["D - Behavioral"]
        assert ret.monthly == pytest.approx(r.monthly_target * 0.05)
        assert ret.monthly + beh.monthly == pytest.approx(r.monthly_target)
        assert ret.rate == r.unit_cost
        assert ret.remaining == ret.total
        assert beh.remaining == pytest.approx(beh.total - beh.to_date)


def test_the_grid_shows_a_monthly_budget(site):
    app_module, (order_id, li_id) = site
    html = app_module.app.test_client().get(
        f"/orders/{order_id}/details/{li_id}"
    ).get_data(as_text=True)
    assert "Mon. Budg." in html


def test_a_matched_row_leads_with_the_dsp_line_and_an_icon(site):
    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert 'class="stricon"' in html
    assert '<span class="feedmain"><span title="Display - Behavioral">' in html
    assert 'class="strsel"' in html


def test_rows_on_an_order_with_no_strategies_share_the_goal_by_serve(site):
    import details
    import db as db_module
    from models import LineItem

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        session.get(LineItem, li_id).sold_strategies = None
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        served = [e for e in d.elements if e.to_date]
        assert served
        assert sum(e.monthly for e in served) == pytest.approx(d.row.monthly_target)
        whole = sum(e.to_date for e in served)
        for e in served:
            assert e.total == pytest.approx(d.row.total_target * e.to_date / whole)


def test_two_rows_with_the_same_targeting_do_not_both_count_the_serve(site):
    import details
    import db as db_module
    from sqlalchemy import select
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    app_module.app.test_client().post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        first = session.execute(
            select(StrategyTerms).where(StrategyTerms.line_item_id == li_id)
            .order_by(StrategyTerms.sort_order)
        ).scalars().first()
        session.add(StrategyTerms(
            order_id=first.order_id, line_item_id=li_id, label=first.label + " 2",
            targets=first.targets, match_key=first.match_key,
            monthly_target=first.monthly_target, total_target=first.total_target,
            rate=first.rate, sort_order=99,
        ))
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        sold = [e for e in d.elements if e.sold]
        assert sum(e.to_date for e in sold) == pytest.approx(d.row.to_date)


def test_a_split_row_can_be_removed_from_the_grid(site):
    import db as db_module
    from sqlalchemy import select
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert 'class="strdel"' in html
    with db_module.session_scope() as session:
        ids = session.execute(
            select(StrategyTerms.id).where(StrategyTerms.line_item_id == li_id)
        ).scalars().all()
    resp = client.post(f"/orders/{order_id}/strategies/{ids[0]}/delete",
                       data={"back_li": li_id})
    assert resp.status_code == 302 and f"/details/{li_id}" in resp.headers["Location"]
    with db_module.session_scope() as session:
        left = session.execute(
            select(StrategyTerms.id).where(StrategyTerms.line_item_id == li_id)
        ).scalars().all()
    assert ids[0] not in left and len(left) == len(ids) - 1


def test_a_duplicate_row_shows_as_unmatched(site):
    import details
    import db as db_module
    from sqlalchemy import select
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    app_module.app.test_client().post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        first = session.execute(
            select(StrategyTerms).where(StrategyTerms.line_item_id == li_id)
            .order_by(StrategyTerms.sort_order)
        ).scalars().first()
        session.add(StrategyTerms(
            order_id=first.order_id, line_item_id=li_id, label=first.label + " 2",
            targets=first.targets, match_key=first.match_key, sort_order=99,
            monthly_target=1.0, total_target=1.0,
        ))
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        dup = [e for e in d.elements if e.label.endswith(" 2")][0]
        assert dup.feed_names == []


def test_a_row_with_no_rate_uses_the_products(site):
    import details
    import db as db_module
    from sqlalchemy import select
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    app_module.app.test_client().post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        for t in session.execute(
            select(StrategyTerms).where(StrategyTerms.line_item_id == li_id)
        ).scalars():
            t.rate = None
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        sold = [e for e in d.elements if e.sold]
        assert sold and all(e.rate == d.row.unit_cost for e in sold)
        assert all(e.daily_budget for e in sold if e.daily)


def test_ad_spend_rows_show_their_budgets(site):
    import details
    import db as db_module
    from models import LineItem, Order

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        item = session.get(LineItem, li_id)
        item.pacing_type = "click"
        item.monthly_spend, item.total_spend = 1000.0, 3000.0
    with db_module.session_scope() as session:
        d = details.details_view(session, order_id, li_id)
        assert d.media_budget == d.row.total_target == 3000.0
        assert d.media_spent == d.row.to_date
        assert d.day_budget
        for e in d.elements:
            if e.total:
                assert e.media_budget == e.total


def test_switching_a_line_to_ad_spend_keeps_and_moves_its_goal(site):
    import db as db_module
    from models import LineItem

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        item = session.get(LineItem, li_id)
        item.monthly_spend, item.total_spend = 5000.0, 45000.0
    client = app_module.app.test_client()
    p = f"li-{li_id}-"
    # Drawn as impressions with blank boxes, switched to Ad spend.
    client.post(f"/orders/{order_id}/save", data={
        p + "name": "Meta", p + "pacing_type": "click",
        p + "monthly_impressions": "", p + "total_impressions": "", p + "goal_cpm": "",
    })
    with db_module.session_scope() as session:
        item = session.get(LineItem, li_id)
        assert (item.monthly_spend, item.total_spend) == (5000.0, 45000.0)
    # Typed into the impression boxes while switching: lands on spend.
    client.post(f"/orders/{order_id}/save", data={
        p + "name": "Meta", p + "pacing_type": "click",
        p + "monthly_impressions": "6,000", p + "total_impressions": "54,000",
    })
    with db_module.session_scope() as session:
        item = session.get(LineItem, li_id)
        assert (item.monthly_spend, item.total_spend) == (6000.0, 54000.0)
        assert item.pacing_type == "click"


def test_a_bare_targeting_name_next_to_a_named_one_drafts_one_row():
    import details
    from models import LineItem

    item = LineItem(
        name="Display", product="Display Ads",
        monthly_impressions=100_000.0, total_impressions=300_000.0, goal_cpm=7.0,
        sold_strategies="Behavioral, Behavioral - Home Improvement, Retargeting",
    )
    labels = [p.label for p in details.plan_split(item, money=False)]
    assert len(labels) == 2
    assert sum("Behavioral" in label for label in labels) == 1

    item.sold_strategies = "Keyword - Roofing, Keyword - Siding"
    assert len(details.plan_split(item, money=False)) == 2


def test_add_to_split_numbers_a_second_row_of_one_targeting(site):
    import db as db_module
    from sqlalchemy import select
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    form = {"line_item_id": li_id, "label": "D - Keyword", "split": "1"}
    client.post(f"/orders/{order_id}/strategies", data=form)
    client.post(f"/orders/{order_id}/strategies", data=form)
    with db_module.session_scope() as session:
        labels = set(session.execute(
            select(StrategyTerms.label).where(StrategyTerms.line_item_id == li_id)
        ).scalars())
    assert {"D - Keyword", "D - Keyword 2"} <= labels


def test_goal_cpm_is_the_starting_cpm_and_over_max_is_flagged():
    import ratecard
    assert ratecard.setup_cpm("Display Ads") == 1.00
    assert ratecard.setup_cpm("Social Mirror Ads") == 1.50
    assert ratecard.lookup("Social Mirror Ads").max_cpm == 3.00


def test_ctr_sits_under_each_strategy_row(site):
    app_module, (order_id, li_id) = site
    html = app_module.app.test_client().get(
        f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert '<th class="pin">CTR</th>' not in html
    assert " CTR</div>" in html
    assert 'clicks">' in html


def test_picking_ctv_plus_video_prices_each_row_at_its_half(site):
    import db as db_module
    import ratecard
    from models import LineItem, StrategyTerms

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    with db_module.session_scope() as session:
        session.add(StrategyTerms(order_id=order_id, line_item_id=li_id, label="Retargeting CTV", rate=5.0))
        session.add(StrategyTerms(order_id=order_id, line_item_id=li_id, label="Geo-Fencing Video", rate=5.0))
        cpm = session.get(LineItem, li_id).goal_cpm
    client.post(f"/orders/{order_id}/save", data={
        f"li-{li_id}-name": "Video", f"li-{li_id}-product": "CTV + Video Ads",
        f"li-{li_id}-goal_cpm": cpm or "",
    })
    with db_module.session_scope() as session:
        item = session.get(LineItem, li_id)
        assert item.product == "CTV + Video Ads"
        assert item.goal_cpm == ratecard.setup_cpm("CTV + Video Ads")
        rates = {t.label: t.rate for t in session.query(StrategyTerms).filter_by(line_item_id=li_id)}
    assert rates["Retargeting CTV"] == ratecard.setup_cpm("Connected TV Ads")
    assert rates["Geo-Fencing Video"] == ratecard.setup_cpm("Video Ads")


def test_pinned_page_shows_only_the_pinned_orders(site):
    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    empty = client.get("/pinned").get_data(as_text=True)
    assert "No pinned orders" in empty
    assert client.post(f"/pins/{order_id}", data={"on": "1"}).get_json() == {"pinned": True}
    assert client.get("/pins").get_json()["ids"] == [order_id]
    html = client.get("/pinned").get_data(as_text=True)
    assert f"/orders/{order_id}" in html
    assert "1 orders" in html
    assert "Last Edit" in html
    import db as db_module
    from models import DayNote
    with db_module.session_scope() as session:
        session.add(DayNote(order_id=order_id, date=dt.date(2026, 11, 20), body="Raised CPM", author="Laura"))
        session.add(DayNote(order_id=order_id, date=dt.date(2026, 11, 24), body="High CTR copy added: AI Display",
                            author="StackAdapt push"))
    html = client.get("/pinned").get_data(as_text=True)
    assert 'data-tip="High CTR copy added: AI Display · StackAdapt push">11/24<' in html
    assert "Last Edit" not in client.get("/").get_data(as_text=True)
    client.post(f"/pins/{order_id}", data={"on": "0"})
    assert client.get("/pins").get_json()["ids"] == []


def test_a_partial_newest_day_is_shown_but_not_paced_on(site):
    import db as db_module
    import details
    import views
    from models import DailyDelivery

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        assert views.partial_delivery_date(session) is None
        assert views.latest_delivery_date(session) == dt.date(2026, 10, 26)
        # The morning drop carries a sliver of the day before.
        session.add(DailyDelivery(
            date=dt.date(2026, 10, 27), data_source="StackAdapt",
            campaign_id="CMP-9", strategy_id="S-27",
            client_name="Forrest Design Group", external_order_id="51200",
            external_line_item_id="99001", product="Display Ads",
            strategy_name="Display - Behavioral", strategy_type="Behavioral",
            impressions=700.0, clicks=0.0, cost=1.4,
        ))
    with db_module.session_scope() as session:
        assert views.partial_delivery_date(session) == dt.date(2026, 10, 27)
        assert views.latest_delivery_date(session) == dt.date(2026, 10, 26)
        d = details.details_view(session, order_id, li_id)
        assert d.as_of == dt.date(2026, 10, 26)
        assert d.is_partial(dt.date(2026, 10, 27))
        assert not d.is_future(dt.date(2026, 10, 27))
    html = app_module.app.test_client().get(
        f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert 'data-tip="Partial day"' in html


def test_delivery_with_no_order_id_joins_on_its_line_item(site):
    import db as db_module
    import details
    from models import DailyDelivery

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        before = details.details_view(session, order_id, li_id).row.to_date
        # Renamed "Client - Product - line item ID": rZ drops the order id.
        session.add(DailyDelivery(
            date=dt.date(2026, 10, 27), data_source="StackAdapt",
            campaign_id="CMP-9", strategy_id="S-27",
            client_name="Forrest Design Group", external_order_id="",
            external_line_item_id="99001", product="Display Ads",
            strategy_name="Display - Behavioral", strategy_type="Behavioral",
            impressions=10_000.0, clicks=0.0, cost=20.4,
        ))
    with db_module.session_scope() as session:
        after = details.details_view(session, order_id, li_id).row.to_date
    assert after == before + 10_000.0


def test_a_renamed_beta_line_matches_on_its_trailing_number(site):
    import db as db_module
    import details
    import views
    from models import DailyDelivery, LineItem

    assert views.name_id_tail("test_Service One Credit Union #929975 - 458102") == "458102"
    assert views.name_id_tail("458102") is None
    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        session.get(LineItem, li_id).external_id = "Forrest Design Group #51200 - 458102"
    with db_module.session_scope() as session:
        before = details.details_view(session, order_id, li_id).row.to_date
        session.add(DailyDelivery(
            date=dt.date(2026, 10, 27), data_source="StackAdapt",
            campaign_id="CMP-9", strategy_id="S-27",
            client_name="Forrest Design Group", external_order_id="",
            external_line_item_id="Forrest Design Group - Display - 458102",
            product="Display Ads", strategy_name="Display - Behavioral",
            strategy_type="Behavioral", impressions=10_000.0, clicks=0.0, cost=20.4,
        ))
    with db_module.session_scope() as session:
        after = details.details_view(session, order_id, li_id).row.to_date
    assert after == before + 10_000.0


def test_a_renamed_strategy_stays_one_row(site):
    import db as db_module
    import details
    from models import DailyDelivery

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        before = [e.label for e in details.details_view(session, order_id, li_id).elements]
        session.add(DailyDelivery(
            date=dt.date(2026, 10, 27), data_source="StackAdapt",
            campaign_id="CMP-9", strategy_id="S-26",
            client_name="Forrest Design Group", external_order_id="51200",
            external_line_item_id="99001", product="Display Ads",
            strategy_name="test_Display - Behavioral", strategy_type="Behavioral",
            impressions=10_000.0, clicks=0.0, cost=20.4,
        ))
    with db_module.session_scope() as session:
        after = [e.label for e in details.details_view(session, order_id, li_id).elements]
    assert len(after) == len(before)


def test_campaigns_named_for_their_order_link_themselves(site):
    import db as db_module
    import views
    from models import CampaignLink, DailyDelivery

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        for day in (24, 25, 26):
            # Named for the order, but the feed carries no ids to join on.
            session.add(DailyDelivery(
                date=dt.date(2026, 10, day), data_source="Display Mobile Conquesting**",
                campaign_id="MC-77", strategy_id="S-MC",
                client_name="Someone Else", external_order_id="",
                external_line_item_id="Forrest Design Group #51200 Categories",
                campaign_name="Forrest Design Group #51200 Categories",
                product="Display", impressions=1_000.0, clicks=0.0, cost=2.0,
            ))
            # No order number and a client with nothing that fits: left alone.
            session.add(DailyDelivery(
                date=dt.date(2026, 10, day), data_source="Facebook & Instagram Targeting",
                campaign_id="FB-1", strategy_id="S-FB",
                client_name="Nobody", external_order_id="",
                external_line_item_id="Nobody - Meta", campaign_name="Nobody - Meta",
                product="Meta", impressions=1_000.0, clicks=0.0, cost=2.0,
            ))
    with db_module.session_scope() as session:
        assert views.auto_link_campaigns(session) == 1
        links = session.query(CampaignLink).all()
        assert [(l.campaign_id, l.line_item_id, l.linked_by) for l in links] == [
            ("MC-77", li_id, "auto (name)")]
        # Run again: nothing new.
        assert views.auto_link_campaigns(session) == 0


def test_lookalike_and_retargeting_draft_as_two_rows():
    import details
    from models import LineItem

    item = LineItem(
        name="Native Video", product="Native Video Ads",
        monthly_impressions=100_000.0, total_impressions=1_200_000.0, goal_cpm=2.0,
        sold_strategies="Behavioral, Content, Retargeting, Retargeting Lookalike",
    )
    plan = {p.label: p for p in details.plan_split(item, money=False)}
    assert set(plan) == {"NV - Behavioral", "NV - Content", "NV - Retargeting", "NV - Lookalike"}
    assert plan["NV - Retargeting"].monthly == pytest.approx(5_000)
    assert plan["NV - Lookalike"].monthly == pytest.approx(31_666.67, rel=1e-3)
    assert sum(p.monthly for p in plan.values()) == pytest.approx(100_000)


def test_saving_two_rows_under_one_name_keeps_both(site):
    import db as db_module
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/build")
    with db_module.session_scope() as session:
        rows = session.query(StrategyTerms).filter_by(line_item_id=li_id).all()
        assert len(rows) >= 2
        ids = [r.id for r in rows[:2]]
        first = rows[0].label

    response = client.post(f"/orders/{order_id}/strategies/save", data={
        f"st-{ids[0]}-label": first,
        f"st-{ids[1]}-label": first,
    })
    assert response.status_code == 302
    with db_module.session_scope() as session:
        labels = {session.get(StrategyTerms, i).label for i in ids}
    assert labels == {first, f"{first} 2"}


def test_short_label_drops_the_advertiser_prefix():
    from types import SimpleNamespace as NS

    import details

    item = NS(product="Display Ads", order=NS(client=NS(name="Keystone Altoona")))
    d = NS(item=item)
    short = lambda l: details.DetailsView.short_label(d, l)
    assert short("Keystone Payroll - Retargeting B2B Display") == "Retargeting B2B Display"
    assert short("Behavioral - Auto Intenders") == "Behavioral - Auto Intenders"
    item.order.client.name = "National Retail Federation"
    assert short("National Retail Federation (NRF) - Retargeting Native Video") == "Retargeting Native Video"
    item.order.client.name = "Acme"
    d.elements = [NS(label="NRF Org - Retargeting"), NS(label="NRF Org - Behavioral")]
    assert short("NRF Org - Behavioral") == "Behavioral"
    d.elements = []
    item.order.client.name = "DonorConnect- Envision Sight"
    assert short("Yes Idaho- Envision Sight - Keyword Social Mirror") == "Keyword Social Mirror"


def test_the_plus_adds_a_strategy_row_before_anything_serves(site):
    import db as db_module
    from models import DailyDelivery, StrategyTerms

    app_module, (order_id, li_id) = site
    with db_module.session_scope() as session:
        session.query(DailyDelivery).delete()
        session.query(StrategyTerms).filter_by(line_item_id=li_id).delete()
    client = app_module.app.test_client()
    url = f"/orders/{order_id}/details/{li_id}/link"
    client.post(url, data={"term": "new:Geo-Fencing"})
    client.post(url, data={"term": "new:Geo-Fencing"})
    with db_module.session_scope() as session:
        terms = sorted(session.query(StrategyTerms).filter_by(line_item_id=li_id),
                       key=lambda t: t.sort_order)
        rows = [(t.label, t.monthly_target, t.rate) for t in terms]
    assert rows[0][0] == "Geo-Fencing" and rows[0][1] == 450_000 and rows[0][2]
    assert rows[1][0] == "Geo-Fencing 2" and rows[1][1] is None


def test_a_high_ctr_copy_tags_its_original_row():
    import datetime as dt
    from types import SimpleNamespace as NS

    import details

    rows = [details.GridRow(label="NV - Retargeting Native Video",
                            feed_names=["National Retail Federation (NRF) - Retargeting Native Video · AdLib, StackAdapt"]),
            details.GridRow(label="NV - Retargeting Lookalike Native Video")]
    note = NS(author="StackAdapt push", date=dt.date(2026, 11, 23),
              body="Copy with High CTR inventory · Retargeting Native Video · Inventory · 3 US High CTR packages: "
                   "Copied to 3477401 with 3 High CTR packages, CPM +$0.25, rec caps and bid factors off, live.")
    details._mark_hc_copy(rows, note)
    assert rows[0].hc == {"copy_id": "3477401", "add": 0.25, "on": dt.date(2026, 11, 23), "budget": None}
    assert rows[1].hc is None


def test_a_short_high_ctr_note_still_tags_its_original_row():
    import datetime as dt
    from types import SimpleNamespace as NS

    import details

    rows = [details.GridRow(label="HHI Under $175K/Renters/First Time Home Buyers Behavioral Display"),
            details.GridRow(label="Retargeting Display")]
    note = NS(author="StackAdapt push", date=dt.date(2026, 11, 24),
              body="High CTR copy added: HHI Under $175K/Renters/First Time Home Buyers Behavioral Display")
    details._mark_hc_copy(rows, note)
    assert rows[0].hc == {"copy_id": None, "add": 0.5, "on": dt.date(2026, 11, 24), "budget": None}
    assert rows[1].hc is None


def test_a_short_high_ctr_note_carries_the_group_budget():
    import datetime as dt
    from types import SimpleNamespace as NS

    import details

    rows = [details.GridRow(label="AI Display")]
    note = NS(author="StackAdapt push", date=dt.date(2026, 11, 24),
              body="High CTR copy added: AI Display · Group budget +$430")
    details._mark_hc_copy(rows, note)
    assert rows[0].hc["budget"] == "430"


def test_a_slowed_row_keeps_what_it_served_in_its_goal():
    import datetime as dt
    from types import SimpleNamespace as NS

    import details

    as_of = dt.date(2026, 11, 24)
    old = {dt.date(2026, 10, d): 7000.0 for d in range(1, 31)}  # 210,000 before
    kw = details.GridRow(label="Keyword", to_date=210_010.0,
                         by_date={**old, as_of: 10.0})
    rt = details.GridRow(label="Retargeting", to_date=60_000.0,
                         by_date={as_of - dt.timedelta(days=i): 1000.0 for i in range(7)})
    row = NS(total_target=1_500_000.0, monthly_target=136_000.0, on_pace=500_000.0,
             daily_target=4500.0, unit_cost=1.0, total_budget=1500.0, prorated=False)
    details._follow_serve([kw, rt], row, as_of, False, as_of + dt.timedelta(days=1),
                          lambda *a: 0.0, lambda *a: 0.0)
    assert kw.total >= kw.to_date and rt.total >= rt.to_date
    assert abs(kw.total + rt.total - 1_500_000) < 1
    kw_pct = kw.to_date / kw.on_pace
    assert 0.9 < kw_pct < 1.1


def test_the_pause_button_flags_a_strategy_row(site):
    import db as db_module
    from models import StrategyTerms

    app_module, (order_id, li_id) = site
    client = app_module.app.test_client()
    client.post(f"/orders/{order_id}/details/{li_id}/link", data={"term": "new:Geo-Fencing"})
    with db_module.session_scope() as session:
        term = session.query(StrategyTerms).filter_by(line_item_id=li_id).first()
        sid = term.id
    client.post(f"/orders/{order_id}/strategies/{sid}/pause")
    with db_module.session_scope() as session:
        assert session.get(StrategyTerms, sid).paused
    html = client.get(f"/orders/{order_id}/details/{li_id}").get_data(as_text=True)
    assert "pausedrow" in html and 'aria-label="Unpause row"' in html
    client.post(f"/orders/{order_id}/strategies/{sid}/pause")
    with db_module.session_scope() as session:
        assert not session.get(StrategyTerms, sid).paused


def test_pausing_a_high_ctr_copy_drops_the_higher_cpm():
    import datetime as dt
    from types import SimpleNamespace as NS

    import details

    rows = [details.GridRow(label="AI B2B Display"), details.GridRow(label="Retargeting B2B Display")]
    for r in rows:
        details._mark_hc_copy([r], NS(author="StackAdapt push", date=dt.date(2026, 11, 24),
                                      body=f"High CTR copy added: {r.label}"))
    details._mark_hc_copy(rows, NS(author="StackAdapt push", date=dt.date(2026, 12, 22),
                                   body="Pause copy · AI B2B Display · Copy 0.05% vs original 0.11% since 11/24"))
    assert rows[0].hc is None
    assert rows[1].hc is not None


def test_the_deprecated_feed_shows_the_xandr_icon():
    from types import SimpleNamespace as NS

    import details

    d = details.DetailsView.__new__(details.DetailsView)
    d.item, d.view = NS(product="Display"), NS(order=NS(client=NS(name="Keystone Payroll")))
    name, icons = d.dsp_parts("AI B2B Display · *Display, Native, Video & OTT* (Deprecated)")
    assert icons == [("xandr", "Xandr")]


def test_xandr_sits_beside_stackadapt():
    from types import SimpleNamespace as NS

    import details

    d = details.DetailsView.__new__(details.DetailsView)
    d.item, d.view = NS(product="Display"), NS(order=NS(client=NS(name="Keystone Payroll")))
    name, icons = d.dsp_parts("AI B2B Display · *Display, Native, Video & OTT* (Deprecated), StackAdapt")
    assert name == "AI B2B Display"
    assert icons == [("xandr", "Xandr"), ("stackadapt", "StackAdapt")]


def test_a_small_row_on_a_line_far_ahead_still_gets_a_pacing_pct():
    import datetime as dt
    from types import SimpleNamespace as NS

    import details

    as_of = dt.date(2026, 12, 21)
    days = lambda n: {as_of - dt.timedelta(days=i): n for i in range(7)}
    big = details.GridRow(label="AI", to_date=2_558_000.0, by_date=days(4000.0))
    rt = details.GridRow(label="Retargeting", to_date=11_773.0, by_date=days(100.0))
    row = NS(total_target=2_600_000.0, monthly_target=100_000.0, on_pace=1_736_000.0,
             daily_target=2000.0, unit_cost=1.0, total_budget=2600.0, prorated=False)
    details._follow_serve([big, rt], row, as_of, False, as_of + dt.timedelta(days=1),
                          lambda *a: 0.0, lambda *a: 0.0)
    assert rt.on_pace and rt.pacing_pct is not None
