"""Reading the `orders*` export, which is a flattened join and shows it."""
from __future__ import annotations

import datetime as dt
import os
import io

import pandas as pd
import pytest

from ingest.loader import DELIVERY, ORDERS, classify
from ingest.orders import match_columns, normalize, simplify, strip_html
from orderbook import retail_cpm


def csv(text: str) -> pd.DataFrame:
    return pd.read_csv(io.StringIO(text), dtype=str, low_memory=False)


HEAD = (
    "client_business_unit,orders_status,client,orders_id,product,id,status,"
    "orders_start_date,start_date,start_date,end_date,orders_end_date,"
    "monthly_campaign_impressions,total_campaign_impressions,"
    "total_campaign_impressions,total_campaign_budget,campaign_manager,order_type"
)


def line(**over) -> str:
    v = {
        "bu": "7 Mountains KY", "ostatus": "Approved", "client": "Service One",
        "oid": '"<a href=""/client/iotool/dist/#/items/viewOrder/52753"">52753</a>"',
        "product": "Display",
        "id": '"<a href=""/client/iotool/dist/#/items/viewLineItem/126397"">126397</a>"',
        "status": "Approved", "ostart": "2026-08-13 21:00:00", "start": "",
        "start2": "2026-08-13 21:00:00", "end": "2026-12-31 21:00:00",
        "oend": "2026-12-31 21:00:00", "monthly": "100000", "total": "",
        "total2": "700000", "budget": "3500.00",
        "manager": "Lauren Smith (lauren@vicimediainc.com)", "otype": "Insertion Order",
    }
    v.update(over)
    return ",".join(str(v[k]) for k in v)


# --- routing ---------------------------------------------------------------
def test_files_are_routed_by_their_filename():
    assert classify("orders/client-serve_20260921_1202_0.csv") == DELIVERY
    assert classify("orders/orders-db-inno_20260921_1853_0.csv") == ORDERS
    assert classify("orders/orders-db-conquest_20260921_1853_0.csv.zip") == ORDERS


def test_an_unrecognised_file_is_skipped_not_guessed_at():
    assert classify("orders/something-new_20260921.csv") is None


# --- the export's quirks ---------------------------------------------------
def test_ids_arrive_wrapped_in_html():
    assert strip_html('<a href="/x/viewOrder/2873">2873</a>') == "2873"
    assert strip_html("2873") == "2873"
    assert strip_html(None) is None


def test_repeated_headers_collapse_to_one_field():
    """`start_date` appears twice and pandas suffixes the second."""
    assert simplify("start_date") == simplify("start_date.1") == "startdate"


def test_a_field_reads_every_copy_of_its_column():
    mapped, _ = match_columns(
        ["client", "orders_id", "start_date", "start_date.1", "orders_start_date"]
    )
    assert mapped["start_date"] == ["start_date", "start_date.1"]


def test_the_orders_flight_and_the_lines_own_are_different_columns():
    """They were read as one field with the order's copy preferred, so every
    line item stored the order's dates. A Display line that ran March to May
    read as running the order's nineteen months - and its daily target, its
    days left and whether it had finished at all came out of that."""
    mapped, _ = match_columns(
        ["client", "orders_id", "orders_start_date", "start_date",
         "end_date", "orders_end_date"]
    )
    assert mapped["order_start_date"] == ["orders_start_date"]
    assert mapped["order_end_date"] == ["orders_end_date"]
    assert mapped["start_date"] == ["start_date"]
    assert mapped["end_date"] == ["end_date"]


def test_a_line_item_keeps_its_own_flight():
    from models import LineItem, Order

    head = (
        "client,orders_id,product,id,status,orders_start_date,orders_end_date,"
        "start_date,end_date,monthly_campaign_impressions,order_type"
    )
    row = (
        "Ram Jack,44807,Display Ads,101789,IO Complete,"
        "2025-03-01 00:00:00,2026-09-30 00:00:00,"
        "2025-03-01 00:00:00,2025-05-31 00:00:00,175000,Insertion Order"
    )
    with _loaded(normalize(csv(head + "\n" + row))) as session:
        order = session.query(Order).one()
        item = session.query(LineItem).one()
        assert order.end_date == dt.date(2026, 9, 30)
        assert item.end_date == dt.date(2025, 5, 31)


def test_an_export_with_only_the_orders_flight_still_dates_the_order():
    from models import LineItem, Order

    head = (
        "client,orders_id,product,id,orders_start_date,orders_end_date,order_type"
    )
    row = (
        "Ram Jack,44807,Display Ads,101789,"
        "2025-03-01 00:00:00,2026-09-30 00:00:00,Insertion Order"
    )
    with _loaded(normalize(csv(head + "\n" + row))) as session:
        assert session.query(Order).one().end_date == dt.date(2026, 9, 30)
        # Nothing of its own, so it runs the order's - worked out at read
        # time rather than copied in, so the day the order moves it moves.
        assert session.query(LineItem).one().end_date is None


def test_the_value_is_taken_from_whichever_copy_has_it():
    """`start_date` is blank and `start_date.1` carries the date."""
    out = normalize(csv(HEAD + "\n" + line())).rows
    assert out.iloc[0]["start_date"] == dt.date(2026, 8, 13)
    assert out.iloc[0]["total_impressions"] == 700000


def test_dates_drop_the_time_the_export_carries():
    out = normalize(csv(HEAD + "\n" + line())).rows
    assert out.iloc[0]["end_date"] == dt.date(2026, 12, 31)


