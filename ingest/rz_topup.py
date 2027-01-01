"""Fill in delivery the S3 export dropped, from RZ's own per-day numbers.

Each client-serve drop only carries the last three days. A day that was
incomplete, zero, or missing for a campaign when it last fell in that window
is never sent again, so S3 ends up short of RZ: new campaigns lose the days
before they joined the export, some days sit at 0, and a second campaign on a
line can be missing for days. Nov 2026 was ~710k impressions short across
TikTok, Meta, Mobile Conquesting and LinkedIn. StackAdapt and AdLib match.

Every night, for each day of last month and this month, RZ's total per
campaign name is compared with what S3 stored for it. Any shortfall becomes
one extra row on the same campaign and line item (strategy id `rztop:...`).
The rows are recomputed every run, so a later S3 correction shrinks or
removes them.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from sqlalchemy import delete, select

from ingest.normalize import bound_id, name_key
from models import DailyDelivery

log = logging.getLogger(__name__)

# RZ service id -> (S3 data_source_name, RZ field holding the campaign name).
SERVICES = {
    282: ("TikTok Ads", "campaign_name"),
    39: ("Facebook & Instagram Targeting", "name"),
    194: ("LinkedIn Targeting", "name"),
}
PATH = (
    "/server/api/services/{sid}/data/cgn?daterange={d}%7C{d}"
    "&fields=client_name,{name},campaign_id,ImpressionCount,ClickCount"
    "&groupby=customer_id,campaign_id&datatable=true&page={page},1000"
)
# Sources whose RZ data view the bot can't read field by field. RZ's combined
# Channels category (what Laura's Internal Orders Data dashboard reads) has
# every campaign by name, so these are topped up per line: RZ's campaigns
# whose name ends in a line id, against everything stored for that line-day.
# AdLib lost the days before a campaign joined the export too (Gallup CTV
# 140572 ran from 11/19, S3 from 11/27: 117k in RZ, 41k stored).
# Mobile Conquesting is here too: the bot login gets "'name' cannot be
# selected" from service 96 (kiri's login can), so every MC day failed.
# StackAdapt drops days too (Lost River Cave DOOH Nov: 25,239 in RZ, 18,768 stored).
CATEGORY_SOURCES = ["Adlib Database", "Display Mobile Conquesting**", "StackAdapt"]
CATEGORY_PATH = (
    "/server/api/categories/46/data/20?aggregate=false&daterange={d}%7C{d}"
    "&fields=category_metric_1632,category_metric_309,category_metric_310,category_metric_311"
    "&groupby=category_metric_1632,category_metric_309&datatable=true&page={page},1000"
)
PREFIX = "rztop"
# Ignore rounding-sized gaps.
MIN_GAP = 20
LINE_ID = re.compile(r"-\s*(\d{5,7})\b")
ORDER_ID = re.compile(r"#\s*(\d{4,6})\b")

COPY = [
    "business_unit", "client_name", "external_order_id", "external_line_item_id",
    "order_level_name", "line_item_name", "strategy_name", "strategy_type",
    "product", "restricted", "campaign_name", "campaign_start_date", "goal_cpm",
]


def key(name) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def _same(value):
    """One copy of a repeated string: names repeat on every day of the window,
    and a copy per row ran the nightly job out of its 512 MB."""
    return sys.intern(value) if type(value) is str else value


def window(today: dt.date) -> tuple[dt.date, dt.date]:
    """First of last month through yesterday."""
    first = today.replace(day=1)
    start = (first - dt.timedelta(days=1)).replace(day=1)
    return start, today - dt.timedelta(days=1)


def fetch_day(client, sid: int, day: dt.date) -> list[dict]:
    """RZ rows for one service and day: {name, client, imps, clicks}."""
    name_field = SERVICES[sid][1]
    out, page = [], 0
    while True:
        data = client.call("GET", PATH.format(sid=sid, d=day.isoformat(), name=name_field, page=page))
        rows = (((data or {}).get("data") or {}).get("aaData")) or []
        for r in rows:
            out.append({
                "name": _same(r.get(name_field) or ""),
                "client": _same(r.get("client_name") or ""),
                "imps": float(r.get("ImpressionCount") or 0),
                "clicks": float(r.get("ClickCount") or 0),
            })
        if len(rows) < 1000:
            return out
        page += 1


def fetch_category_day(client, day: dt.date) -> list[dict]:
    """What RZ has for one day, all channels: {name, client, imps, clicks}.

    One row per line id and client, not per campaign: `plan_by_line` only
    reads those totals, and every campaign of two months does not fit."""
    out: dict[tuple, dict] = {}
    page = 0
    while True:
        data = client.call("GET", CATEGORY_PATH.format(d=day.isoformat(), page=page))
        rows = (((data or {}).get("data") or {}).get("aaData")) or []
        for r in rows:
            name = r.get("category_metric_309") or ""
            client_name = r.get("category_metric_1632") or ""
            row = out.setdefault((line_of(name), client_name), {
                "name": _same(name), "client": _same(client_name), "imps": 0.0, "clicks": 0.0,
            })
            row["imps"] += float(r.get("category_metric_310") or 0)
            row["clicks"] += float(r.get("category_metric_311") or 0)
        if len(rows) < 1000:
            return list(out.values())
        page += 1


def line_of(name) -> str | None:
    """The line id RZ puts at the end of a campaign name ("... - 140572 - Mobile")."""
    found = LINE_ID.findall(str(name or ""))
    return found[-1] if found else None


def plan_by_line(source: str, rz_by_day: dict[dt.date, list[dict]], stored: list[dict],
                 line_day: dict[tuple, tuple[float, float]],
                 client_day: dict[tuple, float] | None = None) -> list[dict]:
    """Top-up rows for a source matched on line ids.

    `stored` are this source's S3 rows in the window (its own top-ups
    excluded); only their lines are topped up. `line_day` is (impressions,
    clicks) per (date, line id) across every source, so a line that also
    runs elsewhere is never lifted past RZ's total for it.

    `client_day` is impressions per (date, client key) across every source.
    No client-day goes past RZ's own total for the client: RZ can name a
    renewal's campaign with the old line id while S3 files it under the new
    one (Field of Dreams Nov: "- 133917" in RZ, 139275 in S3), and the old
    line would otherwise get the whole month again (+198k).
    """
    by_line: dict[str, list[dict]] = defaultdict(list)
    for r in stored:
        if r.get("external_line_item_id"):
            by_line[str(r["external_line_item_id"])].append(r)
    out = []
    for day, rows in sorted(rz_by_day.items()):
        rz: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        client_of: dict[str, str] = {}
        rz_client: dict[str, float] = defaultdict(float)
        for r in rows:
            rz_client[key(r["client"])] += r["imps"]
            line = line_of(r["name"])
            if line and line in by_line:
                rz[line][0] += r["imps"]
                rz[line][1] += r["clicks"]
                client_of.setdefault(line, key(r["client"]))
        room = None if client_day is None else {
            c: v - client_day.get((day, c), 0.0) for c, v in rz_client.items()}
        for line, (imps, clicks) in sorted(rz.items()):
            have_imps, have_clicks = line_day.get((day, line), (0.0, 0.0))
            gap = imps - have_imps
            if room is not None:
                gap = min(gap, room.get(client_of[line], 0.0))
            if gap < max(MIN_GAP, imps * 0.005):
                continue
            if room is not None:
                room[client_of[line]] -= gap
            matched = by_line[line]
            base = max(matched, key=lambda r: (r["date"], r["impressions"] or 0))
            total = sum(r["impressions"] or 0 for r in matched)
            cost = sum(r["cost"] or 0 for r in matched)
            row = {c: base.get(c) for c in COPY}
            row.update(
                date=day,
                data_source=source,
                campaign_id=bound_id(base["campaign_id"]),
                strategy_id=f"{PREFIX}:line:{line}",
                impressions=round(gap),
                clicks=round(max(0.0, clicks - have_clicks)),
                cost=round(gap * (cost / total if total else 0.0), 2),
                conversions=0.0,
                viewthroughs=0.0,
                click_conversions=0.0,
            )
            out.append(row)
    return out


def _client_days(session, source: str, start: dt.date, end: dt.date) -> dict:
    """Impressions per (date, client key), every source, minus this source's
    own top-ups (they are being replaced)."""
    from sqlalchemy import and_, func, not_

    own_topup = and_(DailyDelivery.data_source == source,
                     DailyDelivery.strategy_id.like(PREFIX + ":%"))
    out: dict[tuple, float] = defaultdict(float)
    for d, client, imps in session.execute(
        select(DailyDelivery.date, DailyDelivery.client_name, func.sum(DailyDelivery.impressions))
        .where(DailyDelivery.date >= start, DailyDelivery.date <= end, not_(own_topup))
        .group_by(DailyDelivery.date, DailyDelivery.client_name)
    ):
        out[(d, key(client))] += float(imps or 0)
    return out


def _line_days(session, source: str, lines, start: dt.date, end: dt.date) -> dict:
    """(impressions, clicks) per (date, line id), every source, minus this
    source's own top-ups (they are being replaced)."""
    from sqlalchemy import and_, func, not_

    lines = sorted({str(x) for x in lines if x})
    if not lines:
        return {}
    own_topup = and_(DailyDelivery.data_source == source,
                     DailyDelivery.strategy_id.like(PREFIX + ":%"))
    rows = session.execute(
        select(DailyDelivery.date, DailyDelivery.external_line_item_id,
               func.sum(DailyDelivery.impressions), func.sum(DailyDelivery.clicks))
        .where(DailyDelivery.date >= start, DailyDelivery.date <= end,
               DailyDelivery.external_line_item_id.in_(lines), not_(own_topup))
        .group_by(DailyDelivery.date, DailyDelivery.external_line_item_id)
    ).all()
    return {(d, str(line)): (float(i or 0), float(c or 0)) for d, line, i, c in rows}


