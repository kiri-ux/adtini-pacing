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


def test_lines_cache_warms_in_background(site, monkeypatch, tmp_path):  # noqa: F811
    import gzip
    import json
    import time as _t
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    monkeypatch.setattr(app_module, "_lines_file", lambda name: str(tmp_path / f"lines-{name}.gz"))
    h = {"X-Export-Token": "t"}
    built = client.get("/api/lines", headers=h).get_json()  # under tests: straight from the database
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    r = client.get("/api/lines", headers=h)
    assert r.status_code == 202 and r.get_json()["warming"]
    for _ in range(50):
        if app_module._lines_meta("full") and not app_module._LINES_BUSY:
            break
        _t.sleep(0.1)
    plain = client.get("/api/lines", headers=h)
    assert plain.status_code == 200 and plain.get_json() == built and built["lines"]
    packed = client.get("/api/lines", headers={**h, "Accept-Encoding": "gzip"})
    assert packed.headers["Content-Encoding"] == "gzip"
    assert json.loads(gzip.decompress(packed.data)) == built
    # a deploy starts with an empty disk: the database copy answers at once
    want = client.get("/api/lines?active=1", headers=h).get_json()
    for f in tmp_path.iterdir():
        f.unlink()
    monkeypatch.setattr(app_module, "_lines_build", lambda: None)
    assert client.get("/api/lines?active=1", headers=h).get_json() == want
    assert client.get("/api/lines", headers=h).get_json() == built


def test_one_line_by_id(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    h = {"X-Export-Token": "t"}
    want = next(ln for ln in client.get("/api/lines", headers=h).get_json()["lines"] if ln["delivered_to_date"])
    got = client.get(f"/api/lines?line={want['line_item_id']}", headers=h).get_json()
    assert got["lines"] == [want]
    assert client.get("/api/lines?line=nope", headers=h).get_json()["lines"] == []


def test_launcher_posts_keep_the_cached_pages(site, monkeypatch):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    monkeypatch.setenv("EXPORT_TOKEN", "t")
    h = {"X-Export-Token": "t"}
    dropped = []
    monkeypatch.setattr(app_module.pagecache, "edited", dropped.append)
    client.post("/api/launcher/edits", headers=h, json={"line": "1", "data": {"a": 1}})
    client.post("/api/launcher/activity", headers=h, json={"action": "x"})
    client.post("/api/adtini/orders", headers=h, json={"orders": []})
    assert dropped == []
    client.post("/api/sa-alerts", headers=h, json={})
    with client.session_transaction() as sess:
        sess["ok"] = True
    client.post("/monthly/note", json={})
    assert dropped  # a save on the site still does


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
