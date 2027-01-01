#!/usr/bin/env python
"""Pull new drops from S3 and bring the order book up to date.

Run on a schedule (Render Cron Job) shortly after the daily files land, and
also started on demand by the Data page. Safe to run more than once a day: a
drop already loaded with the same ETag is skipped, and days that arrive again
simply replace themselves.

The schema is the web service's pre-deploy step to apply; this only reads and
writes rows.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

# Python puts the *script's* directory on sys.path, not the working
# directory, so `python scripts/ingest.py` cannot see the app beside it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import get_settings  # noqa: E402
from db import session_scope  # noqa: E402
from ingest import loader  # noqa: E402
from orderbook import adopt_unmatched_delivery  # noqa: E402
import memory  # noqa: E402
import views  # noqa: E402


def step_done(log: logging.Logger, name: str) -> None:
    """Free what a step held and log the peak, so an out-of-memory stop shows where."""
    memory.release()
    log.info("%s done, peak %d MB", name, memory.peak_mb())


def draft_splits(log: logging.Logger, clean: bool = False) -> None:
    """Give every running order without a split a drafted one.

    Same as the Data page's button, so a new order has rows to pace by the
    morning it lands. Only fills gaps; a split that exists is never touched.

    `clean` (--clean-splits) also re-points leftover rows, adds second lines
    and resets old row CPMs. That pass takes about an hour and edits splits
    buyers already have. It crashed at the end every night and took the
    drafts with it, so it runs on its own, after they are saved.
    """
    import datetime as dt

    from sqlalchemy import func, select

    from models import IngestedFile

    try:
        with session_scope() as session:
            result = views.draft_missing_splits(session)
            log.info("splits: %s", result.summary())
            filled = views.fill_lone_rows(session)
            log.info("splits: %d single rows took the line's goals", filled)
            if result.strategies_added or filled:
                # Cached pages are keyed on the newest load time; a page
                # rendered between the load and this would otherwise keep
                # showing those orders without a split.
                newest = session.execute(
                    select(IngestedFile)
                    .order_by(IngestedFile.ingested_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if newest is not None:
                    newest.ingested_at = dt.datetime.utcnow()
    except Exception:  # a failed draft must not turn the sweep red
        log.exception("drafting splits failed")

    if clean:
        try:
            clean_splits(log)
        except Exception:
            log.exception("cleaning splits failed")


def clean_splits(log: logging.Logger) -> None:
    from orderbook import reset_old_split_rates

    with session_scope() as session:
        log.info("splits: %d split rows moved or removed", views.retarget_orphan_rows(session))
    with session_scope() as session:
        log.info("splits: %d second lines added", views.add_extra_lines(session))
    with session_scope() as session:
        log.info("splits: %d row CPMs reset to the card", reset_old_split_rates(session))


def sync_rz_orders(log: logging.Logger) -> bool:
    """Refresh open and recently ended orders straight from RZ.

    Skipped when the bot login is not set. Returns whether anything changed.
    """
    import os

    from ingest import rz_orders

    user = os.environ.get("RZ_USER", "").strip()
    password = os.environ.get("RZ_PASS", "")
    if not user or not password:
        log.info("rz orders: RZ_USER/RZ_PASS not set, skipped")
        return False
    try:
        clusters = [
            c.strip() for c in os.environ.get("RZ_CLUSTER_IDS", "").split(",")
            if c.strip()
        ]
        result = rz_orders.sync(
            rz_orders.RZClient(user, password), session_scope,
            cluster_ids=clusters or None,
        )
    except Exception:  # RZ being down must not turn the sweep red
        log.exception("rz orders sync failed")
        return False
    log.info("rz orders: %s", result.summary())
    for error in result.errors[:20]:
        log.warning("rz orders: %s", error)
    return result.changed


def rz_topup(log: logging.Logger) -> bool:
    """Add the delivery S3 dropped, from RZ's per-day numbers. Returns whether rows changed."""
    import datetime as _dt
    import os

    from sqlalchemy import select as _select

    from ingest import rz_orders, rz_topup as topup
    from models import IngestedFile

    user = os.environ.get("RZ_USER", "").strip()
    password = os.environ.get("RZ_PASS", "")
    if not user or not password:
        log.info("rz top-up: RZ_USER/RZ_PASS not set, skipped")
        return False
    try:
        result = topup.run(rz_orders.RZClient(user, password), session_scope)
    except Exception:  # RZ being down must not turn the sweep red
        log.exception("rz top-up failed")
        return False
    log.info("rz top-up: %s", result.summary())
    changed = bool(result.rows or result.removed)
    if changed:
        with session_scope() as session:  # cached pages key on the newest load
            newest = session.execute(
                _select(IngestedFile).order_by(IngestedFile.ingested_at.desc()).limit(1)
            ).scalar_one_or_none()
            if newest is not None:
                newest.ingested_at = _dt.datetime.utcnow()
    return changed