def test_the_buyer_loses_their_email():
    out = normalize(csv(HEAD + "\n" + line())).rows
    assert out.iloc[0]["buyer"] == "Lauren Smith"


def test_the_join_repeats_rows_and_they_collapse():
    """One line item arriving many times is one line item."""
    out = normalize(csv(HEAD + "\n" + line() + "\n" + line() + "\n" + line())).rows
    assert len(out) == 1


def test_two_line_items_on_one_order_stay_two():
    second = line(id='"<a href=""/x/viewLineItem/126398"">126398</a>"', product="CTV")
    out = normalize(csv(HEAD + "\n" + line() + "\n" + second)).rows
    assert len(out) == 2
    assert set(out["external_line_item_id"]) == {"126397", "126398"}


def test_a_cancelled_order_is_kept():
    """It may have run before it was cancelled, so it is not dropped here."""
    out = normalize(csv(HEAD + "\n" + line(ostatus="Cancelled", status="Cancelled"))).rows
    assert len(out) == 1
    assert out.iloc[0]["status"] == "Cancelled"


def test_unrecognised_columns_are_reported_not_silently_dropped():
    frame = normalize(csv(HEAD + ",brand_new_column\n" + line() + ",x"))
    assert "brand_new_column" in frame.unmapped
    assert "brand_new_column" in frame.unmapped_note


def test_a_file_with_no_client_column_is_an_error():
    with pytest.raises(ValueError, match="client_name"):
        normalize(csv("orders_id,product\n1,Display"))


def test_money_survives_its_formatting():
    from ingest.orders import _money

    assert _money("$23,814.00") == 23814.0
    assert _money("(1,234)") == -1234.0
    assert _money("—") is None
    assert _money("") is None


# --- deriving the rate -----------------------------------------------------
def test_retail_cpm_comes_from_budget_and_impressions():
    """What the client is billed - used for margin, never for pacing."""
    assert retail_cpm(3500.0, 700000.0) == 5.0
    assert retail_cpm(None, 700000.0) is None
    assert retail_cpm(3500.0, 0) is None


# --- schema ----------------------------------------------------------------
def test_the_app_never_builds_its_own_schema():
    """`create_all` creates missing tables but never alters existing ones.

    Running it against a live database leaves columns added later off and
    every query for one then fails - which is exactly what took the first
    deploy down. Alembic owns the schema; nothing in the request path may
    touch it.
    """
    import ast
    import pathlib

    banned = {"create_all", "init_db"}
    for name in ("app.py", "scripts/ingest.py", "views.py", "orderbook.py"):
        tree = ast.parse(pathlib.Path(name).read_text())
        called = {
            node.func.attr if isinstance(node.func, ast.Attribute) else
            getattr(node.func, "id", None)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
        }
        assert not (called & banned), f"{name} must not build the schema"


def test_a_migrated_database_can_take_a_bulk_insert(tmp_path):
    """Regression: the frozen baseline dropped `updated_at`'s server default.

    The ingest inserts in bulk without setting it, so every row failed NOT
    NULL on a freshly migrated database - which no unit test touched, because
    they all build the schema from the models instead.
    """
    import datetime as dt
    import subprocess
    import sys

    url = f"sqlite:///{tmp_path}/m.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url}, check=True, capture_output=True,
    )

    from sqlalchemy import create_engine, insert, select
    from models import DailyDelivery

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            insert(DailyDelivery.__table__).values(
                date=dt.date(2026, 9, 1), data_source="x", campaign_id="1",
                strategy_id="1", impressions=1.0, clicks=0.0, cost=0.0,
                conversions=0.0, viewthroughs=0.0, click_conversions=0.0,
            )
        )
        stored = conn.execute(select(DailyDelivery.__table__)).first()
    assert stored.updated_at is not None


