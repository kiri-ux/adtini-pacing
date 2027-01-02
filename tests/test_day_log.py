"""The running commentary beside the delivery, and the grid it explains.

Without a note a dip in the daily grid is unexplainable a month later. The
hand-kept sheets have always carried one; this is that, kept per day so it
lines up with the delivery it explains.
"""
from __future__ import annotations

import datetime as dt
import importlib
import os
import re
import subprocess
import sys

import pytest


@pytest.fixture()
def site(tmp_path):
    url = f"sqlite:///{tmp_path}/log.db"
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
    import app as app_module

    importlib.reload(views)
    importlib.reload(app_module)

    from models import Client, DailyDelivery, LineItem, Order

    with db_module.session_scope() as session:
        client = Client(name="Peters")
        session.add(client)
        session.flush()
        order = Order(
            client_id=client.id, external_order_id="51741",
            name="Peters #51741", pacing_type="impression",
            order_type="Insertion Order", status="IO Live",
            start_date=dt.date(2026, 1, 20), end_date=dt.date(2026, 11, 30),
        )
        session.add(order)
        session.flush()
        session.add(
            LineItem(
                order_id=order.id, external_id="122628", name="MC",
                product="Mobile Conquesting Display & Video Ads",
                monthly_impressions=100_000.0, total_impressions=300_000.0, months_running=11,
                goal_cpm=4.5,
            )
        )
        session.flush()
        for month, days in ((8, 31), (9, 21)):
            for day in range(1, days + 1):
                session.add(
                    DailyDelivery(
                        date=dt.date(2026, month, day),
                        data_source="Mobile", campaign_id="C1",
                        strategy_id=f"{month}-{day}",
                        client_name="Peters", external_order_id="51741",
                        external_line_item_id="122628",
                        product="Mobile Conquesting Display & Video Ads",
                        strategy_name="MC - Geo-Fencing",
                        impressions=1_200.0, clicks=6.0, cost=5.4,
                    )
                )
        order_id = order.id

    app_module.app.config["TESTING"] = True
    return app_module, order_id


def _details_url(order_id):
    import db as db_module
    from models import LineItem

    with db_module.session_scope() as session:
        line_item_id = session.query(LineItem).one().id
    return f"/orders/{order_id}/details/{line_item_id}"


def _days(body):
    """The grid's day headers, which now carry their range classes too."""
    return re.findall(r'<th class="num gcell[^"]*">(\d+-\w+)</th>', body)


def test_a_note_can_be_written_against_a_day(site):
    from models import DayNote

    import db as db_module

    app_module, order_id = site
    app_module.app.test_client().post(
        f"/orders/{order_id}/notes",
        data={
            "date": "2026-09-10",
            "body": "Lowered budget after the holiday dip",
            "author": "Kiri",
        },
        follow_redirects=True,
    )

    with db_module.session_scope() as session:
        note = session.query(DayNote).one()
        assert note.date == dt.date(2026, 9, 10)
        assert note.body == "Lowered budget after the holiday dip"
        assert note.author == "Kiri"


def test_an_empty_note_is_not_saved(site):
    from models import DayNote

    import db as db_module

    app_module, order_id = site
    app_module.app.test_client().post(
        f"/orders/{order_id}/notes",
        data={"date": "2026-09-10", "body": "   "},
        follow_redirects=True,
    )
    with db_module.session_scope() as session:
        assert session.query(DayNote).count() == 0


def test_the_log_reads_newest_first_and_marks_its_day_on_the_grid(site):
    import db as db_module
    import views

    app_module, order_id = site
    client = app_module.app.test_client()
    for day, body in (("2026-09-03", "Creative swapped"),
                      ("2026-09-10", "Lowered budget")):
        client.post(
            f"/orders/{order_id}/notes",
            data={"date": day, "body": body},
            follow_redirects=True,
        )

    with db_module.session_scope() as session:
        log = views.day_log(session, order_id)
    assert [n.body for n in log] == ["Lowered budget", "Creative swapped"]

    body = client.get(_details_url(order_id)).get_data(as_text=True)
    assert body.count("notemark") == 2, "a mark on each day that has one"
    assert "Lowered budget" in body


def test_a_note_is_removable(site):
    from models import DayNote

    import db as db_module

    app_module, order_id = site
    client = app_module.app.test_client()
    client.post(
        f"/orders/{order_id}/notes",
        data={"date": "2026-09-10", "body": "Typo"},
        follow_redirects=True,
    )
    with db_module.session_scope() as session:
        note_id = session.query(DayNote).one().id

    client.post(
        f"/orders/{order_id}/notes/{note_id}/delete", follow_redirects=True
    )
    with db_module.session_scope() as session:
        assert session.query(DayNote).count() == 0