def plan(source: str, rz_by_day: dict[dt.date, list[dict]], stored: list[dict]) -> list[dict]:
    """Top-up rows for one data source.

    `stored` are the S3 rows already in daily_delivery for the window (top-up
    rows excluded): dicts with date, campaign_id, impressions, clicks, cost
    and the COPY attributes. An RZ name matches S3's campaign name, or its
    strategy name where RZ names the strategy (LinkedIn).
    """
    by_campaign: dict[str, list[dict]] = defaultdict(list)
    by_strategy: dict[str, list[dict]] = defaultdict(list)
    for r in stored:
        by_campaign[key(r.get("campaign_name"))].append(r)
        by_strategy[key(r.get("strategy_name"))].append(r)
    product = Counter(r.get("product") for r in stored if r.get("product")).most_common(1)

    s3_client: dict[tuple, float] = defaultdict(float)
    for r in stored:
        s3_client[(r["date"], key(r.get("client_name")))] += r["impressions"] or 0

    out = []
    for day, rows in sorted(rz_by_day.items()):
        rz_client: dict[str, float] = defaultdict(float)
        for r in rows:
            rz_client[key(r["client"])] += r["imps"]
        # Never lift a client-day past RZ's own total, whatever the names say.
        room = {c: v - s3_client.get((day, c), 0.0) for c, v in rz_client.items()}
        rz: dict[str, dict] = {}
        for r in rows:
            k = key(r["name"])
            if not k:
                continue
            agg = rz.setdefault(k, {"name": r["name"], "client": r["client"], "imps": 0.0, "clicks": 0.0})
            agg["imps"] += r["imps"]
            agg["clicks"] += r["clicks"]
        for k, agg in sorted(rz.items(), key=lambda kv: -kv[1]["imps"]):
            matched = by_campaign.get(k) or by_strategy.get(k) or []
            have = [r for r in matched if r["date"] == day]
            gap = agg["imps"] - sum(r["impressions"] or 0 for r in have)
            gap = min(gap, room.get(key(agg["client"]), 0.0))
            if gap < max(MIN_GAP, agg["imps"] * 0.005):
                continue
            room[key(agg["client"])] -= gap
            clicks = max(0.0, agg["clicks"] - sum(r["clicks"] or 0 for r in have))
            if matched:
                # Newest row carries the current line item and names.
                base = max(matched, key=lambda r: r["date"])
                imps = sum(r["impressions"] or 0 for r in matched)
                cost = sum(r["cost"] or 0 for r in matched)
                row = {c: base.get(c) for c in COPY}
                campaign_id = base["campaign_id"]
                cost_per = cost / imps if imps else 0.0
            else:
                line = LINE_ID.search(agg["name"])
                order = ORDER_ID.search(agg["name"])
                row = {c: None for c in COPY}
                row.update(
                    client_name=agg["client"] or None,
                    campaign_name=agg["name"],
                    order_level_name=agg["name"],
                    line_item_name=agg["name"],
                    strategy_name=agg["name"],
                    product=product[0][0] if product else None,
                    external_line_item_id=line.group(1) if line else name_key("name", agg["name"]),
                    external_order_id=order.group(1) if order else None,
                )
                campaign_id = name_key(PREFIX, agg["name"])
                cost_per = 0.0
            row.update(
                date=day,
                data_source=source,
                campaign_id=bound_id(campaign_id),
                strategy_id=name_key(PREFIX, agg["name"]),
                impressions=round(gap),
                clicks=round(clicks),
                cost=round(gap * cost_per, 2),
                conversions=0.0,
                viewthroughs=0.0,
                click_conversions=0.0,
            )
            out.append(row)
    return out