def test_the_sweep_does_not_run_inside_the_web_worker():
    """Render restarted the instance for exceeding its memory limit.

    A sweep is minutes of work and a couple of hundred megabytes. Run inside
    the request it took the whole service down, so the route must hand it to
    another process and return - never call the loader itself.
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("app.py").read_text())
    route = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "data_page"
    )
    called = {
        node.func.attr for node in ast.walk(route)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "run" not in called, "data_page must not run the sweep in-request"


def test_the_ingest_script_actually_runs(tmp_path):
    """It is the cron job's entrypoint and nothing imported it.

    Python puts the script's own directory on sys.path rather than the
    working directory, so `python scripts/ingest.py` could not see the app
    beside it - and the script still imported a function deleted two commits
    earlier. Both only show up by running it, which nothing did.
    """
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "scripts/ingest.py"],
        capture_output=True,
        text=True,
        timeout=120,
        env={
            **os.environ,
            "DATABASE_URL": f"sqlite:///{tmp_path}/m.db",
            # Deliberately unusable, so the run reaches the S3 call and stops
            # there rather than touching a real bucket.
            "AWS_ACCESS_KEY_ID": "test",
            "AWS_SECRET_ACCESS_KEY": "test",
        },
    )
    output = result.stdout + result.stderr
    assert "ModuleNotFoundError" not in output, output[-600:]
    assert "ImportError" not in output, output[-600:]
    assert "sweep starting" in output


def _client(tmp_path):
    import importlib
    import subprocess
    import sys

    url = f"sqlite:///{tmp_path}/m.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url}, check=True, capture_output=True,
    )
    os.environ["DATABASE_URL"] = url
    import config

    config.get_settings.cache_clear()
    import db as db_module

    importlib.reload(db_module)
    import app as application

    importlib.reload(application)
    application.SWEEP_LOCK.unlink(missing_ok=True)
    return application, application.app.test_client()


def test_an_action_redirects_so_a_refresh_does_not_repeat_it(tmp_path):
    """The page tells you to refresh, and refreshing re-posted the form.

    Accepting the browser's resubmission prompt would have started a second
    sweep on top of the first - two ingests plus the worker, back over the
    memory limit.
    """
    _, client = _client(tmp_path)
    response = client.post("/data", data={"action": "ingest"})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/data")
    assert client.get("/data").status_code == 200


def test_a_second_sweep_is_refused_while_one_is_running(tmp_path):
    import subprocess
    import sys

    application, client = _client(tmp_path)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        application.SWEEP_LOCK.write_text(str(holder.pid))
        assert application._sweep_running()
        body = client.post(
            "/data", data={"action": "ingest"}, follow_redirects=True
        ).data.decode()
        assert "already running" in body
    finally:
        holder.kill()
        holder.wait()
    # A pid that has gone is not a running sweep, so a stale lock from a
    # container restart does not wedge the button forever.
    assert not application._sweep_running()


def test_each_file_commits_on_its_own(tmp_path):
    """The sweep ran in one transaction that committed only at the end.

    So nothing appeared until it finished - on a page that tells you to
    refresh to watch files arrive - and a restart rolled back every file
    including the log rows that make the next run skip them, which meant the
    sweep was not resumable despite being described as such.
    """
    import importlib
    import subprocess
    import sys
    from unittest import mock

    from sqlalchemy import func, select

    url = f"sqlite:///{tmp_path}/m.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url}, check=True, capture_output=True,
    )
    os.environ["DATABASE_URL"] = url
    import config

    config.get_settings.cache_clear()
    import db as db_module

    importlib.reload(db_module)
    from ingest import loader, s3

    importlib.reload(loader)
    from models import IngestedFile, Order

    good = s3.S3Object(key="orders/orders-a.csv", etag="1", size=10)
    bad = s3.S3Object(key="orders/orders-b.csv", etag="2", size=10)
    sample = str(tmp_path / "orders.csv")
    with open(sample, "w") as handle:
        handle.write(HEAD + "\n" + line())

    def fetch(key, bucket=None):
        if key.endswith("orders-b.csv"):
            raise RuntimeError("boom")
        return sample

    with mock.patch.object(s3, "list_objects", return_value=[good, bad]), \
         mock.patch.object(s3, "fetch_csv_file", side_effect=fetch):
        result = loader.run()

    with db_module.session_scope() as session:
        statuses = dict(
            session.execute(select(IngestedFile.s3_key, IngestedFile.status)).all()
        )
        orders = session.execute(select(func.count()).select_from(Order)).scalar()

    # The file that loaded is durable even though a later one blew up.
    assert orders == 1
    assert statuses["orders/orders-a.csv"] == "ok"
    assert statuses["orders/orders-b.csv"] == "error"
    assert result.errors

    # And because its log row committed, a second run skips it.
    with mock.patch.object(s3, "list_objects", return_value=[good]), \
         mock.patch.object(s3, "fetch_csv_file", side_effect=fetch):
        again = loader.run()
    assert again.files_skipped == 1


def test_the_total_impressions_column_is_not_a_total():
    """It carries 0.999999999999 on every row in the real exports.

    Read straight through it made every sold total 1, which put a $0.00
    budget and a meaningless pacing percent on every impression order. The
    real total is the monthly figure over the months the line item runs -
    which is what the hand-kept sheet computes as well.
    """
    head = (
        "client,orders_id,id,product,orders_start_date,orders_end_date,"
        "monthly_campaign_impressions,total_campaign_impressions,months_running,"
        "order_type,orders_status"
    )
    body = (
        "W&L Subaru,14885,27919,Meta Display & Video Ads,2020-08-10 21:00:00,"
        "2026-12-31 22:00:00,60000,0.999999999999,70,Insertion Order,IO Live"
    )
    row = normalize(csv(head + "\n" + body)).rows.iloc[0]
    assert row["monthly_impressions"] == 60_000
    assert row["months_running"] == 70
    assert row["total_impressions"] == 4_200_000


def test_a_believable_total_is_kept_as_it_is():
    """Only a figure smaller than the monthly one is rejected as not a total."""
    head = (
        "client,orders_id,id,product,monthly_campaign_impressions,"
        "total_campaign_impressions,months_running"
    )
    row = normalize(csv(head + "\nAcme,1,2,Display Ads,60000,500000,70")).rows.iloc[0]
    assert row["total_impressions"] == 500_000


def test_months_running_is_not_the_client_tenure():
    """`client_months_running` is how long they have been a client - 140 for
    an order whose own line ran 70."""
    head = (
        "client,orders_id,id,product,monthly_campaign_impressions,"
        "months_running,client_months_running"
    )
    frame = normalize(csv(head + "\nAcme,1,2,Display Ads,60000,70,140"))
    assert frame.rows.iloc[0]["months_running"] == 70
    assert "client_months_running" in frame.unmapped


def test_a_single_file_can_be_loaded_on_its_own(tmp_path):
    """5.7GB of bulk exports should not stand between you and testing one
    campaign."""
    import importlib
    import subprocess
    import sys
    from unittest import mock

    url = f"sqlite:///{tmp_path}/m.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url}, check=True, capture_output=True,
    )
    os.environ["DATABASE_URL"] = url
    import config

    config.get_settings.cache_clear()
    import db as db_module

    importlib.reload(db_module)
    from ingest import loader, s3

    importlib.reload(loader)

    # A fresh file per fetch: the loader owns what it downloads and deletes
    # it afterwards, so handing it the same path twice would not work.
    counter = {"n": 0}

    def fetch(key, bucket=None):
        counter["n"] += 1
        path = tmp_path / f"orders-{counter['n']}.csv"
        path.write_text(HEAD + "\n" + line())
        return str(path)

    wanted = s3.S3Object(key="orders/orders-db-anne_1.csv", etag="a", size=10)
    huge = s3.S3Object(key="orders/orders-db-all-1_1.csv", etag="b", size=800_000_000)

    with mock.patch.object(s3, "list_objects", return_value=[wanted, huge]), \
         mock.patch.object(s3, "fetch_csv_file", side_effect=fetch):
        picked = loader.run(only=wanted.key)
    assert picked.orders_loaded == 1
    assert picked.files_seen == 2
    assert not picked.errors

    # And a sweep with a size limit leaves the bulk export alone.
    with mock.patch.object(s3, "list_objects", return_value=[wanted, huge]), \
         mock.patch.object(s3, "fetch_csv_file", side_effect=fetch):
        swept = loader.run(force=True, max_bytes=50_000_000)
    assert swept.files_too_big == 1
    assert swept.orders_loaded == 1
    assert not swept.errors


def test_asking_for_a_file_that_is_not_there_says_so():
    from unittest import mock

    from ingest import loader, s3

    with mock.patch.object(s3, "list_objects", return_value=[]):
        result = loader.run(only="orders/nope.csv")
    assert result.errors
    assert "no such file" in result.errors[0]


# --- blanks must arrive as blanks ------------------------------------------
# A column is only float64 when some row fills it, so a single-row fixture
# with a blank gives an all-object column and misses this entirely. Two rows,
# one full and one blank, is the shape the real export has.
MIXED = "\n".join([
    HEAD,
    line(),
    line(
        id='"<a href=""/x/viewLineItem/999"">999</a>"',
        monthly="", total2="", budget="",
    ),
])


def test_a_blank_number_reaches_the_order_book_as_none_not_nan():
    """The bug that made every goal on the overview read "nan / nan".

    A numeric pandas column holds a blank as float NaN, and NaN is not None,
    so every "is this missing" guard downstream waved it through. It was
    stored, arithmetic on it produced NaN, and a whole page of goals and
    pacing percentages read "nan" - with no error anywhere to say so.
    """
    frame = normalize(csv(MIXED))
    blank = next(
        r for r in frame.rows.to_dict("records")
        if r["external_line_item_id"] == "999"
    )

    for field_name in (
        "monthly_impressions", "total_impressions", "total_campaign_budget"
    ):
        assert blank[field_name] is None, (
            f"{field_name} came through as {blank[field_name]!r}"
        )


def test_a_blank_number_never_reaches_a_line_item_as_nan():
    """The same blank again, but through the import.

    Checked on the object before the commit, not after. SQLite has no NaN
    and its driver quietly writes one as NULL, so a round trip through the
    test database would hide the bug the way it hid it for weeks - it only
    ever showed on the live Postgres, which stores NaN faithfully.
    """
    import math

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, LineItem
    from orderbook import import_orders

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    with Session(engine) as session:
        import_orders(session, normalize(csv(MIXED)))
        item = next(
            obj for obj in session.identity_map.values()
            if isinstance(obj, LineItem) and obj.external_id == "999"
        )
        for field_name in (
            "monthly_impressions", "total_impressions", "goal_cpm"
        ):
            value = getattr(item, field_name)
            assert value is None or not math.isnan(value), (
                f"{field_name} set to {value!r}"
            )


def test_a_nan_is_treated_as_a_blank_even_if_one_gets_through():
    """`_keep` is the guard for a missing value, so it has to know all of them.

    The parse converts NaN at the boundary now, but this is the function
    whose whole job is "do not replace a figure with a blank", and a NaN is
    a blank. It read one as a real number and stored it.
    """
    import math

    from models import LineItem
    from orderbook import _keep

    item = LineItem(name="x", monthly_impressions=100000.0)
    _keep(item, "monthly_impressions", float("nan"))
    assert item.monthly_impressions == 100000.0

    fresh = LineItem(name="y")
    _keep(fresh, "monthly_impressions", float("nan"))
    assert fresh.monthly_impressions is None or not math.isnan(
        fresh.monthly_impressions
    )


# --- several exports describe the same line item, and disagree -------------
# Its own header, because this is about `months_running` and the fixture
# above has no such column.
MHEAD = (
    "client_business_unit,orders_status,client,orders_id,product,id,status,"
    "orders_start_date,start_date,end_date,orders_end_date,"
    "monthly_campaign_impressions,total_campaign_impressions,months_running,"
    "total_campaign_budget,campaign_manager,order_type"
)


def mline(monthly="100000", total="0.999999999999", months="7") -> str:
    return ",".join([
        "7 Mountains PA", "Approved", "Win-River", "22778", "Connected TV Ads",
        "126000", "Approved", "2026-05-01 21:00:00", "2026-05-01 21:00:00",
        "2026-12-31 21:00:00", "2026-12-31 21:00:00",
        monthly, total, months, "13000.00", "N A (n@x.com)", "Insertion Order",
    ])


def mcsv(*rows) -> str:
    return "\n".join([MHEAD] + list(rows))


def _import(*later):
    """Import a full export, then any later ones, and hand back the line item."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, LineItem
    from orderbook import import_orders

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    import_orders(session, normalize(csv(mcsv(mline()))))
    item = next(
        o for o in session.identity_map.values() if isinstance(o, LineItem)
    )
    for text in later:
        import_orders(session, normalize(csv(text)))
    return item