# --- the grid shows the days worth looking at ------------------------------
def test_the_grid_carries_the_whole_flight(site):
    """Switching range used to fetch the page again, which felt slow.

    Every day is rendered once and tagged with the ranges it falls in, so
    the buttons hide columns instead of asking the server for the same table
    with fewer columns in it.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
    days = [d.strftime("%-d-%b") for d in view.grid_dates]
    assert (days[0], days[-1]) == ("1-Aug", "21-Sep")
    assert len(days) == 52

    # The grid opens on the month the data runs through; other months and
    # the whole flight, future days included, are a link away.
    client = app_module.app.test_client()
    body = client.get(_details_url(order_id)).get_data(as_text=True)
    assert "1-Sep" in body and "21-Sep" in body and "September" in body
    assert "31-Aug" not in body and "20-Jan" not in body
    body = client.get(_details_url(order_id) + "?month=2026-08").get_data(as_text=True)
    assert "1-Aug" in body and "1-Sep" not in body
    body = client.get(_details_url(order_id) + "?days=all").get_data(as_text=True)
    assert "20-Jan" in body and "30-Nov" in body


def test_each_day_says_which_ranges_it_is_in(site):
    """Which is what the buttons filter on."""
    import datetime as dt

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)

    # September is this month; 23 August on is the last thirty days.
    assert view.range_classes[dt.date(2026, 9, 1)] == "in-month in-30"
    assert view.range_classes[dt.date(2026, 8, 25)] == "in-30"
    assert view.range_classes[dt.date(2026, 8, 1)] == ""
    assert view.month_days == 21


def test_the_row_labels_are_pinned(site):
    """Scrolled, an unpinned grid showed numbers with nothing saying which
    row they belonged to."""
    app_module, order_id = site
    body = app_module.app.test_client().get(_details_url(order_id)).get_data(
        as_text=True
    )
    # Row labels are header cells, so a screen reader announces them too.
    assert re.search(r'<tr class="totalrow">\s*(<th class="pin0 prodfill"[^>]*></th>\s*)?<th class="pin">', body)
    assert re.search(r'<tr class="ontrack">\s*<th class="pin">', body)


# --- what a day should have served -----------------------------------------
def test_the_daily_target_is_the_months_not_the_flights(site):
    """A flight sells a figure per month, and the grid shows a month.

    Held against the life-of-flight daily figure, a month serving exactly to
    plan read as doubling its target - 3,280 a day against 1,583 - which is
    the opposite of what was happening.
    """
    import datetime as dt

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)

    # 100,000 a month over the 30 days of September that the flight covers.
    september = view.on_pace_by_date[dt.date(2026, 9, 10)]
    assert round(september) == round(100_000 / 30)

    # August too, on its own 31 days.
    august = view.on_pace_by_date[dt.date(2026, 8, 10)]
    assert round(august) == round(100_000 / 31)

    # And not the life-of-flight figure, which is what it used to be.
    assert round(view.on_pace_daily) != round(september)


def test_a_day_that_missed_its_target_is_marked(site):
    """So an off day is findable without reading fifty columns."""
    import datetime as dt

    from models import DailyDelivery

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        # A day well under, and a day well over.
        for day, impressions in ((20, 200.0), (21, 9_000.0)):
            session.add(
                DailyDelivery(
                    date=dt.date(2026, 9, day), data_source="Mobile",
                    campaign_id="C2", strategy_id=f"odd-{day}",
                    client_name="Peters", external_order_id="51741",
                    external_line_item_id="122628",
                    product="Mobile Conquesting Display & Video Ads",
                    strategy_name="MC - Geo-Fencing", impressions=impressions,
                )
            )

    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        line_item_id = view.rows[0].line_item_id
        states = view.grid_health[line_item_id]

    # 1,200 against a 3,333 target is under; the doubled day is over.
    assert states[dt.date(2026, 9, 1)] == "under"
    assert states[dt.date(2026, 9, 21)] == "over"

    body = app_module.app.test_client().get(_details_url(order_id)).get_data(
        as_text=True
    )
    # adtini's rule on the product page: against total / days, more than 50%
    # over reads red.
    assert "daypill over" in body


def test_the_order_number_opens_the_order(site):
    app_module, order_id = site
    client = app_module.app.test_client()

    response = client.get("/orders/51741")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/orders/{order_id}")

    assert client.get("/orders/99999").status_code == 404


def test_budgeting_starts_open(site):
    app_module, order_id = site
    body = app_module.app.test_client().get(f"/orders/{order_id}").get_data(as_text=True)
    assert '<details class="drawer" id="budgetdrawer" open>' in body


def test_the_order_page_lists_every_note(site):
    app_module, order_id = site
    client = app_module.app.test_client()
    for day, body in (("2026-09-10", "Lowered budget"), ("2026-09-20", "Creative swapped")):
        client.post(f"/orders/{order_id}/notes", data={"date": day, "body": body})
    html = client.get(f"/orders/{order_id}").get_data(as_text=True)
    table = html[html.index('class="dllist"'):]
    assert table.index("Creative swapped") < table.index("Lowered budget")
    assert "9/20/26" in table and 'id="notesdrawer"' not in html


def test_the_note_picker_lists_products_by_name_and_picks_the_product(site):
    app_module, order_id = site
    html = app_module.app.test_client().get(f"/orders/{order_id}").get_data(as_text=True)
    picker = html[html.index('id="dd-li"'):]
    picker = picker[:picker.index("</select>")]
    first = picker.index("<option")
    assert " selected" in picker[first:picker.index("</option>")]
    assert picker.rstrip().endswith('<option value="">Whole order</option>')


def test_stackadapt_pushes_become_notes_once(site, monkeypatch):
    import io
    import json
    import urllib.request

    import db as db_module
    from models import DayNote

    app_module, order_id = site
    log = {"log": [
        {"at": "2026-11-23T15:30:57+00:00", "line": "122628", "action": "Cap at 5%",
         "scope": "All campaigns", "kind": "Device", "target": "Desktop",
         "result": "Caps set (Desktop 5%) on 4 campaigns"},
        {"at": "2026-11-23T15:31:00+00:00", "line": "999", "action": "Pause", "kind": "Creative",
         "target": "x.jpg", "result": "Paused 1 ad"},
    ]}
    seen = []

    def fake(url, timeout=0):
        seen.append(url)
        return io.BytesIO(json.dumps(log).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    c = app_module.app.test_client()
    first = c.post(f"/orders/{order_id}/notes/sync-pushes").get_json()
    assert (first["added"], first["removed"]) == (1, 0)
    # The page puts the new note on its day without a reload.
    assert first["notes"] == [{"date": "2026-11-23", "body": "Cap at 5% · All campaigns · Desktop"}]
    assert c.post(f"/orders/{order_id}/notes/sync-pushes").get_json() == {"added": 0, "removed": 0, "notes": []}
    assert "lines=122628" in seen[0]
    with db_module.session_scope() as session:
        note = session.query(DayNote).one()
        assert note.date == dt.date(2026, 11, 23)
        assert note.author == "StackAdapt push"
        assert note.body == "Cap at 5% · All campaigns · Desktop"
        assert note.line_item_id is not None
    # A push corrected in insights' log replaces its note.
    log["log"][0]["target"] = "App"
    again = c.post(f"/orders/{order_id}/notes/sync-pushes").get_json()
    assert (again["added"], again["removed"]) == (1, 1)
    with db_module.session_scope() as session:
        assert session.query(DayNote).one().body.endswith("App")


def test_a_high_ctr_copy_push_note_is_short():
    import app as app_module
    body = app_module._push_note_body({
        "action": "Copy with High CTR inventory", "scope": "AI Display", "kind": "Inventory",
        "target": "5 US High CTR packages", "result": "Copied to 3478797 with 5 High CTR packages, ...",
    })
    assert body == "High CTR copy added: AI Display"
    with_budget = app_module._push_note_body({
        "action": "Copy with High CTR inventory", "scope": "AI Display",
        "result": "Copied to 3478797 with 5 High CTR packages; Group budget +$430",
    })
    assert with_budget == "High CTR copy added: AI Display · Group budget +$430"


def test_notes_api_adds_one_dated_note_per_edit(site, monkeypatch):
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    import app as app_module

    c, h = app_module.app.test_client(), {"X-Export-Token": "t"}
    note = {"line": "122628", "body": "january budget $102 to $85", "date": "2026-02-03", "campaign": "Keyword"}
    assert c.post("/api/notes", json=note).status_code == 403
    sent = c.post("/api/notes", json={"notes": [note, {"line": "1", "body": "x"}]}, headers=h).json["notes"]
    assert sent[0]["added"] and "not found" in sent[1]["error"]
    assert c.post("/api/notes", json=note, headers=h).json["notes"][0]["added"] is False
    got = c.get("/api/notes?line=122628", headers=h).json["notes"]
    assert [(n["date"], n["body"], n["by"]) for n in got] == [("2026-02-03", "Keyword: january budget $102 to $85", "Claude")]
    page = c.get(f"/orders/{sent[0]['order_page']}", follow_redirects=True).get_data(as_text=True)
    assert "Keyword: january budget $102 to $85" in page
    assert c.delete(f"/api/notes?id={got[0]['id']}", headers=h).json["ok"]
    assert c.get("/api/notes?line=122628", headers=h).json["notes"] == []
