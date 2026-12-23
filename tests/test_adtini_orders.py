"""The adtini poller posts orders; the launcher reads them back."""
from __future__ import annotations

import json

from tests.test_details import site  # noqa: F401  (fixture)

ORDER = {"event": "new", "partner": "LMSD", "adtini_order": "A123", "legacy_id": "56406", "client": "Acme",
         "order_status": "Live", "start_date": "2027-01-01", "end_date": "2027-12-31",
         "products_json": json.dumps([{"product_id": "P9", "product": "Display Ads", "impressions": 100000}])}


def test_needs_token(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    assert c.post("/api/adtini/orders", data=json.dumps(ORDER)).status_code == 403
    assert c.get("/api/adtini/orders").status_code == 403


def test_upsert_and_read(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    # text/plain with the token in the body, like the poller sends
    r = c.post("/api/adtini/orders", data=json.dumps({**ORDER, "token": "t"}), content_type="text/plain")
    assert r.status_code == 200 and r.get_json()["saved"] == 1
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    c.post("/api/adtini/orders", data=json.dumps([{**ORDER, "order_status": "Paused", "event": "changed"}]),
           headers={"X-Export-Token": "t"})
    d = c.get("/api/adtini/orders", headers={"X-Export-Token": "t"}).get_json()
    assert d["count"] == 1
    o = d["orders"][0]
    assert o["order_status"] == "Paused" and o["products"][0]["product_id"] == "P9"
    assert "token" not in o


def test_launcher_activity(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    h = {"X-Export-Token": "t"}
    assert c.post("/api/launcher/activity", json={"action": "push"}).status_code == 403
    c.post("/api/launcher/activity", json={"user": "Laura", "action": "push", "lines": ["141098"], "status": 200,
                                           "detail": "3 campaigns"}, headers=h)
    d = c.get("/api/launcher/activity", headers=h).get_json()
    assert d["count"] == 1 and d["events"][0]["user"] == "Laura" and d["events"][0]["lines"] == "141098"


def test_launcher_edits(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    h = {"X-Export-Token": "t"}
    assert c.get("/api/launcher/edits?lines=1").status_code == 403
    c.post("/api/launcher/edits", json={"line": "141608", "data": {"geo": ["x"]}, "user": "Kiri"}, headers=h)
    c.post("/api/launcher/edits", json={"line": "141608", "data": {"geo": ["y"]}, "user": "Laura"}, headers=h)
    d = c.get("/api/launcher/edits?lines=141608,9", headers=h).get_json()
    assert d["141608"]["data"] == {"geo": ["y"]} and d["141608"]["by"] == "Laura" and "9" not in d
    c.delete("/api/launcher/edits?line=141608", headers=h)
    assert c.get("/api/launcher/edits?lines=141608", headers=h).get_json() == {}


def test_slim(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    big = {**ORDER, "notes": "x" * 5000, "products_json": json.dumps([{
        "product_id": "P9", "product": "Display Ads", "impressions": 100000, "answers": ["y"] * 100,
        "flights": [{"start": "1/1/27", "end": "1/31/27", "budget": 500, "creatives": ["z"] * 50}]}])}
    c.post("/api/adtini/orders", data=json.dumps(big), headers={"X-Export-Token": "t"})
    o = c.get("/api/adtini/orders?slim=1", headers={"X-Export-Token": "t"}).get_json()["orders"][0]
    assert "notes" not in o and o["legacy_id"] == "56406" and o["updated_at"]
    assert o["products"] == [{"product_id": "P9", "product": "Display Ads", "impressions": 100000,
                              "flights": [{"start": "1/1/27", "end": "1/31/27", "budget": 500}]}]


def test_slim_parses_a_payload_once_per_change(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    c = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    h = {"X-Export-Token": "t"}
    c.post("/api/adtini/orders", data=json.dumps(ORDER), headers=h)
    calls = []
    real = app_module._adtini_rec
    monkeypatch.setattr(app_module, "_adtini_rec", lambda p: calls.append(1) or real(p))
    c.get("/api/adtini/orders?slim=1", headers=h)
    c.get("/api/adtini/orders?slim=1", headers=h)
    assert len(calls) == 1
    c.post("/api/adtini/orders", data=json.dumps({**ORDER, "client": "New Name"}), headers=h)
    o = c.get("/api/adtini/orders?slim=1", headers=h).get_json()["orders"][0]
    assert len(calls) == 2 and o["client"] == "New Name"