@dataclass
class Result:
    rows: int = 0
    impressions: float = 0.0
    removed: int = 0
    errors: int = 0

    def summary(self) -> str:
        return (f"{self.rows} rows, {round(self.impressions):,} impressions added, "
                f"{self.removed} old rows replaced, {self.errors} RZ calls failed")


def _stored(session, source: str, start: dt.date, end: dt.date):
    """This source's S3 rows in the window, read a few thousand at a time."""
    cols = [DailyDelivery.date, DailyDelivery.campaign_id, DailyDelivery.strategy_id,
            DailyDelivery.impressions, DailyDelivery.clicks, DailyDelivery.cost] + [
        getattr(DailyDelivery, c) for c in COPY]
    names = ["date", "campaign_id", "strategy_id", "impressions", "clicks", "cost"] + COPY
    rows = session.execute(
        select(*cols).where(
            DailyDelivery.data_source == source,
            DailyDelivery.date >= start, DailyDelivery.date <= end,
            ~DailyDelivery.strategy_id.like(PREFIX + ":%"),
        ).execution_options(yield_per=2000)
    )
    for r in rows:
        yield dict(zip(names, map(_same, r)))


def by_line_totals(rows) -> list[dict]:
    """One row per line: its newest row's names, with the line's whole
    impressions and cost. All `plan_by_line` needs, at a fraction of the size."""
    best: dict[str, dict] = {}
    totals: dict[str, list[float]] = {}
    for r in rows:
        line = r.get("external_line_item_id")
        if not line:
            continue
        line = str(line)
        t = totals.setdefault(line, [0.0, 0.0])
        t[0] += r["impressions"] or 0
        t[1] += r["cost"] or 0
        kept = best.get(line)
        if kept is None or (r["date"], r["impressions"] or 0) > (kept["date"], kept["impressions"] or 0):
            best[line] = r
    return [{**r, "impressions": totals[line][0], "cost": totals[line][1]}
            for line, r in best.items()]


