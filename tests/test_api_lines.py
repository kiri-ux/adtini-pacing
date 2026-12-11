"""Scripts read the RZ-synced order book from /api/lines with a token."""
from __future__ import annotations

from tests.test_details import site  # noqa: F401  (fixture)


def test_lines_need_the_token(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.delenv("EXPORT_TOKEN", raising=False)
    assert client.get("/api/lines").status_code == 403
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    assert client.get("/api/lines", headers={"X-Export-Token": "nope"}).status_code == 403


def test_lines_list_the_book(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    r = client.get("/api/lines", headers={"X-Export-Token": "t"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["count"] == len(body["lines"]) >= 1
    line = body["lines"][0]
    assert line["order_id"] == "51200" and line["client"] == "Forrest Design Group"
    assert line["order_status"] == "IO Live" and line["end_date"]


def test_lines_carry_delivery(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    lines = client.get("/api/lines", headers={"X-Export-Token": "t"}).get_json()["lines"]
    assert all("delivered_to_date" in ln and "delivered_through" in ln for ln in lines)
    assert any(ln["delivered_to_date"] > 0 and ln["delivered_through"] for ln in lines)


def test_active_filter_and_alerts_token(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    monkeypatch.setenv("SA_ALERTS_TOKEN", "a")
    full = client.get("/api/lines", headers={"X-Export-Token": "a"}).get_json()
    act = client.get("/api/lines?active=1", headers={"X-Export-Token": "a"}).get_json()
    assert act["count"] <= full["count"]
    assert all(ln["order_type"] == "Insertion Order" for ln in act["lines"])


def test_lines_cache_warms_in_background(site, monkeypatch):  # noqa: F811
    import time as _t
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    app_module._LINES_CACHE.clear()
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    h = {"X-Export-Token": "t"}
    r = client.get("/api/lines?active=1", headers=h)
    assert r.status_code == 202 and r.get_json()["warming"]
    for _ in range(50):
        if True in app_module._LINES_CACHE:
            break
        _t.sleep(0.1)
    r = client.get("/api/lines?active=1", headers=h)
    assert r.status_code == 200 and "lines" in r.get_json()



def test_rz_sync_needs_login(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    monkeypatch.delenv("RZ_USER", raising=False)
    monkeypatch.delenv("RZ_PASS", raising=False)
    r = client.get("/api/rz/sync", headers={"X-Export-Token": "t"})
    assert r.status_code == 200 and "running" in r.get_json()
    assert client.post("/api/rz/sync", headers={"X-Export-Token": "t"}).status_code == 409
    assert client.post("/api/rz/sync", headers={"X-Export-Token": "nope"}).status_code == 403
