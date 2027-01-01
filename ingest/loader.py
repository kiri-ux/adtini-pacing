"""Load the S3 drops.

Two kinds land in the same prefix and are told apart by filename:

* `client-serve*` - delivery. Each drop is a rolling window (the 2026-09-21
  file carries every day back to 2026-08-22), so days arrive many times over
  and later numbers supersede earlier ones. Rows are upserted on their grain
  rather than appended.
* `orders*` - the sold side, upserted into the order book.
"""
from __future__ import annotations

import datetime as dt
import io
import logging
import os
import tempfile
from dataclasses import dataclass, field

import pandas as pd
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from sqlalchemy import delete, func, literal as sa_literal, select as sa_select, true as sa_true

from db import engine, session_scope
from ingest import orders as orders_file
from ingest import s3
from ingest.normalize import normalize
import rollups
from models import DailyDelivery, DeliveryStaging, IngestedFile

DELIVERY = "delivery"
ORDERS = "orders"


def classify(key: str) -> str | None:
    """Which kind of drop a key is, from its filename.

    Returns None for anything unrecognised, which is skipped rather than
    guessed at - a new export landing in this prefix should be noticed, not
    half-read into the wrong table.
    """
    name = key.rsplit("/", 1)[-1].lower()
    if name.startswith("client-serve"):
        return DELIVERY
    if name.startswith("orders"):
        return ORDERS
    return None

log = logging.getLogger(__name__)

CHUNK = 1000
# Rows of CSV held in memory at once. A whole 69MB drop read at once peaks
# around 415MB, which does not fit beside a web worker on a 512MB instance.
CHUNK_ROWS = 20_000

# Everything except the grain and the primary key gets refreshed on conflict.
UPDATABLE = [
    # external_line_item_id is the join to the order book. Leaving it out of
    # this list meant the merge never wrote it, so no delivery ever found its
    # line item: every order read as nothing delivered.
    "business_unit", "client_name", "external_order_id", "external_line_item_id",
    "order_level_name",
    "line_item_name", "strategy_name", "strategy_type", "product", "restricted",
    "campaign_name", "campaign_start_date", "impressions", "clicks", "cost",
    "conversions", "viewthroughs", "click_conversions", "goal_cpm",
]


@dataclass
class IngestResult:
    files_seen: int = 0
    files_loaded: int = 0
    files_skipped: int = 0
    files_unknown: int = 0
    files_too_big: int = 0
    rows_written: int = 0
    delivery_loaded: int = 0
    orders_loaded: int = 0
    # Rows on a campaign-day a file covered that the file did not mention.
    stale_rows: int = 0
    order_book: str | None = None
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"{self.delivery_loaded} delivery and {self.orders_loaded} orders files loaded",
            f"{self.files_skipped} already current",
            f"{self.rows_written:,} delivery rows",
        ]
        if self.files_unknown:
            parts.append(f"{self.files_unknown} unrecognised")
        if self.files_too_big:
            parts.append(f"{self.files_too_big} over the size limit")
        if self.stale_rows:
            parts.append(f"{self.stale_rows:,} rows a newer file no longer mentions")
        if self.order_book:
            parts.append(self.order_book)
        if self.errors:
            parts.append(f"{len(self.errors)} failed")
        return "; ".join(parts)


def _insert(table):
    return sqlite_insert(table) if engine.dialect.name == "sqlite" else pg_insert(table)


def upsert_rows(session, frame: pd.DataFrame) -> int:
    """Write a normalized frame, replacing any row already on that grain."""
    if frame.empty:
        return 0

    records = frame.to_dict("records")
    written = 0
    table = DailyDelivery.__table__

    for start in range(0, len(records), CHUNK):
        batch = records[start : start + CHUNK]
        stmt = _insert(table).values(batch)
        stmt = stmt.on_conflict_do_update(
            index_elements=["date", "data_source", "campaign_id", "strategy_id"],
            set_={col: getattr(stmt.excluded, col) for col in UPDATABLE},
        )
        session.execute(stmt)
        written += len(batch)

    rollups.changed(session, set(frame["date"]))
    return written


# The columns the merge carries across, and how.
_GRAIN = ["date", "data_source", "campaign_id", "strategy_id"]
_METRICS = [
    "impressions", "clicks", "cost", "conversions", "viewthroughs",
    "click_conversions",
]
_ATTRS = [c for c in UPDATABLE if c not in _METRICS]


