"""pacing.reporting.zone: pages open in the launcher, everything else still answers."""
from __future__ import annotations

import pytest

from tests.test_details import site  # noqa: F401  (fixture)
from tests.test_launcher_door import DOOR, _locked

OLD = "https://pacing.reporting.zone"
TAB = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


@pytest.mark.parametrize("path, to", [
    ("/", "#pacing"),
    ("/?q=a%26b&show=all", "#pacing/?q=a%26b&show=all"),
    ("/monthly?month=2026-12", "#pacing/monthly?month=2026-12"),
    ("/orders/12/details/34", "#pacing/orders/12/details/34"),
    ("/orders/12/budgeting", "#pacing/orders/12/budgeting"),
    ("/login", "#pacing"),
    ("/login?next=/orders/12", "#pacing/orders/12"),
    ("/login?next=//evil.example", "#pacing"),
])
def test_a_page_opens_in_the_launcher(site, monkeypatch, path, to):  # noqa: F811
    c = _locked(site[0], monkeypatch)
    r = c.get(path, base_url=OLD, headers=TAB)
    assert (r.status_code, r.headers["Location"]) == (302, "https://launcher.reporting.zone/" + to)
    assert r.headers["Cache-Control"] == "no-store"


def test_everything_else_still_answers(site, monkeypatch):  # noqa: F811
    app_module, (order_id, _) = site
    c = _locked(app_module, monkeypatch)
    away = "launcher.reporting.zone"
    assert c.get("/pinned", base_url=OLD, headers={**TAB, **DOOR}).status_code == 200  # the launcher's own requests
    for path in ("/healthz", "/api/lines?active=1", "/static/pacing.css", "/export/overview.xlsx"):
        assert away not in c.get(path, base_url=OLD, headers=TAB).headers.get("Location", ""), path
    c.post("/login", base_url=OLD, data={"password": "pw"})
    assert c.get(f"/orders/{order_id}/budgeting", base_url=OLD, headers={"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}).status_code == 200
    assert c.get("/pinned", headers=TAB).status_code == 302  # another address isn't forwarded
    assert away not in c.get("/pinned", headers=TAB).headers["Location"]
    monkeypatch.setenv("FORWARD_PAGES", "0")
    assert c.get("/pinned", base_url=OLD, headers=TAB).status_code == 200
