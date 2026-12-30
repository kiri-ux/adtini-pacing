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


ADLIB = "Adlib Database"


def test_adlib_days_before_the_export_are_filled_per_line():
    from ingest.rz_topup import plan_by_line
    stored = [s3(D2, 10000, name="Gallup CTV", client="Gallup", line="140572", campaign_id="c9")]
    rz_days = {D1: [rz("Gallup Balloon Rally -  CTV + Video - 140572", 3954, client="Gallup")],
               D2: [rz("Gallup Balloon Rally -  CTV + Video - 140572", 10422, client="Gallup")]}
    line_day = {(D2, "140572"): (10000.0, 0.0)}
    rows = plan_by_line(ADLIB, rz_days, stored, line_day)
    assert [(r["date"], r["impressions"]) for r in rows] == [(D1, 3954), (D2, 422)]
    assert rows[0]["external_line_item_id"] == "140572" and rows[0]["campaign_id"] == "c9"
    assert rows[0]["data_source"] == ADLIB and rows[0]["strategy_id"].startswith("rztop:")


def test_adlib_top_up_counts_the_lines_other_channels():
    from ingest.rz_topup import plan_by_line
    stored = [s3(D1, 5000, line="136979")]
    # RZ: 8,000 on the line across two campaigns; Meta already stored 3,000.
    rz_days = {D1: [rz("LMSD - 136979 - Mobile", 5000), rz("LMSD - 136979 - Mobile- Nov", 3000)]}
    assert plan_by_line(ADLIB, rz_days, stored, {(D1, "136979"): (8000.0, 0.0)}) == []


def test_adlib_top_up_skips_lines_adlib_never_stored():
    from ingest.rz_topup import plan_by_line
    rz_days = {D1: [rz("Someone Else - Meta - 111111", 9000)]}
    assert plan_by_line(ADLIB, rz_days, [s3(D1, 10, line="222222")], {}) == []


def test_line_of_takes_the_last_id():
    from ingest.rz_topup import line_of
    assert line_of("LMSD – MAGIC Secret Contest 2026 - 136979 - Mobile- Nov") == "136979"
    assert line_of("Goodwill Fall Shopper 2026 #56150 - 136588") == "136588"
    assert line_of("no id here") is None


def test_run_tops_up_adlib_from_the_channels_category():
    import contextlib

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from models import Base, DailyDelivery

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    class Client:
        def login(self):
            pass

        def call(self, method, path):
            if "/categories/46/" in path:
                return {"data": {"aaData": [{"category_metric_1632": "Gallup",
                                             "category_metric_309": "Gallup - CTV - 140572",
                                             "category_metric_310": "3000", "category_metric_311": "2"}]}}
            return {"data": {"aaData": []}}

    with Session(engine) as session:
        session.add(DailyDelivery(date=D1, data_source=ADLIB, campaign_id="c9", strategy_id="s",
                                  external_line_item_id="140572", impressions=1000, clicks=0,
                                  cost=5, conversions=0))
        session.add(DailyDelivery(date=D1, data_source=ADLIB, campaign_id="c9",
                                  strategy_id="rztop:line:140572", external_line_item_id="140572",
                                  impressions=777, clicks=0, cost=0, conversions=0))
        session.commit()

        @contextlib.contextmanager
        def scope():
            yield session
            session.commit()

        result = rz_topup.run(Client(), scope, start=D1, end=D1)
        got = session.execute(select(DailyDelivery.strategy_id, DailyDelivery.impressions)
                              .where(DailyDelivery.strategy_id.like("rztop:%"))).all()
    assert result.errors == 0
    assert got == [("rztop:line:140572", 2000)]


def test_adlib_top_up_never_lifts_a_client_day_past_rz():
    """Field of Dreams: RZ names the renewal's campaign with old line 133917,
    S3 files the same delivery under new line 139275."""
    from ingest.rz_topup import plan_by_line
    stored = [s3(D1, 5, client="Field Of Dreams", line="133917"),
              s3(D1, 6000, client="Field Of Dreams", line="139275")]
    rz_days = {D1: [rz("Field Of Dreams - Display - 133917", 6000, client="Field Of Dreams")]}
    line_day = {(D1, "133917"): (5.0, 0.0), (D1, "139275"): (6000.0, 0.0)}
    client_day = {(D1, "field of dreams"): 6005.0}
    assert plan_by_line(ADLIB, rz_days, stored, line_day, client_day) == []
    # A real shortfall on the client still fills, up to RZ's client total.
    client_day = {(D1, "field of dreams"): 4000.0}
    rows = plan_by_line(ADLIB, rz_days, stored, line_day, client_day)
    assert [r["impressions"] for r in rows] == [2000]


def test_one_row_per_line_tops_up_the_same_as_every_row():
    stored = [s3(D1, 100, cost=1.0), s3(D2, 300, cost=2.0, campaign_id="new"),
              s3(D2, 50, cost=0.5, campaign_id="small"), s3(D1, 10, line=None)]
    seen = {D1: [rz("x - 136588", 900)], D2: [rz("x - 136588", 1500)]}
    line_day = {(D1, "136588"): (100.0, 0.0), (D2, "136588"): (350.0, 0.0)}
    small = rz_topup.by_line_totals(iter(stored))
    assert len(small) == 1
    rows = rz_topup.plan_by_line("StackAdapt", seen, small, line_day)
    assert rows == rz_topup.plan_by_line("StackAdapt", seen, stored, line_day)
    assert [(r["impressions"], r["campaign_id"]) for r in rows] == [(800, "new"), (1150, "new")]
