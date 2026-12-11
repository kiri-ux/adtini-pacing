"""Turn a raw client-serve CSV into rows the pacing engine can read.

The export is not clean: the header carries two columns both named
`goal_cpm_`, `order_id` is blank for Adlib and beta orders, and the same
(date, campaign, strategy) can appear several times when a strategy runs more
than one creative. Everything that depends on those quirks lives here.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re

import pandas as pd

# Source column -> our column. Anything not listed is dropped.
COLUMN_MAP = {
    "business_unit": "business_unit",
    "client": "client_name",
    "impressions": "impressions",
    "clicks": "clicks",
    "internal_cost": "cost",
    "goal_internal_cpm": "goal_cpm",
    "campaign_name": "campaign_name",
    "campaign_id": "campaign_id",
    "campaign_start_date": "campaign_start_date",
    "data_source_name": "data_source",
    "date": "date",
    "line_item_name": "line_item_name",
    "line_item_id": "external_line_item_id",
    "order_id": "external_order_id",
    "order_level_name": "order_level_name",
    "product": "product",
    "restricted": "restricted",
    "strategy_id": "strategy_id",
    "strategy_name": "strategy_name",
    "strategy_type": "strategy_type",
    "total_conversions": "conversions",
    "viewthroughs": "viewthroughs",
    "click_conversions": "click_conversions",
}

NUMERIC = [
    "impressions", "clicks", "cost", "conversions", "viewthroughs",
    "click_conversions", "goal_cpm",
]

# The grain we store. Duplicates within it are summed, not dropped.
GRAIN = ["date", "data_source", "campaign_id", "strategy_id"]

# Carried through on the first row of each group, for display only.
ATTRS = [
    "business_unit", "client_name", "external_order_id", "external_line_item_id",
    "order_level_name",
    "line_item_name", "strategy_name", "strategy_type", "product",
    "restricted", "campaign_name", "campaign_start_date", "goal_cpm",
]

FILENAME_DATE = re.compile(r"(\d{8})")


def file_date(key: str) -> dt.date | None:
    """The snapshot date baked into `client-serve_20260921_1202_0.csv`."""
    match = FILENAME_DATE.search(key.rsplit("/", 1)[-1])
    if not match:
        return None
    try:
        return dt.datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


# Identifier columns are varchar(64). A synthetic key built from a name
# overruns that - strategy names run to 130 characters - and Postgres
# rejects the row where SQLite would silently keep it.
KEY_PREFIX_CHARS = 40


def name_key(prefix: str, name: str) -> str:
    """A bounded, stable key for a row the feed gave no id.

    Readable at a glance and unique beyond the part that is readable: the
    first 40 characters of the name, then a hash of the whole of it, so two
    line items that share an opening still get different keys.
    """
    text = (name or "").strip()
    if not text:
        return f"{prefix}:"
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}:{text[:KEY_PREFIX_CHARS]}:{digest}"


# Identifier columns are varchar(64), and the feed does not respect that:
# `line_item_id` sometimes carries a name rather than an id.
MAX_ID = 64


def bound_id(value: str) -> str:
    """Keep an identifier inside the column it has to fit in.

    Anything over the limit is truncated and given a hash of the whole
    original, so it stays unique and still reads as itself. Real ids - the
    numeric ones the orders file joins on - are far below the limit and pass
    through untouched, so the join is unaffected.
    """
    if len(value) <= MAX_ID:
        return value
    digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
    return value[: MAX_ID - 9] + ":" + digest


def _clean_id(value: object) -> str:
    """Identifiers arrive as floats, with stray whitespace, or not at all.

    pandas reads a column of large numeric ids as float64, so `52753` comes
    back as `52753.0` and a 17-digit Meta id as `1.2025118369771054e+17`.
    Reading as string up front avoids the second case; this handles the rest.
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "none", "<na>"}:
        return ""
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text


