import datetime as dt

from ingest import rz_topup
from ingest.rz_topup import plan

D1, D2 = dt.date(2026, 11, 1), dt.date(2026, 11, 2)
FB = "Facebook & Instagram Targeting"


def s3(day, imps, name="Goodwill Fall Shopper 2026 #56150 - 136588", client="Goodwill Fall Shopper 2026",
       cost=None, strategy="Goodwill - Cross Platform", line="136588", campaign_id="1202553"):
    return {
        "date": day, "campaign_id": campaign_id, "strategy_id": "s1", "impressions": imps,
        "clicks": 0, "cost": imps * 0.004 if cost is None else cost, "client_name": client,
        "campaign_name": name, "strategy_name": strategy, "external_line_item_id": line,
        "external_order_id": "56150", "product": "Meta", "business_unit": None,
        "order_level_name": None, "line_item_name": None, "strategy_type": None,
        "restricted": None, "campaign_start_date": None, "goal_cpm": None,
    }


def rz(name, imps, client="Goodwill Fall Shopper 2026", clicks=0):
    return {"name": name, "client": client, "imps": imps, "clicks": clicks}


def test_days_before_the_campaign_joined_the_export_are_filled_on_its_line():
    name = "Goodwill Fall Shopper 2026 #56150 - 136588"
    rows = plan(FB, {D1: [rz(name, 5000)], D2: [rz(name, 6000)]}, [s3(D2, 6000)])
    assert len(rows) == 1
    r = rows[0]
    assert (r["date"], r["impressions"], r["external_line_item_id"], r["campaign_id"]) == (D1, 5000, "136588", "1202553")
    assert r["cost"] == 20.0  # the campaign's own cost per impression
    assert r["strategy_id"].startswith("rztop:")


def test_a_day_stored_as_zero_gets_the_difference():
    name = "Goodwill Fall Shopper 2026 #56150 - 136588"
    rows = plan(FB, {D1: [rz(name, 3000)]}, [s3(D1, 0), s3(D2, 100)])
    assert [r["impressions"] for r in rows] == [3000]


def test_a_campaign_s3_never_had_lands_on_the_line_id_in_its_name():
    rows = plan("TikTok Ads", {D1: [rz("Goodwill Fall Shopper 2026 #56150 - 136590", 4363)]}, [])
    r = rows[0]
    assert (r["external_line_item_id"], r["external_order_id"], r["client_name"]) == ("136590", "56150", "Goodwill Fall Shopper 2026")


def test_never_lifts_a_client_day_past_rzs_total():
    # RZ names the campaign differently, but S3 already has the client's full day.
    rows = plan(FB, {D1: [rz("Renamed campaign - 136588", 5000)]}, [s3(D1, 5000)])
    assert rows == []


def test_linkedin_matches_on_the_strategy_name():
    stored = [s3(D2, 500, name="SWE Fast Forward #56696 - 138255", client="SWE", strategy="SWE - Retargeting LinkedIn", line="138255")]
    rows = plan("LinkedIn Targeting", {D1: [rz("SWE - Retargeting LinkedIn", 800, client="SWE")]}, stored)
    assert rows[0]["external_line_item_id"] == "138255"
    assert rows[0]["campaign_name"] == "SWE Fast Forward #56696 - 138255"


def test_rounding_sized_gaps_are_left_alone():
    name = "Goodwill Fall Shopper 2026 #56150 - 136588"
    assert plan(FB, {D1: [rz(name, 5010)]}, [s3(D1, 5000)]) == []


def test_window_is_last_month_through_yesterday():
    assert rz_topup.window(dt.date(2026, 12, 17)) == (dt.date(2026, 11, 1), dt.date(2026, 12, 16))


def test_run_replaces_old_top_ups_and_skips_a_source_rz_failed_on():
    import contextlib

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from models import Base, DailyDelivery

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    name = "Goodwill Fall Shopper 2026 #56150 - 136590"

    class Client:
        def login(self):
            pass

        def call(self, method, path):
            if "/services/39/" in path:
                raise RuntimeError("RZ down")
            if "/services/282/" in path and "2026-11-01" in path:
                return {"data": {"aaData": [{"campaign_name": name, "client_name": "Goodwill",
                                             "ImpressionCount": "4000", "ClickCount": "3"}]}}
            return {"data": {"aaData": []}}

    with Session(engine) as session:
        old = dict(date=D1, data_source="TikTok Ads", campaign_id="x", impressions=999,
                   clicks=0, cost=0, conversions=0)
        session.add(DailyDelivery(strategy_id="rztop:stale", **old))
        session.add(DailyDelivery(date=D1, data_source=FB, campaign_id="y", strategy_id="rztop:keep",
                                  impressions=5, clicks=0, cost=0, conversions=0))
        session.commit()

        @contextlib.contextmanager
        def scope():
            yield session
            session.commit()

        result = rz_topup.run(Client(), scope, start=D1, end=D1)
        got = session.execute(select(DailyDelivery.data_source, DailyDelivery.strategy_id,
                                     DailyDelivery.impressions, DailyDelivery.external_line_item_id)).all()
    assert result.errors == 1
    assert sorted(got) == sorted([
        (FB, "rztop:keep", 5, None),  # Meta failed, so its old top-up stays
        ("TikTok Ads", rz_topup.name_key("rztop", name), 4000, "136590"),
    ])