def _merge_staging(session) -> int:
    """Fold staging into `daily_delivery`, summing each grain exactly once.

    Attributes are taken with MIN rather than "first": they are display
    labels that repeat across a grain's rows, and MIN is the deterministic
    choice both engines agree on.
    """
    staging = DeliveryStaging.__table__
    grouped = (
        sa_select(
            *[staging.c[name] for name in _GRAIN],
            *[func.min(staging.c[name]).label(name) for name in _ATTRS],
            *[func.sum(staging.c[name]).label(name) for name in _METRICS],
        )
        .group_by(*[staging.c[name] for name in _GRAIN])
        .subquery()
    )

    columns = _GRAIN + _ATTRS + _METRICS
    # `WHERE true` is load-bearing on SQLite: in `INSERT ... SELECT ... ON
    # CONFLICT` its parser cannot tell the ON of the upsert from the ON of a
    # join, and a WHERE clause on the SELECT resolves it. Postgres is happy
    # either way.
    stmt = _insert(DailyDelivery.__table__).from_select(
        columns,
        sa_select(*[grouped.c[name] for name in columns]).where(sa_true()),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=_GRAIN,
        set_={name: getattr(stmt.excluded, name) for name in UPDATABLE},
    )
    session.execute(stmt)
    rollups.changed(session, session.execute(sa_select(staging.c.date).distinct()).scalars())
    return session.execute(
        sa_select(func.count()).select_from(grouped)
    ).scalar() or 0


def count_stale(session) -> tuple[int, float]:
    """Rows already stored that this file no longer mentions.

    The merge replaces per grain - (date, source, campaign, strategy) - not
    per day. A strategy that stops mid-flight and drops out of later reports,
    rather than reporting zeroes, leaves its rows in place and the day reads
    high by whatever it last served.

    Scoped to the campaign-days this file actually covers, so a report about
    one order says nothing about any other. Counted, never deleted: deleting
    on the strength of a report that may be partial is how real delivery gets
    wiped, and the count is what says whether the case happens at all.

    Call before the merge, while `daily_delivery` still holds only what was
    there before this file.
    """
    staging = DeliveryStaging.__table__
    stored = DailyDelivery.__table__

    covers = (
        sa_select(sa_literal(1))
        .where(staging.c.date == stored.c.date)
        .where(staging.c.data_source == stored.c.data_source)
        .where(staging.c.campaign_id == stored.c.campaign_id)
        .exists()
    )
    mentions = covers.where(staging.c.strategy_id == stored.c.strategy_id)

    # Capped: on a bulk history file this query ran for days, and each
    # stopped run left it going on the server, starving every later load.
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    pg = session.get_bind().dialect.name == "postgresql"
    savepoint = session.begin_nested()
    try:
        if pg:
            session.execute(text("SET LOCAL statement_timeout = '120s'"))
        row = session.execute(
            sa_select(
                func.count(),
                func.coalesce(func.sum(stored.c.impressions), 0.0),
            ).where(covers).where(~mentions)
        ).one()
        if pg:
            session.execute(text("SET LOCAL statement_timeout = 0"))
        savepoint.commit()
    except OperationalError:
        savepoint.rollback()
        log.warning("stale count took over 120s, skipped")
        return 0, 0.0
    return int(row[0] or 0), float(row[1] or 0.0)


def stop_orphaned_queries(session, older_than_minutes: int = 30) -> int:
    """End stale-count queries left running by a load that was stopped."""
    from sqlalchemy import text

    if session.get_bind().dialect.name != "postgresql":
        return 0
    try:
        return len(session.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND state = 'active' AND query LIKE 'SELECT count(*) AS count_1, "
            "coalesce(sum(daily_delivery.impressions)%' "
            "AND now() - query_start > make_interval(mins => :mins)"
        ), {"mins": older_than_minutes}).all())
    except Exception:  # not Postgres (tests) or no permission
        log.exception("could not stop orphaned queries")
        return 0