def normalize(raw: pd.DataFrame, aggregate: bool = True) -> pd.DataFrame:
    """Map and clean one CSV's worth of rows, optionally aggregating.

    `aggregate=False` is for chunked loads, where summing has to happen once
    over the whole file rather than per chunk - a grain that straddles a
    chunk boundary would otherwise be counted from only its last chunk.
    """
    # Duplicate header names become `goal_cpm_` and `goal_cpm_.1`; neither is
    # the one we want, so they are simply not in COLUMN_MAP.
    present = {src: dst for src, dst in COLUMN_MAP.items() if src in raw.columns}
    missing = set(GRAIN) - set(present.values()) - {"date"}
    if "date" not in present.values():
        raise ValueError("client-serve export has no `date` column")

    df = raw[list(present)].rename(columns=present).copy()

    for col in ("campaign_id", "strategy_id", "external_order_id",
                "external_line_item_id"):
        if col in df.columns:
            df[col] = df[col].map(_clean_id)
        else:
            df[col] = ""

    if "data_source" not in df.columns:
        df["data_source"] = ""
    df["data_source"] = df["data_source"].fillna("").astype(str).str.strip()

    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
    df = df[df["date"].notna()]
    if "campaign_start_date" in df.columns:
        df["campaign_start_date"] = pd.to_datetime(
            df["campaign_start_date"], errors="coerce"
        ).dt.date
    else:
        df["campaign_start_date"] = None

    for col in NUMERIC:
        if col not in df.columns:
            df[col] = 0.0
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    for col in ATTRS:
        if col not in df.columns:
            df[col] = None

    # A strategy with no id of its own still has to land somewhere distinct,
    # otherwise every unidentified strategy in a campaign collapses into one
    # row. Fall back to the strategy name, then the line item name.
    fallback = (
        df["strategy_name"].fillna("").astype(str).str.strip()
        .where(lambda s: s != "", df["line_item_name"].fillna("").astype(str).str.strip())
    )
    df["strategy_id"] = df["strategy_id"].where(
        df["strategy_id"] != "", fallback.map(lambda v: name_key("name", v))
    )
    campaign_fallback = df["external_order_id"].where(
        df["external_order_id"] != "",
        df["order_level_name"].fillna("").astype(str).str.strip(),
    )
    df["campaign_id"] = df["campaign_id"].where(
        df["campaign_id"] != "", campaign_fallback.map(lambda v: name_key("order", v))
    )

    # A blank line item id is the join key to the orders file, so leaving it
    # empty would collapse every unidentified line item in the feed into one
    # bucket - 3% of rows, across hundreds of unrelated orders. Give it a
    # deterministic key of its own instead, derived from the names the feed
    # does carry, so it stays separable and `adopt_unmatched_delivery` can
    # build the same key on the other side.
    line_item_fallback = (
        df["line_item_name"].fillna("").astype(str).str.strip()
        .where(lambda s: s != "", df["order_level_name"].fillna("").astype(str).str.strip())
    )
    df["external_line_item_id"] = df["external_line_item_id"].where(
        df["external_line_item_id"] != "",
        line_item_fallback.map(lambda v: name_key("name", v)),
    )

    for col in ("campaign_id", "strategy_id", "external_order_id",
                "external_line_item_id"):
        df[col] = df[col].map(bound_id)

    # Since 10/1 the feed repeats each strategy-day as a zero row with a blank
    # order id beside the real one. Taking the grain's "first" (or the merge's
    # MIN) order id picked the blank, so the day never reached its order: half
    # of November read as unserved. Blank becomes null, which both skip.
    df["external_order_id"] = df["external_order_id"].where(
        df["external_order_id"] != "", None
    )

    if not aggregate:
        out = df[GRAIN + [c for c in NUMERIC if c != "goal_cpm"] + ATTRS].copy()
        # Straight to the database, so pandas' own missing values have to go:
        # a NaT date and a NaN string both reach the driver as a float and
        # fail there. The aggregating path never hit this because groupby
        # turned them into None on the way through.
        for column in ATTRS:
            out[column] = out[column].astype(object).where(out[column].notna(), None)
        return out

    agg = {col: "sum" for col in NUMERIC if col != "goal_cpm"}
    agg.update({col: "first" for col in ATTRS})
    return df.groupby(GRAIN, as_index=False, dropna=False).agg(agg)