def test_a_total_is_built_from_the_monthly_figure_and_the_months():
    """`total_campaign_impressions` is a ratio artifact, not a total."""
    item = _import()
    assert item.monthly_impressions == 100_000
    assert item.total_impressions == 700_000  # 100,000 over 7 months


def test_an_export_with_no_monthly_figure_still_loads():
    """It used to raise, so the whole file failed rather than one column.

    These columns are object dtype once a blank has become None, and
    comparing a float against a None in an object column raises TypeError.
    """
    frame = normalize(csv(mcsv(mline(monthly="", total=""))))
    assert len(frame.rows) == 1


def test_a_months_shaped_total_does_not_replace_a_real_one():
    """What put a sold total of 34 against a monthly goal of 6.5 million.

    Exports disagree about `total_campaign_impressions` - a ratio artifact in
    some, a month count in others - and whichever landed last won. Total
    pacing then read 1,909,747%.
    """
    item = _import(mcsv(mline(monthly="", total="7")))
    assert item.monthly_impressions == 100_000
    assert item.total_impressions == 700_000


def test_zero_is_a_blank_the_export_wrote_as_a_number():
    """Nothing is sold at zero impressions, so a zero must not win."""
    item = _import(mcsv(mline(monthly="0", total="0")))
    assert item.monthly_impressions == 100_000
    assert item.total_impressions == 700_000


