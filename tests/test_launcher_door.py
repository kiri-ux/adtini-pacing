"""Pacing opened through the launcher, at launcher.reporting.zone/pacing."""
from __future__ import annotations

import re
import types

import launcher_door
from tests.test_details import site  # noqa: F401  (fixture)

DOOR = {"X-Launcher-Token": "t", "X-Launcher-Email": "laura@vicimediainc.com"}


def _locked(app_module, monkeypatch):
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    monkeypatch.setattr(app_module, "settings", types.SimpleNamespace(**{**vars(app_module.settings), "app_password": "pw"}))
    return app_module.app.test_client()


def test_the_launcher_sign_in_is_enough(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = _locked(app_module, monkeypatch)
    assert c.get("/pinned").status_code == 302
    assert c.get("/pinned", headers={**DOOR, "X-Launcher-Token": "nope"}).status_code == 302
    assert c.get("/pinned", headers={"X-Launcher-Email": "laura@vicimediainc.com"}).status_code == 302
    assert c.get("/pinned", headers=DOOR).status_code == 200
    assert c.get("/pinned").status_code == 302  # and it leaves no login behind


def test_every_address_stays_under_pacing(site, monkeypatch):  # noqa: F811
    app_module, (order_id, line_id) = site
    c = _locked(app_module, monkeypatch)
    for path in ("/", "/?show=all", f"/orders/{order_id}", f"/orders/{order_id}/budgeting", f"/orders/{order_id}/details/{line_id}", "/pinned", "/my-day",
                 "/monthly", "/home", "/data", "/timings"):
        r = c.get(path, headers=DOOR)
        assert r.status_code in (200, 302), path
        if r.status_code == 302:
            assert r.headers["Location"].startswith("/pacing/"), (path, r.headers["Location"])
            continue
        text = r.get_data(as_text=True)
        assert int(r.headers["Content-Length"]) == len(r.data)
        stray = [m for m in re.findall(r"""(?:href|src|action|value|data-[\w-]+)=["'](/[^"']*)""", text)
                 if not m.startswith(("/pacing/", "//"))]
        assert not stray, (path, stray[:5])
        assert "/pacing/pacing" not in text
        assert not re.search(r"""fetch\(['"`]/(?!pacing/)""", text), path
        plain = c.get(path, headers={"X-Export-Token": "t"})
        assert "/pacing/" not in plain.get_data(as_text=True)


def test_scripts_point_under_pacing_too(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = _locked(app_module, monkeypatch)
    js = c.get("/static/ordertable.js", headers=DOOR).get_data(as_text=True)
    assert 'fetch("/pacing/pins"' in js and '"/pacing/orders/"' in js
    assert 'fetch("/pins"' in c.get("/static/ordertable.js").get_data(as_text=True)
    # the launcher's own side names /pacing itself, so nothing in it changes on the way
    page = c.get("/static/launcher_page.js")
    assert c.get("/static/launcher_page.js", headers=DOOR).get_data() == page.get_data()
    assert c.get("/static/monthly.js", headers=DOOR).get_data() == c.get("/static/monthly.js").get_data()
    # Campaign Recs come from Insights, whose addresses stay as they are (1/1: they got /pacing and didn't load)
    assert "api + '/api/line_recs/'" in c.get("/static/sarecs.js", headers=DOOR).get_data(as_text=True)
    again = c.get("/static/look.js", headers={**DOOR, "If-None-Match": c.get("/static/look.js").headers["ETag"]})
    assert again.status_code == 304


def test_a_save_goes_back_under_pacing_with_the_right_name(site, monkeypatch):  # noqa: F811
    from models import DayNote
    app_module, (order_id, line_id) = site
    c = _locked(app_module, monkeypatch)
    r = c.post(f"/orders/{order_id}/notes", data={"body": "hi"}, headers=DOOR)
    assert r.status_code == 302 and r.headers["Location"].startswith(f"/pacing/orders/{order_id}")
    assert all("path=/pacing" in v.lower() for v in r.headers.getlist("Set-Cookie"))
    with app_module.session_scope() as db:
        assert db.query(DayNote).filter(DayNote.body == "hi").one().author == "Laura"


def test_my_day_opens_on_the_buyer_signed_in(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = _locked(app_module, monkeypatch)
    monkeypatch.setattr(app_module.schedule, "buyers", lambda db: ["Hanna", "Laura", "Matt"])
    r = c.get("/my-day", headers=DOOR)
    assert r.status_code == 302 and r.headers["Location"] == "/pacing/my-day?buyer=Laura"


def test_buyer_of():
    names = ["Laura", "Matt O", "Matt H", "Hanna"]
    assert launcher_door.buyer_of("lauraostrowski@vicimediainc.com", names) == "Laura"
    assert launcher_door.buyer_of("matt@vicimediainc.com", names) is None
    assert launcher_door.buyer_of("", names) is None


def test_search_finds_orders_for_ctrl_k(site, monkeypatch):  # noqa: F811
    app_module, (order_id, _) = site
    c = _locked(app_module, monkeypatch)
    assert c.get("/search?q=forrest").status_code == 302
    for q in ("forrest", "51200", "  Design gr"):
        got = c.get("/search", query_string={"q": q}, headers=DOOR).get_json()["orders"]
        assert [(o["id"], o["order"]) for o in got] == [(order_id, "51200")], q
        assert got[0]["client"] == "Forrest Design Group"
    assert c.get("/search?q=f", headers=DOOR).get_json() == {"orders": []}
    assert c.get("/search?q=nobody", headers=DOOR).get_json() == {"orders": []}


def test_a_form_sent_from_a_launcher_page_says_where_it_goes(site, monkeypatch):  # noqa: F811
    app_module, (order_id, line_id) = site
    c = _locked(app_module, monkeypatch)
    line = f"/orders/{order_id}/details/{line_id}"
    page = {**DOOR, "X-Launcher-Page": line + "?month=2026-10"}
    r = c.post(f"/orders/{order_id}/notes", data={"body": "hi"}, headers=page)
    assert r.status_code == 200 and r.get_json()["go"].startswith(f"/pacing/orders/{order_id}")
    assert int(r.headers["Content-Length"]) == len(r.data)
    assert any("path=/pacing" in v.lower() for v in r.headers.getlist("Set-Cookie"))  # carries the saved message
    # linking a row goes back to the page it was on
    r = c.post(line + "/link", data={"key": "x"}, headers=page)
    assert r.get_json()["go"].endswith(f"/pacing{line}?month=2026-10")


def test_a_line_shows_its_pacing_on_its_launcher_card(site, monkeypatch):  # noqa: F811
    from models import LineItem, Order
    app_module, (order_id, line_id) = site
    c = _locked(app_module, monkeypatch)
    with app_module.session_scope() as db:
        item = db.get(LineItem, line_id)
        ext = item.external_id
        # the same line again on a later order with no goals (Haven 135847 showed "59,157 / 0")
        other = Order(client_id=item.order.client_id, name="Serve data", active=True)
        other.line_items = [LineItem(name="x", product=item.product, external_id=ext)]
        db.add(other)
    text = c.get(f"/line/{ext}", headers=DOOR).get_data(as_text=True)
    assert f'href="/pacing/orders/{order_id}/details/{line_id}"' in text and "This month" in text
    assert f'data-line="{ext}"' in text  # Campaign Recs
    assert c.get("/line/000", headers=DOOR).get_data() == b""
    # a live line opens its order page from the launcher
    assert c.get(f"/line/{ext}/order", headers=DOOR).get_json() == {"order": order_id}
    assert c.get("/line/000/order", headers=DOOR).get_json() == {"order": None}
    assert c.get(f"/line/{ext}").status_code == 302