def save_months(log: logging.Logger) -> None:
    """Save each finished month's totals, which pages read instead of the daily history."""
    import rollups

    try:
        rollups.roll(session_scope, log)
    except Exception:  # pages read the daily rows for any month not saved
        log.exception("saving month totals failed")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    log = logging.getLogger("ingest")
    settings = get_settings()

    log.info(
        "sweep starting: bucket=%s prefix=%s",
        settings.s3_bucket,
        settings.s3_prefix,
    )

    only = None
    # Bulk history exports run out of memory on the cron plan and stop the
    # sweep before the daily drops behind them. Load those with --only.
    max_bytes = 200_000_000
    kind = None
    for i, arg in enumerate(sys.argv):
        if arg == "--only" and i + 1 < len(sys.argv):
            only = sys.argv[i + 1]
        if arg == "--max-mb" and i + 1 < len(sys.argv):
            max_bytes = int(float(sys.argv[i + 1]) * 1_000_000)
        if arg == "--kind" and i + 1 < len(sys.argv):
            kind = sys.argv[i + 1]

    if "--backfill-order-ids" in sys.argv:
        from ingest.backfill import fill_blank_order_ids
        log.info("order ids: %d rows filled", fill_blank_order_ids(log))
        with session_scope() as session:
            log.info("order book: %s", adopt_unmatched_delivery(session).summary())
        return 0

    if "--rz-topup" in sys.argv:
        if rz_topup(log):
            with session_scope() as session:
                log.info("order book: %s", adopt_unmatched_delivery(session).summary())
            save_months(log)
            import monthly
            monthly.prebuild(session_scope, settings.build, log)
        return 0

    if "--rz-only" in sys.argv:
        if sync_rz_orders(log):
            draft_splits(log)
        save_months(log)
        return 0

    if only:
        log.info("loading one file: %s", only)
    if kind:
        log.info("only the %s files", kind)
    result = loader.run(
        force="--force" in sys.argv, only=only, max_bytes=max_bytes, kind=kind
    )
    log.info("sweep finished: %s", result.summary())
    for error in result.errors:
        log.error("%s", error)

    # A sweep that reaches the bucket and finds nothing looks identical from
    # the Data page to one that never reached it at all, so say which.
    if not result.files_seen and not result.errors:
        log.error(
            "no files found under s3://%s/%s - check the bucket name, the "
            "prefix, and that the AWS credentials are set on this service",
            settings.s3_bucket,
            settings.s3_prefix,
        )
        return 1

    # After the files, so a monthly export never overwrites a fresher read,
    # and before adopting, so new delivery joins its real order.
    rz_changed = False if only or kind == "delivery" else sync_rz_orders(log)

    step_done(log, "files and rz orders")

    # S3's rolling 3-day drops never resend a day, so fill what they dropped.
    if not only:
        rz_changed = rz_topup(log) or rz_changed
        step_done(log, "rz top-up")

    # Orders made in adtini (no RZ id) from the adtini poller's copies, so
    # their delivery has an order to land on.
    if not only:
        try:
            from ingest import adtini_native
            with session_scope() as session:
                rz_changed = bool(adtini_native.sync(session)) or rz_changed
        except Exception:  # must not turn the sweep red
            log.exception("adtini orders import failed")
        step_done(log, "adtini orders")

    # Rows stored with a blank order id (feed zero rows since 10/1) get their
    # line item's order, a month at a time. Kept out of the deploy's migration.
    filled = 0
    try:
        from ingest.backfill import fill_blank_order_ids
        filled = fill_blank_order_ids(log)
    except Exception:  # must not turn the sweep red
        log.exception("order id backfill failed")
    rz_changed = rz_changed or bool(filled)

    if result.rows_written or rz_changed:
        with session_scope() as session:
            log.info("order book: %s", adopt_unmatched_delivery(session).summary())
        try:
            with session_scope() as session:
                log.info("campaign names: %d updated", views.refresh_feed_campaigns(session))
        except Exception:  # pages top it up themselves if this fails
            log.exception("campaign names refresh failed")
        try:
            with session_scope() as session:
                made = views.auto_link_campaigns(session)
                log.info("links: %d campaigns linked by name", made)
                if made:
                    import datetime as _dt
                    from sqlalchemy import select as _select
                    from models import IngestedFile
                    newest = session.execute(
                        _select(IngestedFile).order_by(IngestedFile.ingested_at.desc()).limit(1)
                    ).scalar_one_or_none()
                    if newest is not None:  # cached pages key on the newest load
                        newest.ingested_at = _dt.datetime.utcnow()
        except Exception:  # a failed auto-link must not turn the sweep red
            log.exception("auto-linking failed")

    step_done(log, "order book and links")

    if result.files_loaded or rz_changed:
        draft_splits(log, clean="--clean-splits" in sys.argv)
        step_done(log, "splits")

    save_months(log)
    step_done(log, "month totals")

    # The Monthly Impressions page reads a stored copy, built here so nobody
    # waits on it (last month + this month to date).
    if not only:
        try:
            import monthly
            monthly.prebuild(session_scope, settings.build, log)
        except Exception:  # must not turn the sweep red
            log.exception("monthly report build failed")
        step_done(log, "monthly report")

    # Loading nothing is fine; failing to read the bucket is not, and the
    # cron run should go red so it is noticed.
    return 1 if result.errors and not result.files_loaded else 0


if __name__ == "__main__":
    raise SystemExit(main())