def run(client, session_scope, today: dt.date | None = None,
        start: dt.date | None = None, end: dt.date | None = None) -> Result:
    from ingest.loader import upsert_rows
    import memory
    import pandas as pd
    import rollups

    today = today or dt.date.today()
    w_start, w_end = window(today)
    start, end = start or w_start, end or w_end
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    result = Result()

    def get(job):
        sid, d = job
        for attempt in range(3):
            try:
                if sid == "category":
                    return sid, d, fetch_category_day(client, d)
                return sid, d, fetch_day(client, sid, d)
            except Exception as exc:  # one bad day must not stop the rest
                if attempt == 2:
                    log.warning("rz top-up: service %s %s failed: %s", sid, d, exc)
                    return sid, d, None
                time.sleep(2 * (attempt + 1))

    client.login()

    def fetch_days(sid) -> dict[dt.date, list[dict]] | None:
        """Every day of the window, or None when RZ failed on one."""
        found, ok = {}, True
        with ThreadPoolExecutor(2) as ex:
            for _, d, rows in ex.map(get, [(sid, d) for d in days]):
                if rows is None:
                    result.errors += 1
                    ok = False
                else:
                    found[d] = rows
        return found if ok else None

    def replace(session, source, rows):
        result.removed += session.execute(
            delete(DailyDelivery).where(
                DailyDelivery.data_source == source,
                DailyDelivery.date >= start, DailyDelivery.date <= end,
                DailyDelivery.strategy_id.like(PREFIX + ":%"),
            )
        ).rowcount or 0
        rollups.changed(session, days)
        for i in range(0, len(rows), 5000):
            upsert_rows(session, pd.DataFrame(rows[i:i + 5000]))
        result.rows += len(rows)
        result.impressions += sum(r["impressions"] for r in rows)

    # One source at a time: holding them all ran the job out of memory near
    # month end, when the window is longest.
    for sid, (source, _) in SERVICES.items():
        by_day = fetch_days(sid)
        if by_day is None:  # partial data would delete good top-ups
            continue
        with session_scope() as session:
            replace(session, source, plan(source, by_day, list(_stored(session, source, start, end))))
        del by_day
        memory.release()

    # After the per-service top-ups, so a line's other channels count as filled.
    by_day = fetch_days("category") if CATEGORY_SOURCES else None
    if by_day:
        for source in CATEGORY_SOURCES:
            with session_scope() as session:
                stored = by_line_totals(_stored(session, source, start, end))
                line_day = _line_days(
                    session, source, {r["external_line_item_id"] for r in stored}, start, end)
                client_day = _client_days(session, source, start, end)
                replace(session, source,
                        plan_by_line(source, by_day, stored, line_day, client_day))
            del stored, line_day, client_day
            memory.release()
    return result