def load_delivery_file(
    session,
    path,
    source_label: str = "upload",
    only_order: str | None = None,
) -> tuple[int, dict]:
    """Read a delivery CSV from disk in chunks and store it.

    `only_order` keeps just the rows carrying that order id. A file uploaded
    from an order page is uploaded for that order, and a drop that happens to
    carry the rest of the book should not arrive through a page that says it
    is about one - the buyer would have no way of knowing it had.

    Returns (rows written, a small summary) - never the frame, which is the
    thing that must not be held.
    """
    session.execute(delete(DeliveryStaging))

    rows_read = 0
    min_date = max_date = None
    staging = DeliveryStaging.__table__

    # dtype=str keeps 17-digit Meta campaign ids out of float64, where they
    # lose their last digits. Numerics are coerced back in `normalize`.
    for chunk in pd.read_csv(path, dtype=str, low_memory=False, chunksize=CHUNK_ROWS):
        frame = normalize(chunk, aggregate=False)
        if only_order is not None and not frame.empty:
            frame = frame[frame["external_order_id"] == only_order]
        if frame.empty:
            continue
        rows_read += len(frame)
        low, high = frame["date"].min(), frame["date"].max()
        min_date = low if min_date is None else min(min_date, low)
        max_date = high if max_date is None else max(max_date, high)

        records = frame.to_dict("records")
        for start in range(0, len(records), CHUNK):
            session.execute(staging.insert().values(records[start : start + CHUNK]))
        del frame, records

    stale_rows, stale_impressions = count_stale(session)
    written = _merge_staging(session)
    session.execute(delete(DeliveryStaging))

    log.info("%s: %s rows -> %s stored", source_label, rows_read, written)
    if stale_rows:
        log.warning(
            "%s: %s rows on campaign-days this file covers are not in it "
            "(%.0f impressions)", source_label, stale_rows, stale_impressions,
        )
    return written, {
        "rows_read": rows_read, "min_date": min_date, "max_date": max_date,
        "stale_rows": stale_rows, "stale_impressions": stale_impressions,
    }


def load_bytes(session, raw_csv: bytes, source_label: str = "upload"):
    """Kept for tests and small in-memory loads."""
    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as handle:
        handle.write(raw_csv)
        path = handle.name
    try:
        return load_delivery_file(session, path, source_label)
    finally:
        os.unlink(path)


def load_orders_file(session, path, source_label: str = "upload"):
    """Read an orders CSV from disk in chunks and import it.

    Chunked for the same reason delivery is: these run to 830MB, and reading
    one whole took the container out. Chunking is safe here because a line
    item is upserted on its id - the same row arriving in two chunks updates
    itself twice rather than duplicating - and the import never overwrites a
    value it has with a blank.

    Returns (import result, a frame-shaped summary) - never the frame.
    """
    from orderbook import ImportResult, import_orders

    total = ImportResult()
    mapped: dict = {}
    unmapped: list = []
    rows_read = 0
    cache: dict = {}

    for chunk in pd.read_csv(path, dtype=str, low_memory=False, chunksize=CHUNK_ROWS):
        frame = orders_file.normalize(chunk)
        if not mapped:
            mapped, unmapped = frame.mapped, frame.unmapped
        rows_read += len(frame.rows)
        result = import_orders(session, frame, cache)
        for field_name in (
            "clients_added", "orders_added", "orders_updated", "line_items_added",
            "line_items_updated", "locked_skipped",
        ):
            setattr(total, field_name,
                    getattr(total, field_name) + getattr(result, field_name))
        del frame, chunk
        # Push the chunk's writes out and let go of everything the session is
        # still holding for them. Without this the identity map grows for the
        # whole file and a large export runs the process out of memory.
        session.flush()

    summary = orders_file.OrdersFrame(
        rows=pd.DataFrame(), mapped=mapped, unmapped=unmapped
    )
    log.info("%s: %s rows -> %s", source_label, rows_read, total.summary())
    return total, summary, rows_read


def load_orders_bytes(session, raw_csv: bytes, source_label: str = "upload"):
    """Kept for tests and small in-memory loads."""
    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as handle:
        handle.write(raw_csv)
        path = handle.name
    try:
        result, summary, _ = load_orders_file(session, path, source_label)
        return result, summary
    finally:
        os.unlink(path)