def test_a_real_mid_flight_increase_still_applies():
    """The guards must not freeze a line item at its first import."""
    item = _import(mcsv(mline(monthly="200000", total="1400000")))
    assert item.monthly_impressions == 200_000
    assert item.total_impressions == 1_400_000


def test_a_total_below_one_month_of_itself_is_rejected_outright():
    from models import LineItem
    from orderbook import _fix_impossible_total

    item = LineItem(name="x", monthly_impressions=100_000.0, total_impressions=7.0)
    _fix_impossible_total(item, months=7)
    assert item.total_impressions == 700_000

    # With no month count there is nothing to rebuild from, and a dash reads
    # as unset where a wrong number reads as a fact.
    orphan = LineItem(name="y", monthly_impressions=100_000.0, total_impressions=7.0)
    _fix_impossible_total(orphan, months=None)
    assert orphan.total_impressions is None


# --- repairing what is derived, without re-reading any file ----------------
def test_recompute_fills_the_cpm_and_rebuilds_a_broken_total():
    """Neither of these comes from the export, so neither needs the export.

    The rate card was not deployed for a while and several parser faults put
    a ratio artifact where the total belongs. A sweep skips a file it has
    already read, so without this the damaged rows would sit there until
    gigabytes of exports were read again for two derived columns.
    """
    import datetime as dt

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, Client, LineItem, Order
    from orderbook import recompute_terms

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(name="Keystone Payroll")
        session.add(client)
        session.flush()
        order = Order(
            client_id=client.id,
            name="Keystone Payroll #26760",
            pacing_type="impression",
            start_date=dt.date(2026, 8, 1),
            end_date=dt.date(2027, 1, 31),  # six months
        )
        session.add(order)
        session.flush()
        session.add(
            LineItem(
                order_id=order.id,
                name="Display Ads",
                product="Display Ads",
                monthly_impressions=100_000.0,
                total_impressions=0.999999999999,  # the artifact, as stored
                goal_cpm=None,
            )
        )
        session.flush()

        recompute_terms(session)
        item = session.query(LineItem).one()

    assert item.goal_cpm == 1.0, "the setup CPM comes from the rate card"
    assert item.goal_cpm_source == "rate card"
    assert item.total_impressions == 600_000, "six months of the monthly figure"


def test_recompute_leaves_hand_edited_terms_alone():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, Client, LineItem, Order
    from orderbook import recompute_terms

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(name="X")
        session.add(client)
        session.flush()
        order = Order(client_id=client.id, name="O", pacing_type="impression")
        session.add(order)
        session.flush()
        session.add(
            LineItem(
                order_id=order.id,
                name="Display Ads",
                product="Display Ads",
                monthly_impressions=100_000.0,
                total_impressions=1.0,
                goal_cpm=9.99,
                terms_locked=True,
            )
        )
        session.flush()

        result = recompute_terms(session)
        item = session.query(LineItem).one()

    assert item.goal_cpm == 9.99
    assert item.total_impressions == 1.0
    assert result.locked_skipped == 1


