"""Monthly Impressions shows on the site, not only as a download."""
from __future__ import annotations

import time

from tests.test_details import site  # noqa: F401  (fixture)


def _get(client, url):
    for _ in range(100):
        r = client.get(url)
        if "Building" not in r.get_data(as_text=True):
            return r
        time.sleep(0.1)
    return r


def test_monthly_page_renders_tabs_and_pickers(site):  # noqa: F811
    app_module, _ = site
    client = app_module.app.test_client()
    with client.session_transaction() as s:
        s["ok"] = True
    app_module._MONTHLY_CACHE.clear()
    r = _get(client, "/monthly")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Last month" in html and "This month to date" in html and "Previous months" in html
    assert "All buyers" in html and "Download .xlsx" in html and "Under pace" in html


def test_month_to_date_paces_against_on_pace():
    from monthly import ReportRow
    row = ReportRow(partner="p", client="c", buyer="b", is_money=False,
                    monthly_goal=1000, monthly_serve=300, on_pace=400, mtd=True)
    assert abs(row.pacing - 0.25) < 1e-9
    row.mtd = False
    assert abs(row.pacing - 0.70) < 1e-9