def run(
    force: bool = False,
    limit: int | None = None,
    only: str | None = None,
    max_bytes: int | None = None,
    kind: str | None = None,
) -> IngestResult:
    """Sweep the bucket and load anything new.

    `only` loads a single key and nothing else, which is how a file gets
    tried on its own. `max_bytes` skips anything larger, so a sweep is not
    held up by the multi-gigabyte bulk exports when the per-unit files say
    the same thing.

    `kind` narrows the sweep to one side of the drop. A re-read of the
    orders files is minutes; a re-read of everything is the delivery
    history, which is gigabytes and says nothing new about what was sold.

    Orders are loaded before delivery so a line item exists for delivery to
    join to on the same sweep. A file already logged with the same ETag is
    skipped, so the sweep is safe on a schedule and safe to re-run.
    """
    result = IngestResult()

    try:
        objects = s3.list_objects()
    except Exception as exc:  # credentials, bucket policy, network
        result.errors.append(f"could not list s3: {exc}")
        return result

    result.files_seen = len(objects)
    if only:
        objects = [o for o in objects if o.key == only]
        if not objects:
            result.errors.append(f"no such file in the bucket: {only}")
            return result
    elif max_bytes:
        skipped = [o for o in objects if o.size > max_bytes]
        for obj in skipped:
            log.info("skipping %s (%.0f MB, over the size limit)", obj.key, obj.size / 1e6)
        objects = [o for o in objects if o.size <= max_bytes]
        result.files_too_big = len(skipped)
    if limit:
        objects = objects[-limit:]

    # Orders first, then delivery, each oldest key first so later drops win.
    wanted = (kind,) if kind else (ORDERS, DELIVERY)
    ordered: list[tuple[str, s3.S3Object]] = []
    for side in wanted:
        ordered += [(side, o) for o in objects if classify(o.key) == side]
    if not kind:
        result.files_unknown = len(objects) - len(ordered)

    # One transaction per file, not one for the sweep. A single transaction
    # around the whole run meant nothing was visible until it finished - the
    # page sat empty for its duration - and a restart rolled back every file
    # including the log rows that make the next run skip them, so the sweep
    # was not resumable at all.
    with session_scope() as session:
        stopped = stop_orphaned_queries(session)
        if stopped:
            log.info("stopped %d orphaned stale-count queries", stopped)

    with session_scope() as session:
        seen = {
            row.s3_key: (row.etag, row.status)
            for row in session.execute(select(IngestedFile)).scalars().all()
        }

    for side, obj in ordered:
        etag, status = seen.get(obj.key, (None, None))
        if etag == obj.etag and status == "ok" and not force:
            result.files_skipped += 1
            continue

        path = None
        try:
            # Logged before the work, not after: a delivery file is about a
            # minute and logging only on completion looks like a stall.
            log.info("reading %s (%s, %.1f MB)", obj.key, side, obj.size / 1e6)
            # And recorded before the work, in its own transaction, so the
            # page can show the file as in flight instead of looking idle
            # for the minute it takes.
            with session_scope() as session:
                _log_file(session, obj, kind=side, status="loading")
            path = s3.fetch_csv_file(obj.key)
            with session_scope() as session:
                if side == DELIVERY:
                    written, summary = load_delivery_file(session, path, obj.key)
                    result.delivery_loaded += 1
                    result.rows_written += written
                    _log_file(
                        session, obj, kind=side, status="ok",
                        rows_read=summary["rows_read"], rows_written=written,
                        min_date=summary["min_date"], max_date=summary["max_date"],
                        stale_rows=summary["stale_rows"],
                        stale_impressions=summary["stale_impressions"],
                    )
                    result.stale_rows += summary["stale_rows"]
                else:
                    imported, summary, rows_read = load_orders_file(
                        session, path, obj.key
                    )
                    result.orders_loaded += 1
                    _log_file(
                        session, obj, kind=side, status="ok",
                        rows_read=rows_read,
                        rows_written=imported.line_items_added + imported.line_items_updated,
                        message=imported.summary(),
                        unmapped=summary.unmapped_note,
                    )
        except Exception as exc:
            log.exception("ingest failed for %s", obj.key)
            result.errors.append(f"{obj.key}: {exc}")
            # Its own transaction, so the failure is recorded even though the
            # one that was loading it rolled back.
            with session_scope() as session:
                _log_file(session, obj, kind=side, status="error", message=str(exc))
            continue
        finally:
            if path and os.path.exists(path):
                os.unlink(path)

        result.files_loaded += 1

    # Delivery with no order record still has to be visible.
    if result.rows_written:
        from orderbook import adopt_unmatched_delivery

        with session_scope() as session:
            result.order_book = adopt_unmatched_delivery(session).summary()

    return result


def _log_file(
    session,
    obj: s3.S3Object,
    *,
    kind: str,
    status: str,
    message: str | None = None,
    rows_read: int | None = None,
    rows_written: int | None = None,
    min_date: dt.date | None = None,
    max_date: dt.date | None = None,
    unmapped: str | None = None,
    stale_rows: int | None = None,
    stale_impressions: float | None = None,
) -> None:
    # Looked up in this session rather than carried in: the row read when the
    # sweep started belongs to a transaction that has since closed.
    record = session.execute(
        select(IngestedFile).where(IngestedFile.s3_key == obj.key)
    ).scalar_one_or_none() or IngestedFile(s3_key=obj.key)
    record.kind = kind
    record.unmapped_columns = unmapped
    record.etag = obj.etag
    record.size_bytes = obj.size
    record.status = status
    record.message = message
    record.rows_read = rows_read
    record.rows_written = rows_written
    record.min_date = min_date
    record.max_date = max_date
    record.stale_rows = stale_rows
    record.stale_impressions = stale_impressions
    record.ingested_at = dt.datetime.utcnow()
    session.add(record)
    session.flush()