def test_recompute_resets_a_split_row_left_on_the_old_card_rate():
    """A Meta split row drafted on the old card read 7 under a 3.50 goal."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, Client, LineItem, Order, StrategyTerms
    from orderbook import recompute_terms

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(name="X")
        session.add(client)
        session.flush()
        order = Order(client_id=client.id, name="O", pacing_type="impression")
        session.add(order)
        session.flush()
        item = LineItem(
            order_id=order.id, name="Meta Ads", product="Meta Display & Video Ads",
            monthly_impressions=100_000.0, goal_cpm=7.0,
            goal_cpm_source="rate card",
        )
        session.add(item)
        session.flush()
        session.add_all([
            StrategyTerms(order_id=order.id, line_item_id=item.id,
                          label="Meta - Interest", rate=7.0),
            StrategyTerms(order_id=order.id, line_item_id=item.id,
                          label="Meta - Custom", rate=5.25),
        ])
        session.flush()

        result = recompute_terms(session)
        rates = {t.label: t.rate for t in session.query(StrategyTerms)}

    assert rates["Meta - Interest"] == 3.5
    assert rates["Meta - Custom"] == 5.25, "a typed rate stays"
    assert result.split_rates_reset == 1


def test_months_between_counts_both_ends():
    import datetime as dt

    from pacing.calendar import months_between

    assert months_between(dt.date(2026, 5, 1), dt.date(2026, 12, 31)) == 8
    assert months_between(dt.date(2026, 8, 1), dt.date(2026, 8, 31)) == 1
    assert months_between(dt.date(2026, 12, 1), dt.date(2027, 1, 31)) == 2
    assert months_between(dt.date(2026, 12, 1), dt.date(2026, 11, 1)) == 0


def test_recompute_does_not_hold_the_whole_book_in_memory():
    """The 502: recompute pulled every line item and order into one session.

    On the real book that was +231MB in a single request, on an instance
    with 512MB that is also serving pages - so the worker was OOM-killed and
    the page came back a Bad Gateway. Batched, the same run grows by 8MB.

    Checked by the identity map rather than by measuring memory, so it fails
    for a reason rather than on a threshold: what must hold is that the
    session is let go of as it goes, not that some number stayed under some
    other number.
    """
    import datetime as dt

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    import orderbook
    from models import Base, Client, LineItem, Order

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    rows = orderbook.RECOMPUTE_BATCH * 3

    with Session(engine) as session:
        client = Client(name="Big")
        session.add(client)
        session.flush()
        order = Order(
            client_id=client.id,
            name="Big #1",
            pacing_type="impression",
            start_date=dt.date(2026, 8, 1),
            end_date=dt.date(2027, 1, 31),
        )
        session.add(order)
        session.flush()
        session.add_all(
            LineItem(
                order_id=order.id,
                name=f"LI {n}",
                product="Display Ads",
                monthly_impressions=100_000.0,
                total_impressions=0.999999999999,
            )
            for n in range(rows)
        )
        session.commit()
        session.expunge_all()

        result = orderbook.recompute_terms(session)

        assert result.line_items == rows
        assert result.totals_rebuilt == rows
        assert len(session.identity_map) <= orderbook.RECOMPUTE_BATCH + 2, (
            "the session must be let go of between batches, not accumulated"
        )
        session.commit()

    with Session(engine) as check:
        item = check.query(LineItem).first()
        assert item.goal_cpm == 1.0
        assert item.total_impressions == 600_000


def test_a_mixed_order_paces_each_product_its_own_way():
    """An order carrying Display and Pay-Per-Click is sold two ways.

    The order's type used to be whatever the last row of the export happened
    to be, so half its lines were then paced on the wrong thing - a PPC line
    measured in impressions it has none of, or a Display line measured in a
    budget it was never sold against.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, LineItem
    from orderbook import import_orders

    text = mcsv(
        mline(),  # Display, impressions
        mline().replace("Connected TV Ads", "Pay-Per-Click Ads").replace(
            ",126000,", ",126001,"
        ),
    )
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        import_orders(session, normalize(csv(text)))
        session.flush()
        items = {
            item.product: item
            for item in session.query(LineItem).all()
        }

    assert items["Connected TV Ads"].pacing_type is None, (
        "the order's own kind is not repeated on every line"
    )
    assert items["Pay-Per-Click Ads"].pacing_type == "click"


def test_both_exports_spell_the_same_product_differently():
    """The feed says PPC; the orders file says Pay-Per-Click Ads.

    Only the feed's spelling was matched, so every one of these imported
    from an orders file was paced on impressions - which a Pay-Per-Click
    line does not have and was never sold any. Its sold spend was never
    read at all.
    """
    from orderbook import pacing_type_for

    for name in ("PPC", "Pay-Per-Click Ads", "LinkedIn", "Linkedin Ads",
                 "Meta Display & Video Ads"):
        assert pacing_type_for(name) == "click", name
    for name in ("PMax", "Performance Max Ads"):
        assert pacing_type_for(name) == "event", name
    for name in ("Display Ads", "Connected TV Ads"):
        assert pacing_type_for(name) == "impression", name


def test_recompute_paces_a_spend_product_on_spend():
    """Stored line items still pace on whatever the old product match said.

    Every Pay-Per-Click, LinkedIn and Performance Max line stored before the
    two exports' names were matched properly reads as impression paced. Left
    that way its cost is computed as impressions times a CPM it does not
    have - which is zero, three columns across.
    """
    import datetime as dt

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, Client, LineItem, Order
    from orderbook import recompute_terms

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(name="Peters")
        session.add(client)
        session.flush()
        order = Order(
            client_id=client.id, name="Peters #51741", pacing_type="impression",
            start_date=dt.date(2026, 8, 1), end_date=dt.date(2027, 1, 31),
        )
        session.add(order)
        session.flush()
        session.add_all([
            LineItem(order_id=order.id, name="PPC", product="Pay-Per-Click Ads"),
            LineItem(order_id=order.id, name="PMax", product="Performance Max Ads"),
            LineItem(order_id=order.id, name="MC",
                     product="Mobile Conquesting Display & Video Ads"),
        ])
        session.flush()

        result = recompute_terms(session)
        kinds = {
            item.product: item.pacing_type
            for item in session.query(LineItem).all()
        }

    assert kinds["Pay-Per-Click Ads"] == "click"
    assert kinds["Performance Max Ads"] == "event"
    # The order's own kind is not repeated on every line.
    assert kinds["Mobile Conquesting Display & Video Ads"] is None
    assert result.pacing_fixed == 2


# --- the line item's own status --------------------------------------------
def test_the_bare_status_column_belongs_to_the_line_item():
    """It was read as the order's, and whichever line imported last then
    spoke for the whole order - an order showed live while every line on it
    but one had finished."""
    mapped, _ = match_columns(["client", "orders_id", "orders_status", "status"])
    assert mapped["item_status"] == ["status"]
    assert mapped["status"] == ["orders_status"]


def test_each_status_lands_on_its_own_field():
    out = normalize(
        csv(HEAD + "\n" + line(ostatus="IO Live", status="IO Complete"))
    ).rows
    assert out.iloc[0]["status"] == "IO Live"
    assert out.iloc[0]["item_status"] == "IO Complete"


def _loaded(frame):
    """Import one frame into a fresh in-memory book and hand back the session."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base
    from orderbook import import_orders

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    import_orders(session, frame)
    return session


def test_an_export_with_only_one_status_column_still_gives_the_order_one():
    """Not every export spells the order's status separately, and losing it
    would take the order's `active` flag with it."""
    from models import Order

    head = HEAD.replace("orders_status,", "")
    row = ",".join(p for i, p in enumerate(line().split(",")) if i != 1)
    frame = normalize(csv(head + "\n" + row))
    assert frame.rows.iloc[0]["item_status"] == "Approved"

    with _loaded(frame) as session:
        order = session.query(Order).one()
        assert order.status == "Approved"
        assert order.active is True


def test_a_line_item_carries_its_own_status():
    """An order runs as long as its longest line and carries finished and
    cancelled lines the whole time."""
    from models import LineItem, Order

    second = line(
        id='"<a href=""/x/viewLineItem/126398"">126398</a>"',
        product="CTV", ostatus="IO Live", status="Cancelled",
    )
    frame = normalize(
        csv(HEAD + "\n" + line(ostatus="IO Live", status="IO Complete")
            + "\n" + second)
    )

    with _loaded(frame) as session:
        by_id = {li.external_id: li.status for li in session.query(LineItem)}
        assert by_id == {"126397": "IO Complete", "126398": "Cancelled"}
        # And the order keeps its own, which is neither of them.
        assert session.query(Order).one().status == "IO Live"


# --- what a spend line is sold for -----------------------------------------
PMAX_HEAD = (
    "client,orders_id,product,id,status,orders_start_date,orders_end_date,"
    "billing_amount,client_monthly_budget,total_pm_ad_spend,order_type"
)
PMAX_ROW = (
    "Service One,52753,Performance Max Ads,121176,IO Live,"
    "2026-01-01 00:00:00,2026-07-31 00:00:00,1750.00,,437.50,Insertion Order"
)


def test_performance_max_is_sold_on_its_billing_amount():
    """Its own Client Monthly Budget column comes through empty. Billing
    Amount is the only budget the export carries for the line, so a PMax
    line imported with no goal at all while delivering fine."""
    from models import LineItem

    with _loaded(normalize(csv(PMAX_HEAD + "\n" + PMAX_ROW))) as session:
        item = session.query(LineItem).one()
        assert item.client_monthly_budget == 1750.00
        # Billing Amount is a month. Seven of them, Jan through Jul.
        assert item.client_total_budget == 1750.00 * 7
        assert item.google_monthly_spend is None
        assert item.google_total_spend == 437.50


def test_a_client_monthly_budget_of_its_own_still_wins():
    from models import LineItem

    row = PMAX_ROW.replace(",1750.00,,", ",1750.00,2000.00,")
    with _loaded(normalize(csv(PMAX_HEAD + "\n" + row))) as session:
        assert session.query(LineItem).one().client_monthly_budget == 2000.00


def test_a_total_the_export_supplies_is_not_overwritten():
    """The fill is for a blank, not a correction."""
    from models import LineItem

    head = PMAX_HEAD.replace("billing_amount", "billing_amount,client_total_budget")
    row = PMAX_ROW.replace(",1750.00,,", ",1750.00,9000.00,,")
    with _loaded(normalize(csv(head + "\n" + row))) as session:
        assert session.query(LineItem).one().client_total_budget == 9000.00


# --- one export must not blank what another supplied ------------------------
WIDE_HEAD = (
    "client,orders_id,product,id,status,orders_status,order_type,"
    "orders_start_date,orders_end_date,start_date,end_date,"
    "monthly_campaign_impressions,total_campaign_impressions"
)
WIDE_ROW = (
    "Ram Jack,44807,Display Ads,101789,IO Complete,IO Live,Insertion Order,"
    "2025-03-01 00:00:00,2026-09-30 00:00:00,"
    "2025-03-01 00:00:00,2025-05-31 00:00:00,175000,3325000"
)
# The same order from an export that carries fewer columns.
NARROW_HEAD = "client,orders_id,product,id,monthly_campaign_impressions"
NARROW_ROW = "Ram Jack,44807,Display Ads,101789,175000"


def test_a_narrower_export_does_not_blank_the_order_type():
    """There is more than one orders export and they do not carry the same
    columns. Assigning whatever the row held blanked the order type of every
    order the narrower one touched - and an order with no type is not an
    Insertion Order, so it dropped off the pacing page entirely."""
    from models import LineItem, Order

    with _loaded(normalize(csv(WIDE_HEAD + "\n" + WIDE_ROW))) as session:
        from orderbook import import_orders

        assert session.query(Order).one().order_type == "Insertion Order"
        import_orders(session, normalize(csv(NARROW_HEAD + "\n" + NARROW_ROW)))

        order = session.query(Order).one()
        assert order.order_type == "Insertion Order"
        assert order.status == "IO Live"
        assert order.active is True
        assert order.end_date == dt.date(2026, 9, 30)

        item = session.query(LineItem).one()
        assert item.status == "IO Complete"
        assert item.end_date == dt.date(2025, 5, 31)


def test_a_fuller_export_still_updates_what_it_carries():
    """The guard is against a blank, not against a change."""
    from models import Order
    from orderbook import import_orders

    with _loaded(normalize(csv(WIDE_HEAD + "\n" + WIDE_ROW))) as session:
        changed = WIDE_ROW.replace("IO Live,Insertion Order", "Cancelled,Proposal")
        import_orders(session, normalize(csv(WIDE_HEAD + "\n" + changed)))

        order = session.query(Order).one()
        assert order.order_type == "Proposal"
        assert order.status == "Cancelled"


def test_cached_pages_say_how_they_were_served(tmp_path, monkeypatch):
    """A slow load needs telling apart: built, or served from memory."""
    import app as app_module

    response = app_module._timed(app_module.Response("x"), "miss", 1.234)
    assert response.headers["Server-Timing"] == 'page;desc="miss";dur=1234'


def test_a_locked_line_keeps_what_it_paces_on():
    """A buyer switched a line to ad spend; the next import flipped it back."""
    from sqlalchemy.orm import object_session

    from orderbook import import_orders

    item = _import()
    item.pacing_type = "click"
    item.terms_locked = True
    import_orders(object_session(item), normalize(csv(mcsv(mline()))))
    assert item.pacing_type == "click"


def test_a_new_campaign_manager_takes_over_the_order():
    """The account changed hands; the order follows the latest file."""
    later = mline().replace("N A (n@x.com)", "Laura O (l@x.com)")
    item = _import(mcsv(later))
    assert item.order.buyer == "Laura O"


def test_an_seo_line_does_not_set_the_orders_buyer():
    seo = mline().replace("Connected TV Ads", "SEO").replace("126000", "126001") \
        .replace("N A (n@x.com)", "Matt O (m@x.com)")
    item = _import(mcsv(seo))
    assert item.order.buyer == "N A"


def test_meta_sold_in_impressions_paces_on_impressions():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, LineItem
    from orderbook import import_orders

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    import_orders(session, normalize(csv(mcsv(
        mline().replace("Connected TV Ads", "Meta Display & Video Ads")))))
    item = next(o for o in session.identity_map.values() if isinstance(o, LineItem))
    assert (item.pacing_type or item.order.pacing_type) == "impression"
    assert item.monthly_impressions == 100_000


def test_recompute_gives_a_short_product_name_its_full_one():
    """The RZ sync wrote "META" where the export says Meta Display & Video Ads."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from models import Base, Client, LineItem, Order
    from orderbook import canonical_product, recompute_terms

    assert canonical_product("META") == "Meta Display & Video Ads"
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(name="X")
        session.add(client)
        session.flush()
        order = Order(client_id=client.id, name="O", pacing_type="impression")
        session.add(order)
        session.flush()
        session.add(LineItem(order_id=order.id, name="META", product="META"))
        session.flush()
        recompute_terms(session)
        item = session.query(LineItem).one()

    assert (item.name, item.product) == ("Meta Display & Video Ads",) * 2


def test_the_data_page_links_campaigns_by_name(tmp_path):
    _, client = _client(tmp_path)
    response = client.post("/data", data={"action": "auto-link"}, follow_redirects=True)
    assert response.status_code == 200
    assert "campaigns linked by name" in response.get_data(as_text=True)
    assert "Link campaigns by name" in response.get_data(as_text=True)
    assert "Move empty split rows" in response.get_data(as_text=True)


def test_a_hand_edited_line_still_takes_the_orders_new_total():
    """Keystone Altoona 100668: RZ extended it to 3.5M, pacing kept 2.4M."""
    from sqlalchemy.orm import object_session

    from orderbook import import_orders

    item = _import(mcsv(mline(total="700000", months="7")))
    item.total_impressions = 1.0
    item.goal_cpm = 9.99
    item.terms_locked = True
    import_orders(object_session(item), normalize(csv(mcsv(mline(total="1200000", months="12")))))
    assert item.total_impressions == 1_200_000
    assert item.months_running == 12
    assert item.goal_cpm == 9.99
