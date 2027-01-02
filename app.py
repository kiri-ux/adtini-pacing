"""adtini · Pacing — Flask entrypoint.

Mirrors the quote builder's shape (`gunicorn app:app`, Jinja templates, the
shared adtini stylesheet) so the two tools read as one product.
"""
from __future__ import annotations

import collections

import datetime as dt
from collections import defaultdict
import functools
import gzip
import hmac
import json
import io
import logging
import math
import os
import re
import threading
import tempfile
import time
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session as flask_session,
    url_for,
)
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import HTTPException

import details
import exports
import launcher_door
import rollups
import pagecache
import timing
import products
import schedule
import team as team_sheet
import sheets
import views
from config import get_settings
from db import engine, session_scope
from ingest import loader
from models import (
    AdtiniOrder,
    ApiCopy,
    LauncherActivity,
    LauncherLineEdits,
    PACING_TYPES,
    Base,
    CampaignLink,
    Client,
    DailyDelivery,
    DeliveryMonth,
    DayNote,
    IngestedFile,
    LineItem,
    PinnedOrder,
    Order,
    SaAlert,
    StrategyTerms,
    WeeklyCheck,
)
from orderbook import adopt_unmatched_delivery, recompute_terms

logging.basicConfig(level=logging.INFO)

settings = get_settings()
app = Flask(__name__)
app.secret_key = settings.session_secret
app.wsgi_app = launcher_door.LauncherDoor(app, app.wsgi_app)
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024  # the drops are ~70MB

# The schema is owned by Alembic, applied by the deploy's pre-deploy command.
# Nothing here creates or alters tables: `create_all` only ever creates
# missing tables, so running it on a live database silently leaves new
# columns off and every page then fails on the missing column.


# --------------------------------------------------------------------------
# Login gate. One shared password, the same as the quote builder's.
# --------------------------------------------------------------------------
def _signed_in() -> bool:
    """Signed in here, or passed on by the launcher, which did the sign-in."""
    return bool(flask_session.get("ok")) or launcher_door.email(request.environ) is not None


@app.before_request
def _forward_to_launcher():
    to = launcher_door.forward_to(request)
    if to:
        response = redirect(to)
        response.headers["Cache-Control"] = "no-store"
        return response


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if settings.app_password and not _signed_in():
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    if not settings.app_password or launcher_door.email(request.environ) is not None:
        return redirect(url_for("overview"))
    error = None
    if request.method == "POST":
        if request.form.get("password") == settings.app_password:
            flask_session["ok"] = True
            return redirect(request.args.get("next") or url_for("overview"))
        error = "That password is not right."
    return render_template("login.html", error=error, build=settings.build)


@app.route("/logout")
def logout():
    flask_session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------------------------------
# Template helpers
# --------------------------------------------------------------------------
def _real(value) -> float | None:
    """A value as a number, or None for anything that is not one.

    NaN counts as not one. A NaN reaching a template used to render as the
    literal "nan" in every money and count column, and `entry` went further
    and raised on `int(nan)`, which took the whole order page down with
    "cannot convert float NaN to integer". Formatting is the last place that
    should decide a page cannot be shown, so a value it cannot make sense of
    renders as a dash and the rest of the page still loads.
    """
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(value) or math.isinf(value) else value


def _num(value, places=0):
    value = _real(value)
    if value is None:
        return "—"
    if value < 0:
        return f"({abs(value):,.{places}f})"
    return f"{value:,.{places}f}"


app.jinja_env.globals["alert_labels"] = views.SA_ALERT_LABELS


@app.template_filter("num")
def num_filter(value, places=0):
    return _num(value, places)


@app.template_filter("money")
def money_filter(value, places=2):
    value = _real(value)
    if value is None:
        return "—"
    if value < 0:
        return f"(${abs(value):,.{places}f})"
    return f"${value:,.{places}f}"


@app.template_filter("pct")
def pct_filter(value, places=2):
    value = _real(value)
    if value is None:
        return "—"
    return f"{value * 100:,.{places}f}%"


@app.template_filter("entry")
def entry_filter(value, whole: bool = False):
    """A sold figure as it should sit in an input box.

    The engine works in floats, so 700000.0 comes back where a buyer typed
    700,000. Whole numbers lose the decimal; the rest keep two places, and an
    unset term stays an empty box rather than a 0 that reads as sold.
    """
    value = _real(value)
    if not value:
        return ""
    if whole:  # impressions: no fractions of one
        return f"{round(value):,.0f}"
    return f"{value:,.0f}" if value == int(value) else f"{value:,.2f}"


@app.template_filter("paceclass")
def paceclass_filter(value):
    """Bucket a pacing percent for colouring - see `pacing.engine.health`."""
    from pacing.engine import health

    return health(value)


@app.template_filter("metric")
def metric_filter(value, row):
    """Format by what the row paces on: impressions count, spend is money."""
    return money_filter(value) if getattr(row, "is_money", False) else _num(value)


@app.context_processor
def inject_globals():
    return {"build": settings.build, "today": dt.date.today(),
            "insights_url": os.environ.get("INSIGHTS_URL", "https://campaign-insights.onrender.com")}


SWEEP_LOCK = Path(tempfile.gettempdir()) / "adtini-pacing-sweep.pid"
# A sweep is minutes of work. A lock older than this is wreckage from a
# restart, and the pid written in it may belong to something else by now.
SWEEP_LOCK_MAX_AGE = dt.timedelta(hours=6)


def _clear_sweep_lock() -> None:
    SWEEP_LOCK.unlink(missing_ok=True)


def _reap() -> None:
    """Clear finished children, so they stop looking like running ones.

    A subprocess nothing ever waits on becomes a zombie, and a zombie keeps
    its pid: `os.kill(pid, 0)` reports it alive for as long as the worker
    lives. That is how the lock below wedged the Data page - the sweep
    finished normally, the zombie stayed, `_sweep_running` answered True
    forever, and every Load button sat disabled with nothing on the page
    saying why. Clicking them did nothing at all.
    """
    try:
        while os.waitpid(-1, os.WNOHANG)[0] != 0:
            pass
    except (ChildProcessError, OSError):
        return


def _is_zombie(pid: int) -> bool:
    """Whether the pid is a finished child that has not been cleared yet.

    `_reap` handles the ordinary case. This covers the pid being reaped
    elsewhere - the worker runs threads, and only the thread that called
    `waitpid` sees the result.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    # The command sits in brackets and may itself contain spaces, so the
    # state is the first field after the closing bracket - not the third
    # whitespace-separated token.
    tail = stat.rsplit(") ", 1)[-1].split(maxsplit=1)
    return bool(tail) and tail[0] == "Z"


def _sweep_running() -> bool:
    """Whether a sweep started from here is still going.

    Answering True when nothing is running is not a harmless error: it
    disables the sweep and every per-file Load button, so the page offers no
    way to load anything and no way to say so. Every branch that cannot
    prove a sweep is alive clears the lock and answers False.
    """
    try:
        pid = int(SWEEP_LOCK.read_text().strip())
    except (OSError, ValueError):
        return False

    try:
        started = dt.datetime.fromtimestamp(SWEEP_LOCK.stat().st_mtime)
    except OSError:
        started = dt.datetime.now()
    if dt.datetime.now() - started > SWEEP_LOCK_MAX_AGE:
        _clear_sweep_lock()
        return False

    _reap()
    try:
        os.kill(pid, 0)          # signal 0 only tests that it exists
    except OSError:
        _clear_sweep_lock()
        return False
    if _is_zombie(pid):
        _clear_sweep_lock()
        return False
    return True


def _start_sweep(force: bool = False, only: str | None = None,
                 max_mb: float | None = None, kind: str | None = None, rz_only: bool = False) -> str:
    """Kick off an S3 sweep outside this process, and return immediately.

    A sweep is minutes of work and hundreds of megabytes. Run inside the web
    worker it took the whole service down: the instance exceeded its memory
    limit, Render restarted it, and every open page got a 502. A separate
    process keeps that cost off the worker serving pages, and the worker is
    free again the moment this returns.

    The sweep is resumable, so a container restart mid-run loses nothing -
    files already loaded are skipped by their ETag on the next run.
    """
    import subprocess
    import sys

    if _sweep_running():
        return "A sweep is already running. Refresh to see files arrive below."

    command = [sys.executable, str(Path(__file__).parent / "scripts" / "ingest.py")]
    if rz_only:
        command.append("--rz-only")
    if force:
        command.append("--force")
    if only:
        command += ["--only", only]
    elif max_mb:
        command += ["--max-mb", str(max_mb)]
    if kind:
        command += ["--kind", kind]
    try:
        # Output is inherited, not discarded, so the sweep's own logging lands
        # in the service log. A sweep that cannot reach the bucket writes no
        # file rows at all, so with its output thrown away the page would sit
        # empty with nothing anywhere saying why.
        process = subprocess.Popen(
            command, cwd=str(Path(__file__).parent), start_new_session=True
        )
        SWEEP_LOCK.write_text(str(process.pid))
    except Exception as exc:
        app.logger.exception("could not start the sweep")
        return f"Could not start the sweep: {exc}"
    if rz_only:
        return "RZ sync started."
    if only:
        return f"Loading {only.rsplit('/', 1)[-1]}. Refresh to see it arrive below."
    return (
        "Sweep started. It runs in the background - refresh this page to see "
        "files arrive below. A delivery file takes about a minute."
    )


def _spool(upload) -> str:
    """Write an upload to a temp file, unwrapping it if it arrived zipped.

    The caller deletes the file.
    """
    import gzip
    import shutil
    import tempfile
    import zipfile

    raw = tempfile.NamedTemporaryFile(suffix=".raw", delete=False)
    upload.save(raw)
    raw.close()

    lowered = upload.filename.lower()
    if not lowered.endswith((".gz", ".zip")):
        return raw.name

    out = tempfile.NamedTemporaryFile(suffix=".csv", delete=False)
    try:
        if lowered.endswith(".gz"):
            with gzip.open(raw.name, "rb") as source:
                shutil.copyfileobj(source, out)
        else:
            with zipfile.ZipFile(raw.name) as archive:
                names = [
                    n for n in archive.namelist()
                    if n.lower().endswith(".csv") and not n.startswith("__MACOSX/")
                ]
                if not names:
                    raise ValueError(f"{upload.filename} contains no CSV")
                with archive.open(names[0]) as source:
                    shutil.copyfileobj(source, out)
        out.close()
        return out.name
    finally:
        os.unlink(raw.name)


def _as_of():
    raw = request.args.get("as_of")
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def cached_page(view):
    """Serve a GET page from memory until the data under it changes.

    See `pagecache`. Off under tests, which change the database directly
    between requests and share one process across many databases.
    """
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if app.config.get("TESTING") or flask_session.get("_flashes"):
            return view(*args, **kwargs)
        with session_scope() as db:
            pagecache.sync_edits(db)
            stamp = pagecache.data_stamp(db)
        page_key = pagecache.key(request.full_path, stamp)
        body = pagecache.get(page_key)
        if body is not None:
            return _timed(Response(body, mimetype="text/html"), "hit")
        # New data landed since this page was built (the nightly load drops
        # files one at a time for most of an hour). Show the last copy now
        # and build the new one behind it.
        if _warmer_started and not request.headers.get(pagecache.REFRESH_HEADER):
            body = pagecache.stale(request.full_path, stamp[2] if len(stamp) > 2 else None)
            if body is not None:
                pagecache.prefetch([request.full_path])
                return _timed(Response(body, mimetype="text/html"), "stale")
        # A page is built once at a time. Two pacing tables at once (a
        # visitor and the warmer) were enough for the database to drop the
        # connection.
        with pagecache.render_lock(request.path):
            body = pagecache.get(page_key)
            if body is not None:
                return _timed(Response(body, mimetype="text/html"), "hit")
            started = time.monotonic()
            timing.start()
            try:
                response = make_response(view(*args, **kwargs))
            except OperationalError:
                # A dropped connection: start the pool again and try once more.
                app.logger.warning("database connection dropped, retrying %s", request.path)
                engine.dispose()
                timing.start()
                response = make_response(view(*args, **kwargs))
            finally:
                steps = timing.stop()
        if response.status_code == 200 and response.mimetype == "text/html":
            pagecache.put(page_key, response.get_data())
        elapsed = time.monotonic() - started
        app.logger.info("rendered %s in %.2fs", request.full_path, elapsed)
        _record_timing(request.full_path, elapsed, steps)
        return _timed(response, "miss", elapsed)

    return wrapped


def _record_timing(path: str, elapsed: float, steps: dict) -> None:
    """Keep the build time and its main steps for /timings."""
    if app.config.get("TESTING"):
        return
    from models import RenderTiming

    steps = {k: v for k, v in steps.items() if not k.startswith("_in_")}
    steps["template + other"] = max(0.0, elapsed - sum(steps.values()))
    text = ", ".join(f"{k} {v:.1f}" for k, v in sorted(steps.items(), key=lambda kv: -kv[1]) if v >= 0.05)
    try:
        with session_scope() as db:
            row = RenderTiming(
                path=path[:1000], seconds=elapsed, steps=text[:2000],
                background=bool(request.headers.get(pagecache.WARM_HEADER)),
                at=dt.datetime.utcnow(),
            )
            db.add(row)
            db.flush()
            if row.id % 200 == 0:
                db.execute(RenderTiming.__table__.delete().where(
                    RenderTiming.at < dt.datetime.utcnow() - dt.timedelta(days=3)))
    except Exception:
        app.logger.exception("recording a page timing")


@app.route("/timings")
@login_required
def timings_page():
    from models import RenderTiming

    since = dt.datetime.utcnow() - dt.timedelta(hours=24)
    with session_scope() as db:
        rows = db.execute(
            select(RenderTiming).where(RenderTiming.at >= since)
        ).scalars().all()
        by_step: dict[str, list[float]] = defaultdict(list)
        for r in rows:
            for part in (r.steps or "").split(", "):
                name, _, secs = part.rpartition(" ")
                try:
                    by_step[name].append(float(secs))
                except ValueError:
                    pass
        steps = sorted(((k, sum(v), len(v)) for k, v in by_step.items() if k),
                       key=lambda t: -t[1])
        slowest = sorted(rows, key=lambda r: -r.seconds)[:60]
        return render_template("timings.html", by_step=steps, slowest=slowest, count=len(rows))


def _timed(response, how: str, seconds: float = 0.0):
    """Say in the response how the page was served, so a slow load can be
    told apart in the browser's network panel: from memory or built."""
    response.headers["Server-Timing"] = f'page;desc="{how}";dur={seconds * 1000:.0f}'
    return response


# POSTs from the launcher and the adtini poller. No cached page shows what they
# save, and they come every few seconds: each one used to drop every page, so
# nearly every visit waited for a full build.
_NO_PAGE_POSTS = {"launcher_activity", "launcher_edits", "adtini_orders_post", "api_rz_sync"}


@app.after_request
def _drop_cache_on_write(response):
    if request.endpoint in _NO_PAGE_POSTS:
        return response
    if request.method == "POST" and response.status_code < 500:
        if request.endpoint == "note_sync_pushes" and not any((response.get_json(silent=True) or {}).get(k) for k in ("added", "removed")):
            # Runs on every order page load; nothing added, nothing to drop.
            return response
        order_id = (request.view_args or {}).get("order_id")
        pagecache.edited(order_id)
        if order_id and _warmer_started:
            # The redirect back renders the order page itself (uncached, it
            # carries the flash); its Budgeting grids are fetched right after.
            pagecache.prefetch([url_for("order_budgeting", order_id=order_id)])
    return response


@app.before_request
def _person_waiting():
    # Background builds hold off while a person's page is being served.
    if request.headers.get(pagecache.WARM_HEADER) or request.endpoint in (None, "static", "healthz"):
        return
    g.pagecache_person = True
    pagecache.person_started()


@app.teardown_request
def _person_served(_exc=None):
    if g.pop("pagecache_person", False):
        pagecache.person_done()


_warmer_started = False


@app.before_request
def _start_warmer():
    global _warmer_started
    if _warmer_started or app.config.get("TESTING"):
        return
    _warmer_started = True
    pagecache.start_warmer(app, paths=_warm_paths)


def _warm_paths(full: bool = True) -> list[str]:
    """What the warmer builds whenever data lands or the day turns: the
    pacing table, Home, and the pilot buyers' My Day for every weekday."""
    paths = ["/", url_for("home")] + [
        url_for("my_day", buyer=b, day=d)
        for b in settings.pilot_buyers for d in range(5)
    ]
    # And the pilot buyers' running orders, page and Budgeting both, so a
    # refresh after a deploy or the morning load is served from memory.
    # Only when data or the day turned (or after a deploy): an edit already
    # re-warms the order it was made on, and hundreds of rebuilds after every
    # save would compete with the buyer making them.
    if full and settings.pilot_buyers:
        from models import Order

        today = dt.date.today()
        with session_scope() as db:
            orders = db.execute(
                select(Order.id).where(
                    Order.active.is_(True),
                    or_(Order.end_date.is_(None), Order.end_date >= today),
                    or_(*[
                        func.lower(Order.buyer).like(f"{b.lower()}%")
                        for b in settings.pilot_buyers
                    ]),
                ).order_by(Order.id)
            ).scalars().all()
        for order_id in orders:
            paths.append(url_for("order_detail", order_id=order_id))
            paths.append(url_for("order_budgeting", order_id=order_id))
        # Their product pages last: the most of them, and the least opened.
        from models import LineItem

        with session_scope() as db:
            items = db.execute(
                select(LineItem.order_id, LineItem.id, LineItem.product)
                .where(LineItem.order_id.in_(orders))
                .order_by(LineItem.order_id, LineItem.sort_order, LineItem.id)
            ).all()
        paths += [
            url_for("details_page", order_id=o, line_item_id=li)
            for o, li, product in items if products.is_paced(product)
        ]
    return paths


def _back(order_id: int, anchor: str = ""):
    """Back to the page the form was posted from.

    The split and the day log are edited from the order page and from a
    product's details grid both; a form posted from the grid says which
    product, and lands back on it.
    """
    line_item_id = request.form.get("back_li", type=int)
    if line_item_id:
        return redirect(
            url_for("details_page", order_id=order_id, line_item_id=line_item_id)
            + anchor
        )
    return redirect(url_for("order_detail", order_id=order_id) + anchor)


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------
# Rows per page. Fifty is about a screen and a half of scrolling, and the
# page a buyer actually works is the top of a sorted list rather than all
# six hundred of it. Bigger pages are a click away.
PAGE_SIZE = 50
PAGE_SIZES = (25, 50, 100, 250)


@app.route("/")
@login_required
@cached_page
def overview():
    needs = request.args.get("needs")
    with session_scope() as db:
        rows = views.overview(
            db,
            as_of=_as_of(),
            buyer=request.args.get("buyer") or None,
            market=request.args.get("market") or None,
            pacing_type=request.args.get("pacing_type") or None,
            query=request.args.get("q") or None,
            include_ended=request.args.get("ended") == "1",
            needs_terms={"1": True, "0": False}.get(needs),
            include_non_io=request.args.get("allorders") == "1",
        )
        options = views.filter_options(db)
        as_of = rows[0].as_of if rows else (views.latest_delivery_date(db) or dt.date.today())

        # 2,800 orders is a 2MB page, so the table is paged. Filters apply
        # first, which is how a buyer actually gets to their own list.
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1
        try:
            per_page = int(request.args.get("rows", PAGE_SIZE))
        except ValueError:
            per_page = PAGE_SIZE
        if per_page not in PAGE_SIZES:
            per_page = PAGE_SIZE
        # kiri 12/18: lines that need action come first. The tiles count
        # everything; the tab or tile picks which rows show.
        # Quick views (kiri 12/18): one-click lists over the filtered rows.
        month_start = as_of.replace(day=1)
        next_month = (month_start + dt.timedelta(days=32)).replace(day=1)

        def in_month(day):
            return day is not None and month_start <= day < next_month

        quick = {
            "ending": lambda r: in_month(r.order.end_date),
            "new": lambda r: in_month(r.order.start_date),
        }
        quick_counts = {k: sum(1 for r in rows if f(r)) for k, f in quick.items()}
        view = request.args.get("view")
        if view in quick:
            rows = [r for r in rows if quick[view](r)]
        health_counts = collections.Counter(r.health for r in rows)
        all_total = len(rows)
        # A search finds the order wherever it stands.
        show = request.args.get("show") or ("all" if request.args.get("q") else "action")
        rows_all = rows
        keep = {"action": ("under", "over"), "behind": ("under",), "ahead": ("over",)}.get(show)
        if keep:
            rows = [r for r in rows if r.health in keep]
        total_rows = len(rows)
        pages = max(1, -(-total_rows // per_page))
        page = min(page, pages)
        window = rows[(page - 1) * per_page : page * per_page]
        # Only the page on screen: a day-by-day query over every order is slow.
        _add_trends(db, window, as_of)

        # A search that matched orders the filters then dropped says so.
        # Silently returning fewer rows than exist is how an order somebody
        # worked on all week disappears with nothing saying where it went.
        hidden = views.hidden_matches(
            db,
            request.args.get("q") or "",
            shown={r.order.id for r in rows_all},
            as_of=as_of,
            include_ended=request.args.get("ended") == "1",
            include_non_io=request.args.get("allorders") == "1",
        )

        return render_template(
            "overview.html",
            rows=window,
            hidden=hidden,
            page_total=views.page_total(window),
            total_rows=total_rows,
            health_counts=health_counts,
            all_total=all_total,
            show=show,
            quick_counts=quick_counts,
            hide_total=True,
            view=view,
            page=page,
            pages=pages,
            per_page=per_page,
            page_sizes=PAGE_SIZES,
            options=options,
            as_of=as_of,
            args=request.args,
            pacing_types=PACING_TYPES,
        )


# The order page's views. The template's tab bar is built from this, so a
# tab cannot be added to one and forgotten in the other - which is exactly
# how renaming Campaign to Product left the new link falling back to Order.
# What a product can be sold on, as the page offers it. Performance Max
# paces the client's budget against the client's cost, which is a kind of
# spend - it does not need a third name in the picker, and a buyer choosing
# "Ad spend" on a Performance Max line must not quietly turn it into a
# platform-spend line and lose the client-cost gross.
PACING_CHOICES = (
    ("impression", "Impressions"),
    ("click", "Ad spend"),
)


# The goal boxes on the order page for each pacing type: monthly, total, rate.
GOAL_FIELDS = {
    "impression": ("monthly_impressions", "total_impressions", "goal_cpm"),
    "click": ("monthly_spend", "total_spend", "goal_cpc"),
    "event": ("client_monthly_budget", "client_total_budget", "goal_cpe"),
}


def _add_trends(db, rows, as_of) -> None:
    if not rows or as_of is None:
        return
    trends = views.trend_by_order(db, [r.order for r in rows], as_of)
    for r in rows:
        r.trend = trends.get(r.order.id)


def _chosen_pacing_type(chosen: str, current: str | None) -> str | None:
    """Map the two choices onto the three the engine works in."""
    if chosen == "impression":
        return "impression"
    if chosen == "click":
        return "event" if current == "event" else "click"
    return None


@app.route("/orders/<int:order_id>")
@login_required
@cached_page
def order_detail(order_id: int):
    with session_scope() as db:
        grid_range = request.args.get("grid") or "month"
        if grid_range not in dict(views.GRID_RANGES):
            grid_range = "month"
        view = views.order_view(
            db, order_id, as_of=_as_of(), grid_range=grid_range
        )
        if view is None:
            # People type and share the order number (56935), not our row id.
            # Row ids win when both exist, so existing links keep working.
            match = db.execute(
                select(Order.id)
                .where(Order.external_order_id == str(order_id))
                .order_by(Order.id.desc())
            ).scalars().first()
            if match is not None:
                return redirect(url_for("order_detail", order_id=match, **request.args))
            abort(404)
        if _warmer_started:
            paced = [li for li in view.order.line_items if products.is_paced(li.product)]
            # The Budgeting expand first: it is what gets opened next.
            pagecache.prefetch(
                [url_for("order_budgeting", order_id=order_id)]
                + [url_for("details_page", order_id=order_id, line_item_id=li.id)
                   for li in paced[:5]]
            )
        return render_template(
            "order.html",
            sa_alerts=views.sa_alerts(db, [li.external_id for li in view.order.line_items]),
            recs_lines=[li.external_id for li in sorted(view.order.line_items, key=lambda li: (li.sort_order, li.id))
                        if products.is_paced(li.product) and li.external_id
                        and not li.external_id.startswith("name:")],
            v=view,
            t=view.total,
            pacing_choices=PACING_CHOICES,
            product_names=sorted(p.name for p in products.registry().values()),
            notes=views.day_log(db, order_id),
            linking=views.linking_view(
                db, view.order, as_of=view.as_of,
                daily=view.daily_by_line_item,
            ),
            lineitem_names={li.id: li.name for li in view.order.line_items},
            pacing_types=PACING_TYPES,
        )


@app.route("/line/<line>")
@login_required
@cached_page
def line_card(line: str):
    """One line's pacing and Campaign Recs, for its card in the launcher. Empty until the line serves."""
    with session_scope() as db:
        # A line can sit on more than one order (renewals, rows made from serve data alone): the one with goals is it
        found = db.execute(
            select(LineItem).where(LineItem.external_id == line)
            .join(Order, Order.id == LineItem.order_id)
            .order_by(LineItem.status.is_(None), Order.active.desc(), LineItem.end_date.is_(None),
                      LineItem.end_date.desc(), LineItem.id.desc())
        ).scalars().all()
        for item in found:
            view = products.is_paced(item.product) and views.order_view(
                db, item.order_id, as_of=_as_of(), line_item_id=item.id)
            row = view and next((r for r in view.rows if r.line_item_id == item.id), None)
            if row and row.to_date and row.total_target:
                break
        else:
            return ""
        return render_template("_linecard.html", r=row, line=line, order_id=item.order_id, as_of=view.as_of)


@app.route("/orders/<int:order_id>/budgeting")
@login_required
@cached_page
def order_budgeting(order_id: int):
    """The Budgeting expand: the details sheet for each live product, with
    the products that aren't live listed under it, folded.

    Fetched when the expand opens, so the order page itself never waits on
    a grid per product. A folded product's sheet loads when it is opened
    (?line=<id>).
    """
    only = request.args.get("line", type=int)
    with session_scope() as db:
        view = views.order_view(db, order_id, as_of=_as_of())
        if view is None:
            abort(404)
        rows = [r for r in view.rows
                if r.line_item_id and r.line_item and products.is_paced(r.line_item.product)]
        live = [r for r in rows if r.is_open and "live" in (r.status or "live").lower()]
        folded = [] if only else [r for r in rows if r not in live]
        grids = [
            g for g in (
                details.details_view(db, order_id, r.line_item_id, as_of=view.as_of)
                for r in ([r for r in rows if r.line_item_id == only] if only else live)
            ) if g is not None
        ][:20]
        show_all, month = _grid_window()
        months = sorted({m for g in grids for m in g.months_in_flight})
        if months and month not in months:
            current = view.as_of.replace(day=1)
            month = current if current in months else (months[0] if current < months[0] else months[-1])
        if not show_all and month:
            # Only the lines scheduled to run in the month shown.
            grids = [g for g in grids if month in g.months_in_flight] or grids
        for g in grids:
            g.show_all, g.month = show_all, month
        i = months.index(month) if month in months else -1
        nav = {
            "show_all": show_all,
            "month": month,
            "multi": len(months) > 1,
            "prev": months[i - 1].strftime("%Y-%m") if i > 0 else None,
            "next": months[i + 1].strftime("%Y-%m") if 0 <= i < len(months) - 1 else None,
        }
        return render_template("_budgeting.html", o=view.order, grids=grids, nav=nav,
                               folded=[(r, products.abbreviation(r.line_item.product), products.lookup(r.line_item.product)) for r in folded])


def _grid_window() -> tuple[bool, dt.date | None]:
    """The ?days=all and ?month=YYYY-MM a details grid is shown with."""
    try:
        month = dt.datetime.strptime(request.args.get("month", ""), "%Y-%m").date()
    except ValueError:
        month = None
    return request.args.get("days") == "all", month


@app.route("/orders/<int:order_id>/save", methods=["POST"])
@login_required
def order_save(order_id: int):
    """Save the sold terms a buyer typed into the order's sheet."""
    form = request.form

    def as_date(key):
        raw = (form.get(key) or "").strip()
        try:
            return dt.date.fromisoformat(raw) if raw else None
        except ValueError:
            return None

    def as_float(key):
        raw = (form.get(key) or "").strip().replace(",", "").replace("$", "")
        try:
            return float(raw) if raw else None
        except ValueError:
            return None

    with session_scope() as db:
        order = db.get(Order, order_id)
        if order is None:
            abort(404)

        order.pacing_type = form.get("pacing_type") or order.pacing_type
        order.start_date = as_date("start_date")
        order.end_date = as_date("end_date")
        order.buyer = (form.get("buyer") or "").strip() or None
        # The monthly note and the adjustment moved to the day log, which
        # dates and attributes them and keeps more than one. The columns stay
        # for what they already hold; nothing writes them any more.
        # Saving by hand means these are the buyer's now: the next orders
        # import leaves them alone. Budgets get adjusted mid-flight and the
        # adjustment has to survive.
        order.terms_locked = True

        for item in order.line_items:
            prefix = f"li-{item.id}-"
            if prefix + "name" not in form:
                continue
            item.name = (form.get(prefix + "name") or item.name).strip()
            old_product, old_cpm = item.product, item.goal_cpm
            if (form.get(prefix + "product") or "").strip():
                item.product = form.get(prefix + "product").strip()
            kind = _chosen_pacing_type(
                (form.get(prefix + "pacing_type") or "").strip(), item.pacing_type
            )
            # Stored only when it differs from the order's, so a line item
            # keeps following the order when the order changes.
            item.pacing_type = kind if kind and kind != order.pacing_type else None
            item.start_date = as_date(prefix + "start_date")
            item.end_date = as_date(prefix + "end_date")
            # Only what the form carries. The goal boxes are named for the
            # pacing type the page was drawn with, so the fields of every
            # other type are absent - and setting them from the form blanked
            # them. Switching a line to Ad spend wiped its sold spend.
            for field_name in (
                "monthly_impressions", "total_impressions", "goal_cpm",
                "monthly_spend", "total_spend", "goal_cpc",
                "client_monthly_budget", "client_total_budget",
                "google_monthly_spend", "google_total_spend", "goal_cpe",
                "monthly_events", "total_events", "months_running",
            ):
                if prefix + field_name in form:
                    setattr(item, field_name, as_float(prefix + field_name))
            # Switched type in the same save: what was typed in the goal boxes
            # is the new type's goal. A blank box leaves the stored goal alone.
            wanted = GOAL_FIELDS.get(kind or order.pacing_type or "impression")
            drawn = next(
                (f for f in GOAL_FIELDS.values() if prefix + f[0] in form), None
            )
            if wanted and drawn and drawn != wanted:
                for src, dst in zip(drawn[:2], wanted[:2]):
                    value = as_float(prefix + src)
                    if value is not None:
                        setattr(item, dst, value)
            if item.product != old_product:
                _reprice_for_product(db, item, keep_cpm=item.goal_cpm != old_cpm)
            item.terms_locked = True

    flash("Saved.")
    return redirect(url_for("order_detail", order_id=order_id))


def _reprice_for_product(db, item, keep_cpm: bool) -> None:
    """A product picked by hand takes that product's card rates: the goal
    CPM (unless one was typed in the same save) and each split row's. A CTV
    + Video row is priced at its own half, CTV or Video."""
    import ratecard
    from models import StrategyTerms

    if not keep_cpm:
        card = ratecard.setup_cpm(item.product, restricted=bool(item.restricted))
        if card:
            item.goal_cpm, item.goal_cpm_source = card, "rate card"
    for term in db.execute(
        select(StrategyTerms).where(StrategyTerms.line_item_id == item.id)
    ).scalars():
        term.rate = ratecard.merged_strategy_cpm(item.product, term.label) or item.goal_cpm


@app.route("/orders/<int:order_id>/unlock", methods=["POST"])
@login_required
def order_unlock(order_id: int):
    """Hand an order back to the orders file.

    The next import overwrites its terms with whatever the file says.
    """
    with session_scope() as db:
        order = db.get(Order, order_id)
        if order is None:
            abort(404)
        order.terms_locked = False
        for item in order.line_items:
            item.terms_locked = False
    flash("Unlocked. The next orders import will overwrite these terms.")
    return redirect(url_for("order_detail", order_id=order_id))


@app.route("/orders/<int:order_id>/line-items", methods=["POST"])
@login_required
def line_item_add(order_id: int):
    with session_scope() as db:
        order = db.get(Order, order_id)
        if order is None:
            abort(404)
        db.add(
            LineItem(
                order_id=order.id,
                name=(request.form.get("name") or "New line item").strip(),
                sort_order=len(order.line_items),
            )
        )
    return redirect(url_for("order_detail", order_id=order_id))


@app.route("/orders/<int:order_id>/line-items/<int:line_item_id>/delete", methods=["POST"])
@login_required
def line_item_delete(order_id: int, line_item_id: int):
    with session_scope() as db:
        item = db.get(LineItem, line_item_id)
        if item and item.order_id == order_id:
            db.delete(item)
    return redirect(url_for("order_detail", order_id=order_id))


# --------------------------------------------------------------------------
# Delivery for one order
# --------------------------------------------------------------------------
@app.route("/orders/<int:order_id>/delivery", methods=["POST"])
@login_required
def order_delivery_upload(order_id: int):
    """Load a day of delivery for this order, without waiting for a sweep.

    A buyer chasing a number today should not have to wait for tonight's
    drop, or load the whole book to see one order.

    Only this order's rows are kept. A drop that happens to carry the rest
    of the book must not arrive through a page that says it is about one -
    nothing on the page would say it had.
    """
    upload = request.files.get("file")
    if not upload or not upload.filename:
        flash("Pick a file first.")
        return redirect(url_for("order_detail", order_id=order_id))

    with session_scope() as db:
        order = db.get(Order, order_id)
        if order is None:
            abort(404)
        external_id = order.external_order_id

    if not external_id:
        flash("This order has no order number, so its rows cannot be told apart.")
        return redirect(url_for("order_detail", order_id=order_id))

    path = _spool(upload)
    try:
        with session_scope() as db:
            written, summary = loader.load_delivery_file(
                db, path, source_label=f"upload:{upload.filename}",
                only_order=external_id,
            )
        if written:
            covers = ""
            if summary.get("min_date") and summary.get("max_date"):
                covers = (
                    f" covering {summary['min_date']:%-d %b}"
                    f" to {summary['max_date']:%-d %b}"
                )
            flash(f"Loaded {written:,} days for this order{covers}.")
        else:
            flash(
                f"Nothing in that file carries order {external_id}. "
                "It may be a drop for other clients."
            )
    except Exception as exc:  # the file is whatever someone had to hand
        app.logger.exception("order delivery upload failed")
        flash(f"That file could not be read: {exc}")
    finally:
        if os.path.exists(path):
            os.unlink(path)

    return redirect(url_for("order_detail", order_id=order_id))


# --------------------------------------------------------------------------
# The day log
# --------------------------------------------------------------------------
@app.route("/orders/<int:order_id>/notes", methods=["POST"])
@login_required
def note_add(order_id: int):
    """Write down what happened on a day.

    A dip in the grid is unexplainable a month later without it, and the
    hand-kept sheets have always carried one.
    """
    raw_date = (request.form.get("date") or "").strip()
    body = (request.form.get("body") or "").strip()
    author = _note_author(request.form.get("author"))
    line_item_id = request.form.get("line_item_id", type=int)

    if not body:
        flash("Write something first.")
        return _back(order_id)

    try:
        on = dt.date.fromisoformat(raw_date) if raw_date else dt.date.today()
    except ValueError:
        on = dt.date.today()

    with session_scope() as db:
        if db.get(Order, order_id) is None:
            abort(404)
        if line_item_id is not None:
            item = db.get(LineItem, line_item_id)
            if item is None or item.order_id != order_id:
                line_item_id = None
        db.add(
            DayNote(
                order_id=order_id,
                line_item_id=line_item_id,
                date=on,
                body=body,
                author=author,
            )
        )

    flash(f"Note saved for {on:%-d %b}.")
    return _back(order_id, "#daylog")


PUSH_NOTE_AUTHOR = "StackAdapt push"


def _push_note_body(e: dict) -> str:
    """A short note per push (kiri 11/24: the push result is too long)."""
    action = str(e.get("action") or "")
    scope = e.get("scope") or "All in group"
    if "high ctr" in action.lower() and action.lower().startswith("copy"):
        note = f"High CTR copy added: {scope}"
        res = str(e.get("result") or "")
        m = re.search(r"Group budget \+\$[\d,]+", res)
        if m:
            return f"{note} · {m.group(0)}"
        if "Group budget is in impressions" in res:
            return f"{note} · Group budget in impressions"
        return note
    parts = [action, scope, e.get("target")]
    return " · ".join(str(p) for p in parts if p)


@app.route("/orders/<int:order_id>/notes/sync-pushes", methods=["POST"])
@login_required
def note_sync_pushes(order_id: int):
    """Copy StackAdapt changes pushed from campaign-insights into this order's
    notes, one note per push, so Notes is the change log (kiri 2026-11-23)."""
    import json
    import urllib.parse
    import urllib.request
    from zoneinfo import ZoneInfo

    with session_scope() as db:
        order = db.get(Order, order_id)
        if order is None:
            abort(404)
        by_line = {li.external_id: li.id for li in order.line_items
                   if li.external_id and not li.external_id.startswith("name:")}
        if not by_line:
            return {"added": 0}
        url = (os.environ.get("INSIGHTS_URL", "https://campaign-insights.onrender.com")
               + "/api/sa_log?lines=" + urllib.parse.quote(",".join(by_line)))
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                log = json.load(r).get("log") or []
        except Exception:
            return {"added": 0, "error": "insights unreachable"}
        notes = list(db.execute(
            select(DayNote).where(DayNote.order_id == order_id, DayNote.author == PUSH_NOTE_AUTHOR)
        ).scalars())
        have = {(n.date, n.body) for n in notes}
        wanted = set()
        added = 0
        fresh = []
        for e in log:
            li = by_line.get(str(e.get("line") or ""))
            try:
                on = dt.datetime.fromisoformat(e["at"]).astimezone(ZoneInfo("America/New_York")).date()
            except Exception:
                continue
            body = _push_note_body(e)
            if li is None:
                continue
            wanted.add((on, body))
            if (on, body) in have:
                continue
            db.add(DayNote(order_id=order_id, line_item_id=li, date=on, body=body, author=PUSH_NOTE_AUTHOR))
            have.add((on, body))
            fresh.append({"date": on.isoformat(), "body": body})
            added += 1
        # A push corrected in insights' log replaces its old note.
        removed = 0
        if wanted:
            for n in notes:
                if (n.date, n.body) not in wanted:
                    db.delete(n)
                    removed += 1
    return {"added": added, "removed": removed, "notes": fresh}


@app.route("/orders/<int:order_id>/notes/<int:note_id>/delete", methods=["POST"])
@login_required
def note_delete(order_id: int, note_id: int):
    with session_scope() as db:
        note = db.get(DayNote, note_id)
        if note and note.order_id == order_id:
            db.delete(note)
    return _back(order_id, "#daylog")


# --------------------------------------------------------------------------
# Strategies
# --------------------------------------------------------------------------
@app.route("/orders/<int:order_id>/strategies/save", methods=["POST"])
@login_required
def strategies_save(order_id: int):
    """Save the sold split across targeting.

    This is the only place the split exists. The orders export stops at the
    product line item and the delivery feed only says what ran, so nothing
    else can say that Meta's 128,000 monthly was 10,000 of retargeting and
    118,000 of categories.
    """
    form = request.form

    def as_float(key):
        raw = (form.get(key) or "").strip().replace(",", "").replace("$", "")
        try:
            return float(raw) if raw else None
        except ValueError:
            return None

    with session_scope() as db:
        order = db.get(Order, order_id)
        if order is None:
            abort(404)
        terms = list(db.execute(
            select(StrategyTerms).where(StrategyTerms.order_id == order_id)
        ).scalars())
        taken = {(t.line_item_id, t.label) for t in terms}
        for term in terms:
            prefix = f"st-{term.id}-"
            if prefix + "label" not in form:
                continue
            label = (form.get(prefix + "label") or "").strip()
            if label and label != term.label:
                # Two rows of one product keep two names.
                base, n = label, 1
                while (term.line_item_id, label) in taken:
                    n += 1
                    label = f"{base} {n}"
                taken.discard((term.line_item_id, term.label))
                taken.add((term.line_item_id, label))
                term.label = label
                term.match_key = sheets.match_key(label)
            term.monthly_target = as_float(prefix + "monthly")
            term.total_target = as_float(prefix + "total")
            term.rate = as_float(prefix + "rate")
            if prefix + "targets" in form:
                term.targets = (form.get(prefix + "targets") or "").strip() or None

    flash("Saved.")
    return _back(order_id)


@app.route("/orders/<int:order_id>/strategies", methods=["POST"])
@login_required
def strategy_add(order_id: int):
    """Add a strategy a buyer bought that no sheet or export mentions.

    Extra targeting gets added mid-flight, and the order data will never
    catch up with it.
    """
    line_item_id = request.form.get("line_item_id", type=int)
    label = (request.form.get("label") or "").strip()

    with session_scope() as db:
        item = db.get(LineItem, line_item_id) if line_item_id else None
        if item is None or item.order_id != order_id:
            abort(404)
        if not label:
            flash("Give the strategy a name.")
            return _back(order_id)

        # Prefixed with the product's own code, so it reads like the rest and
        # finds its product again on the next page load.
        code = products.abbreviation(item.product)
        if not label.lower().startswith(code.lower()):
            label = f"{code} - {label}"

        clash = db.execute(
            select(StrategyTerms).where(
                StrategyTerms.line_item_id == item.id,
                StrategyTerms.label == label,
            )
        ).scalar_one_or_none()
        if clash is not None and request.form.get("split"):
            # A second line of the same targeting: its own numbered row.
            taken = set(db.execute(
                select(StrategyTerms.label).where(StrategyTerms.line_item_id == item.id)
            ).scalars())
            n = 2
            while f"{label} {n}" in taken:
                n += 1
            label, clash = f"{label} {n}", None
        if clash is not None:
            flash(f"{label} is already on this order.")
            return _back(order_id)

        count = db.execute(
            select(func.count())
            .select_from(StrategyTerms)
            .where(StrategyTerms.order_id == order_id)
        ).scalar()
        db.add(
            StrategyTerms(
                order_id=order_id,
                line_item_id=item.id,
                label=label,
                match_key=sheets.match_key(label),
                sort_order=count or 0,
                source="added by hand",
                added_by_hand=True,
            )
        )

    flash(f"Added {label}.")
    return _back(order_id)


@app.route("/orders/<int:order_id>/strategies/seed", methods=["POST"])
@login_required
def strategy_seed(order_id: int):
    """Draft the sold split from the shares that are actually running.

    What is running is knowable without anyone typing it; what is missing is
    the *sold* split - how much of the product each targeting was bought for.
    Nothing can derive that, but the running shares are the obvious first
    draft of it, and a buyer correcting three numbers beats a buyer entering
    ten from nothing.

    Drafted, not decided: the rows land editable and a buyer is expected to
    fix them. Existing rows are left alone, so this fills gaps rather than
    overwriting anybody's work.
    """
    line_item_id = request.form.get("line_item_id", type=int)

    with session_scope() as db:
        item = db.get(LineItem, line_item_id) if line_item_id else None
        if item is None or item.order_id != order_id:
            abort(404)

        grid_range = request.args.get("grid") or "month"
        if grid_range not in dict(views.GRID_RANGES):
            grid_range = "month"
        view = views.order_view(
            db, order_id, as_of=_as_of(), grid_range=grid_range
        )
        if view is None:
            abort(404)
        block = next(
            (
                b
                for b in views.strategy_blocks(db, view)
                if b.line_item.id == item.id
            ),
            None,
        )
        running = [o for o in (block.observed if block else []) if o.delivered > 0]
        if not running:
            flash("Nothing is running under this product yet to build a split from.")
            return redirect(url_for("order_detail", order_id=order_id))

        taken = {
            term.label
            for term in db.execute(
                select(StrategyTerms).where(StrategyTerms.line_item_id == item.id)
            ).scalars()
        }
        count = db.execute(
            select(func.count())
            .select_from(StrategyTerms)
            .where(StrategyTerms.order_id == order_id)
        ).scalar() or 0

        monthly = item.monthly_impressions or item.monthly_spend or item.client_monthly_budget
        total = item.total_impressions or item.total_spend or item.client_total_budget
        rate = item.goal_cpm or item.goal_cpc or item.goal_cpe

        added = 0
        for observed in running:
            if observed.label in taken:
                continue
            db.add(
                StrategyTerms(
                    order_id=order_id,
                    line_item_id=item.id,
                    label=observed.label,
                    match_key=observed.match_key,
                    # The product's sold figures, apportioned by what each
                    # targeting is actually taking.
                    monthly_target=(monthly * observed.share) if monthly else None,
                    total_target=(total * observed.share) if total else None,
                    rate=rate,
                    sort_order=count + added,
                    source="drafted from delivery",
                    added_by_hand=True,
                )
            )
            added += 1

    if added:
        flash(f"Drafted {added} strategies from what is running. Check the numbers.")
    else:
        flash("Every running strategy already has a row.")
    return redirect(url_for("order_detail", order_id=order_id))


@app.route(
    "/orders/<int:order_id>/strategies/<int:strategy_id>/delete", methods=["POST"]
)
@login_required
def strategy_delete(order_id: int, strategy_id: int):
    with session_scope() as db:
        term = db.get(StrategyTerms, strategy_id)
        if term and term.order_id == order_id:
            db.delete(term)
    return _back(order_id)


@app.route(
    "/orders/<int:order_id>/strategies/<int:strategy_id>/pause", methods=["POST"]
)
@login_required
def strategy_pause(order_id: int, strategy_id: int):
    """Flag a strategy row as paused, or clear the flag (kiri 11/24)."""
    with session_scope() as db:
        term = db.get(StrategyTerms, strategy_id)
        if term and term.order_id == order_id:
            term.paused = not term.paused
    return _back(order_id)


# --------------------------------------------------------------------------
# The details grid, one product at a time
# --------------------------------------------------------------------------
@app.route("/orders/<int:order_id>/details/<int:line_item_id>")
@login_required
@cached_page
def details_page(order_id: int, line_item_id: int):
    with session_scope() as db:
        view = details.details_view(db, order_id, line_item_id, as_of=_as_of())
        if view is None:
            abort(404)
        view.show_all, view.month = _grid_window()
        return render_template(
            "details.html",
            sa_alerts=views.sa_alerts(db, [view.item.external_id]),
            d=view,
            r=view.row,
            siblings=[
                (
                    li.id,
                    " - ".join(
                        part for part in (
                            li.external_id if li.external_id
                            and not li.external_id.startswith("name:") else None,
                            li.product or li.name,
                            li.status,
                        ) if part
                    ),
                )
                for li in sorted(
                    view.order.line_items, key=lambda li: (li.sort_order, li.id)
                )
                if products.is_paced(li.product)
            ],
        )


@app.route("/orders/<int:order_id>/details/<int:line_item_id>/build", methods=["POST"])
@login_required
def details_build(order_id: int, line_item_id: int):
    """Draft the split the guide has a buyer type by hand."""
    with session_scope() as db:
        item = db.get(LineItem, line_item_id)
        if item is None or item.order_id != order_id:
            abort(404)
        kind = item.pacing_type or item.order.pacing_type or "impression"
        added, source = details.build_split(db, item, money=kind != "impression")

    if source == "existing":
        flash("Split already exists.")
    elif not added:
        flash("No strategies on the order and nothing running.")
    elif source == "order":
        flash(f"Built {added} rows from the order.")
    else:
        flash(f"Built {added} rows from actual serve.")
    return redirect(
        url_for("details_page", order_id=order_id, line_item_id=line_item_id)
    )


@app.route("/orders/<int:order_id>/details/<int:line_item_id>/link", methods=["POST"])
@login_required
def strategy_link(order_id: int, line_item_id: int):
    """Pair a delivery group with a strategy row when the names did not."""
    form = request.form
    with session_scope() as db:
        item = db.get(LineItem, line_item_id)
        if item is None or item.order_id != order_id:
            abort(404)
        terms = list(
            db.execute(
                select(StrategyTerms).where(StrategyTerms.line_item_id == item.id)
            ).scalars()
        )

        def keys_of(term):
            return [k for k in (term.linked_keys or "").splitlines() if k.strip()]

        if form.get("unlink"):
            term = next((t for t in terms if str(t.id) == form["unlink"]), None)
            key = (form.get("key") or "").strip()
            if term is not None:
                term.linked_keys = "\n".join(
                    k for k in keys_of(term) if k != key
                ) or None
        else:
            key = (form.get("key") or "").strip()
            wanted = form.get("term") or ""
            term = next((t for t in terms if str(t.id) == wanted), None)
            label = wanted[4:].strip() if wanted.startswith("new:") else ""
            if term is None and label:
                # Any strategy, not only the sold ones: a row for it, then
                # the link. Added from the +, a second of the same targeting
                # gets its own numbered row.
                taken = {t.label.lower() for t in terms}
                term = next((t for t in terms if t.label.lower() == label.lower()), None) if key else None
                if term is None:
                    base, n = label, 1
                    while label.lower() in taken:
                        n += 1
                        label = f"{base} {n}"
                    first = not terms
                    term = StrategyTerms(
                        order_id=order_id, line_item_id=item.id, label=label,
                        match_key=sheets.match_key(base),
                        sort_order=max((t.sort_order or 0 for t in terms), default=-1) + 1,
                        source="linked by hand" if key else "added by hand",
                        added_by_hand=True,
                        rate=item.goal_cpm or item.goal_cpc or item.goal_cpe,
                        # The only row carries the whole line.
                        monthly_target=(item.monthly_impressions or item.monthly_spend
                                        or item.client_monthly_budget) if first else None,
                        total_target=(item.total_impressions or item.total_spend
                                      or item.client_total_budget) if first else None,
                    )
                    db.add(term)
                    terms.append(term)
            if key and term is not None:
                for other in terms:
                    if key in keys_of(other):
                        other.linked_keys = "\n".join(
                            k for k in keys_of(other) if k != key
                        ) or None
                term.linked_keys = "\n".join(keys_of(term) + [key])
        item.terms_locked = True

    back = request.referrer or ""
    if not back.startswith(request.host_url):
        back = url_for("details_page", order_id=order_id, line_item_id=line_item_id)
    return redirect(back)


@app.route("/orders/<int:order_id>/details/<int:line_item_id>/check", methods=["POST"])
@login_required
def details_check(order_id: int, line_item_id: int):
    """Record the weekly check - the Updates sheet row."""
    form = request.form
    raw_date = (form.get("checked_on") or "").strip()
    try:
        checked_on = dt.date.fromisoformat(raw_date) if raw_date else dt.date.today()
    except ValueError:
        checked_on = dt.date.today()
    tracking = {"yes": True, "no": False}.get(form.get("tracking_conversions") or "")

    with session_scope() as db:
        view = details.details_view(db, order_id, line_item_id)
        if view is None:
            abort(404)
        details.record_check(
            db,
            view,
            checked_on=checked_on,
            author=_note_author(form.get("author")),
            tracking_conversions=tracking,
            search_terms_checked=bool(form.get("search_terms_checked")),
            optimizations=(form.get("optimizations") or "").strip() or None,
            notes=(form.get("notes") or "").strip() or None,
        )

    flash(f"Weekly check saved for {checked_on:%-d %b}.")
    return redirect(
        url_for("details_page", order_id=order_id, line_item_id=line_item_id)
        + "#checks"
    )


@app.route(
    "/orders/<int:order_id>/details/<int:line_item_id>/check/<int:check_id>/delete",
    methods=["POST"],
)
@login_required
def details_check_delete(order_id: int, line_item_id: int, check_id: int):
    with session_scope() as db:
        check = db.get(WeeklyCheck, check_id)
        if check and check.order_id == order_id:
            db.delete(check)
    return redirect(
        url_for("details_page", order_id=order_id, line_item_id=line_item_id)
        + "#checks"
    )


# --------------------------------------------------------------------------
# Campaign linking
# --------------------------------------------------------------------------
# One link save at a time: a double click sent two, and both inserted.
_link_lock = threading.Lock()


@app.route("/orders/<int:order_id>/link", methods=["POST"])
@login_required
def campaign_link(order_id: int):
    """Set which DSP campaigns a line item was bought on.

    The whole set arrives at once, so unticking one removes it. A line item
    can carry several: a Meta line split into an impressions campaign and a
    leads campaign is ordinary, and reading only one of them understates the
    line by whatever the other ran.

    A campaign already on another line item is shared, not moved: older
    setups ran one campaign across several line items, and each day of it
    goes to the line item whose dates it falls in, so nothing counts twice.
    """
    line_item_id = request.form.get("line_item_id", type=int)
    picked = [
        raw.strip() for raw in request.form.getlist("campaign") if raw.strip()
    ]
    verified = request.form.get("ops_verified") == "on"
    who = (request.form.get("linked_by") or "").strip() or None

    with _link_lock, session_scope() as db:
        item = db.get(LineItem, line_item_id) if line_item_id else None
        if item is None or item.order_id != order_id:
            abort(404)

        existing = {
            (link.data_source, link.campaign_id): link
            for link in db.execute(
                select(CampaignLink).where(CampaignLink.line_item_id == item.id)
            ).scalars()
        }

        wanted: set[tuple[str, str]] = set()
        for raw in picked:
            source, _, campaign_id = raw.partition("\u241f")
            if campaign_id:
                wanted.add((source, campaign_id))

        # Campaigns that reach this line item on its id. Ticked, they need no
        # link; unticked, they are left out of it.
        id_matched: set[tuple[str, str]] = set()
        if item.external_id:
            order = item.order
            paced = [li for li in order.line_items if products.is_paced(li.product)]
            join = views._delivery_join(db, paced)
            for source, campaign, ext_order in db.execute(
                select(
                    DailyDelivery.data_source, DailyDelivery.campaign_id,
                    DailyDelivery.external_order_id,
                ).where(DailyDelivery.external_line_item_id == item.external_id).distinct()
            ):
                if join.resolve(ext_order, item.external_id) == item.id:
                    id_matched.add((source, campaign))
        excluded_now = 0
        for key in id_matched:
            link = existing.pop(key, None)
            if key in wanted:
                wanted.discard(key)
                if link is not None:
                    db.delete(link)
            elif link is None:
                db.add(CampaignLink(
                    line_item_id=item.id, data_source=key[0], campaign_id=key[1],
                    excluded=True, linked_by=who,
                ))
                excluded_now += 1
            elif not link.excluded:
                link.excluded = True
                excluded_now += 1

        for key, link in existing.items():
            if key not in wanted:
                db.delete(link)
            elif link.excluded:
                link.excluded = False

        for source, campaign_id in sorted(wanted):
            link = existing.get((source, campaign_id))
            if link is not None:
                link.ops_verified = verified
                link.linked_by = who or link.linked_by
                continue

            name = db.execute(
                select(func.max(DailyDelivery.campaign_name)).where(
                    DailyDelivery.data_source == source,
                    DailyDelivery.campaign_id == campaign_id,
                )
            ).scalar()
            db.add(
                CampaignLink(
                    line_item_id=item.id,
                    data_source=source,
                    campaign_id=campaign_id,
                    campaign_name=name,
                    ops_verified=verified,
                    linked_by=who,
                )
            )

        removed = len(set(existing) - wanted) + excluded_now
        added = len(wanted - set(existing))

    if request.headers.get("X-Requested-With") == "fetch":
        # Saved from the dialog without a reload: the order page rebuilds in
        # the background instead of while the buyer waits (kiri 2026-11-23).
        if _warmer_started:
            pagecache.prefetch([url_for("order_detail", order_id=order_id)])
        parts = []
        if added:
            parts.append(f"{added} campaign{'' if added == 1 else 's'} linked")
        if removed:
            parts.append(f"{removed} removed")
        return jsonify(ok=True, message=(", ".join(parts) + ".") if parts else "Updated.")
    if not wanted and not removed and not id_matched:
        flash("Nothing picked.")
    elif not wanted:
        flash("Link removed.")
    else:
        parts = []
        if added:
            parts.append(f"{added} campaign{'' if added == 1 else 's'} linked")
        if removed:
            parts.append(f"{removed} removed")
        flash(", ".join(parts) + "." if parts else "Updated.")
    return redirect(url_for("order_detail", order_id=order_id))


@app.route("/orders/<int:order_id>/link/<int:line_item_id>/clear", methods=["POST"])
@login_required
def campaign_unlink(order_id: int, line_item_id: int):
    with session_scope() as db:
        item = db.get(LineItem, line_item_id)
        if item is None or item.order_id != order_id:
            abort(404)
        for link in db.execute(
            select(CampaignLink).where(CampaignLink.line_item_id == item.id)
        ).scalars():
            db.delete(link)
    flash("Link removed.")
    return redirect(url_for("order_detail", order_id=order_id))


# --------------------------------------------------------------------------
# Home and My Day
# --------------------------------------------------------------------------
@app.route("/home")
@login_required
def home():
    weekday = schedule.today_weekday()
    with session_scope() as db:
        schedule.seed_if_empty(db)
        today = schedule.by_day(db, weekday)
        as_of = views.latest_delivery_date(db)
    if _warmer_started:
        # Each name here is a click away; build their pages behind this one.
        pagecache.prefetch([url_for("my_day", buyer=b, day=weekday) for b in today])
    return render_template(
        "home.html",
        nav="home",
        weekday=weekday,
        day_name=schedule.WEEKDAYS[weekday],
        today=today,
        as_of=as_of,
    )


MY_DAY_COOKIE = "my_day_buyer"
MY_DAY_DAY_COOKIE = "my_day_day"


@app.route("/my-day")
@login_required
def my_day():
    buyer = request.args.get("buyer")
    day = request.args.get("day")
    # Coming back from an order: the buyer always, and the day picked
    # earlier today. A day picked yesterday falls back to today.
    remembered_day = None
    stamp, _, saved = (request.cookies.get(MY_DAY_DAY_COOKIE) or "").partition(":")
    if stamp == dt.date.today().isoformat() and saved.isdigit():
        remembered_day = saved
    remembered = request.cookies.get(MY_DAY_COOKIE)
    if buyer is None and not remembered:
        remembered = _launcher_buyer()
    if (not buyer and remembered) or (day is None and remembered_day):
        args = {k: v for k, v in request.args.items()}
        if not buyer and remembered:
            args["buyer"] = remembered
        if day is None and remembered_day:
            args["day"] = remembered_day
        return redirect(url_for("my_day", **args))
    response = make_response(_my_day_page())
    if buyer:
        response.set_cookie(MY_DAY_COOKIE, buyer, max_age=60 * 60 * 24 * 365, samesite="Lax")
    if day is not None and day.isdigit():
        response.set_cookie(MY_DAY_DAY_COOKIE, f"{dt.date.today().isoformat()}:{day}",
                            max_age=60 * 60 * 24, samesite="Lax")
    return response


def _launcher_buyer() -> str | None:
    """The buyer signed in to the launcher, by the schedule's names."""
    address = launcher_door.email(request.environ)
    if not address:
        return None
    with session_scope() as db:
        schedule.seed_if_empty(db)
        return launcher_door.buyer_of(address, schedule.buyers(db))


def _note_author(typed: str | None) -> str | None:
    """Who wrote a note: the name typed, else the person signed in to the launcher."""
    if (typed or "").strip():
        return typed.strip()
    address = launcher_door.email(request.environ)
    if not address:
        return None
    return _launcher_buyer() or re.split(r"[._+-]", address.split("@")[0])[0].title()


def _my_day_weekday() -> int:
    try:
        weekday = int(request.args.get("day", schedule.today_weekday()))
    except ValueError:
        return schedule.today_weekday()
    return weekday if 0 <= weekday <= 4 else schedule.today_weekday()


@app.route("/pinned")
@login_required
def pinned():
    """The pinned orders, in one table like My Day."""
    with session_scope() as db:
        ids = list(db.execute(
            select(PinnedOrder.order_id).order_by(PinnedOrder.pinned_at, PinnedOrder.order_id)
        ).scalars())
        rows = views.overview(
            db, as_of=_as_of(), order_ids=ids, include_ended=True, include_non_io=True,
        ) if ids else []
        order = {oid: i for i, oid in enumerate(ids)}
        rows.sort(key=lambda r: order.get(r.order.id, len(order)))
        as_of = rows[0].as_of if rows else views.latest_delivery_date(db)
        _add_trends(db, rows, as_of)
        # The last change on each order: an SA push or a note someone wrote.
        last_edits = {}
        if ids:
            for n in db.execute(
                select(DayNote).where(DayNote.order_id.in_(ids))
                .order_by(DayNote.date, DayNote.id)
            ).scalars():
                last_edits[n.order_id] = n
        return render_template(
            "pinned.html", nav="pinned", rows=rows,
            page_total=views.page_total(rows), as_of=as_of, last_edits=last_edits,
        )


@app.route("/search")
@login_required
def search_orders():
    """Orders by client, name or number, for the launcher's Ctrl K."""
    query = (request.args.get("q") or "").strip()
    if len(query) < 2:
        return jsonify(orders=[])
    with session_scope() as db:
        return jsonify(orders=views.find_orders(db, query))


@app.route("/pins")
@login_required
def pins_list():
    with session_scope() as db:
        return jsonify(ids=list(db.execute(select(PinnedOrder.order_id)).scalars()))


@app.route("/pins/<int:order_id>", methods=["POST"])
@login_required
def pins_toggle(order_id: int):
    """Pin or unpin an order. `on` = 1 pins, 0 unpins."""
    on = request.form.get("on", "1") == "1"
    with session_scope() as db:
        pin = db.get(PinnedOrder, order_id)
        if on and pin is None and db.get(Order, order_id) is not None:
            db.add(PinnedOrder(order_id=order_id))
        elif not on and pin is not None:
            db.delete(pin)
    return jsonify(pinned=on)


@cached_page
def _my_day_page():
    buyer = request.args.get("buyer")
    weekday = _my_day_weekday()
    with session_scope() as db:
        schedule.seed_if_empty(db)
        buyers = schedule.buyers(db)
        markets_all = schedule.all_markets(db)
        rows, partners, missing = [], [], []
        if buyer:
            # A buyer's day is the partners the sheet gives them that day,
            # plus their own orders under any partner updated that day: the
            # sheet assigns partners, the orders drop assigns orders, and
            # the two disagree (Laura's Lotus Las Vegas orders sit on
            # Olivia's Thursday). Only those partners are paced, so the page
            # works out tens of orders, not the whole book.
            partners = schedule.day_markets(db, buyer, weekday)
            mine, missing = schedule.matching_markets(db, partners)
            full_name = schedule.order_buyer(db, buyer)
            theirs = []
            if full_name:
                day = set(schedule.day_market_values(db, weekday))
                theirs = [
                    m for m in db.execute(
                        select(Client.market)
                        .join(Order, Order.client_id == Client.id)
                        .where(Order.buyer == full_name, Client.market.isnot(None))
                        .distinct()
                    ).scalars() if m in day
                ]
            mine_keys = {schedule.key(m) for m in mine}
            markets = sorted(set(mine) | set(theirs))
            rows = [
                r for r in (views.overview(db, as_of=_as_of(), markets=markets) if markets else [])
                if (schedule.key(r.client.market) in mine_keys
                    or (full_name and r.order.buyer == full_name))
                # Only orders they run: the buyer for programmatic products,
                # the paid media buyer for paid media (kiri, 11/23).
                and team_sheet.runs(r.team, buyer, full_name)
            ]
            shown = {r.client.market for r in rows if r.client.market}
            partners = sorted(set(partners) | shown, key=str.lower)
        as_of = rows[0].as_of if rows else views.latest_delivery_date(db)
        _add_trends(db, rows, as_of)
        return render_template(
            "my_day.html",
            nav="myday",
            buyer=buyer,
            buyers=buyers,
            markets_all=markets_all,
            weekday=weekday,
            weekdays=schedule.WEEKDAYS,
            partners=partners,
            missing=missing,
            rows=rows,
            page_total=views.page_total(rows),
            as_of=as_of,
        )


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------
@app.route("/data", methods=["POST"])
@login_required
def data_action():
    """Do the thing, then redirect.

    Rendering the page straight from the POST left the browser offering to
    resubmit on every refresh - and the page tells you to refresh. Accepting
    that offer would start a second sweep on top of the first, which is two
    ingests plus the worker and back over the memory limit.
    """
    message = None
    action = request.form.get("action")
    if action == "ingest":
        message = _start_sweep(
            force=request.form.get("force") == "on",
            max_mb=float(request.form["max_mb"]) if request.form.get("max_mb") else None,
        )
    elif action == "reread-orders":
        # The sold side only. It is minutes, where a forced sweep of
        # everything is the whole delivery history - gigabytes that say
        # nothing new about what was sold.
        message = _start_sweep(force=True, kind=loader.ORDERS)
    elif action == "load-one":
        message = _start_sweep(only=request.form.get("key"), force=True)
    elif action == "upload":
        upload = request.files.get("file")
        if upload and upload.filename:
            # The same filename rule the S3 sweep uses, so an uploaded
            # file behaves exactly as it would from the bucket.
            kind = loader.classify(upload.filename)
            if kind is None:
                message = (
                    f"{upload.filename} is not recognised. Delivery files "
                    "start with 'client-serve' and order files with 'orders'."
                )
            else:
                # To disk, not through memory: a 69MB drop read whole
                # costs more than a worker has.
                path = _spool(upload)
                try:
                    with session_scope() as db:
                        if kind == loader.ORDERS:
                            with open(path, "rb") as handle:
                                imported, frame = loader.load_orders_bytes(
                                    db, handle.read(), upload.filename
                                )
                            message = f"{upload.filename}: {imported.summary()}."
                            if frame.unmapped_note:
                                message += (
                                    f" Unrecognised columns: {frame.unmapped_note}"
                                )
                        else:
                            written, _ = loader.load_delivery_file(
                                db, path, upload.filename
                            )
                            message = (
                                f"Loaded {written:,} delivery rows "
                                f"from {upload.filename}."
                            )
                finally:
                    if os.path.exists(path):
                        os.unlink(path)
        else:
            message = "Pick a file first."
    elif action == "auto-link":
        with session_scope() as db:
            made = views.auto_link_campaigns(db)
        if made:
            pagecache.edited()
        message = f"{made} campaigns linked by name."
    elif action == "move-rows":
        with session_scope() as db:
            moved = views.retarget_orphan_rows(db, as_of=_as_of())
        if moved:
            pagecache.edited()
        message = f"{moved} split rows moved or removed."
    elif action == "adopt":
        with session_scope() as db:
            message = adopt_unmatched_delivery(db).summary()
    elif action == "recompute":
        with session_scope() as db:
            message = recompute_terms(db).summary()
    elif action == "schedule":
        upload = request.files.get("file")
        if upload and upload.filename:
            try:
                with session_scope() as db:
                    count = schedule.load(db, upload.read().decode("utf-8-sig"))
                pagecache.edited()
                message = f"Schedule loaded: {count} partners."
            except (ValueError, UnicodeDecodeError) as exc:
                message = f"Schedule not loaded: {exc}"
    elif action == "draft-splits":
        with session_scope() as db:
            message = views.draft_missing_splits(db, as_of=_as_of()).summary()
            moved = views.retarget_orphan_rows(db, as_of=_as_of())
            if moved:
                message += f"; {moved} split rows moved or removed"
            extra = views.add_extra_lines(db, as_of=_as_of())
            if extra:
                message += f"; {extra} second lines added"
            lone = views.fill_lone_rows(db)
            if lone:
                message += f"; {lone} single rows given their product's goals"

    if message:
        flash(message)
    return redirect(url_for("data_page"))


@app.route("/data/db-activity")
@login_required
def data_db_activity():
    """Live database sessions: what each is running, waiting on, and for how long."""
    from sqlalchemy import text

    with session_scope() as db:
        rows = db.execute(text(
            "SELECT pid, state, wait_event_type, wait_event, "
            "extract(epoch FROM now() - xact_start)::int AS xact_secs, "
            "extract(epoch FROM now() - query_start)::int AS query_secs, "
            "left(query, 300) AS query "
            "FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() ORDER BY xact_start NULLS LAST"
        )).mappings().all()
        locks = db.execute(text(
            "SELECT blocked.pid AS blocked, blocking.pid AS blocking "
            "FROM pg_stat_activity blocked "
            "JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS b(pid) ON true "
            "JOIN pg_stat_activity blocking ON blocking.pid = b.pid"
        )).mappings().all()
    return jsonify(sessions=[dict(r) for r in rows], blocks=[dict(r) for r in locks])


@app.route("/data")
@login_required
def data_page():
    with session_scope() as db:
        files = list(
            db.execute(
                select(IngestedFile).order_by(IngestedFile.ingested_at.desc()).limit(25)
            ).scalars()
        )
        latest = views.latest_delivery_date(db)
        loaded = {row.s3_key: row for row in db.execute(select(IngestedFile)).scalars()}
        counts = {
            "clients": db.execute(select(func.count()).select_from(Client)).scalar(),
            "orders": db.execute(select(func.count()).select_from(Order)).scalar(),
        }
    bucket_files = []
    try:
        from ingest import s3

        for obj in s3.list_objects():
            record = loaded.get(obj.key)
            bucket_files.append({
                "key": obj.key,
                "name": obj.key.rsplit("/", 1)[-1],
                "kind": loader.classify(obj.key) or "unknown",
                "mb": obj.size / 1e6,
                "status": (record.status if record and record.etag == obj.etag
                           else ("stale" if record else "")),
                "rows": record.rows_written if record else None,
            })
    except Exception as exc:
        app.logger.warning("could not list the bucket: %s", exc)
        bucket_files = []

    return render_template(
        "data.html",
        files=files,
        bucket_files=bucket_files,
        latest=latest,
        counts=counts,
        sweep_running=_sweep_running(),
        bucket=settings.s3_bucket,
        prefix=settings.s3_prefix,
    )


# --------------------------------------------------------------------------
# Exports
# --------------------------------------------------------------------------
@app.route("/export/overview.xlsx")
@login_required
def export_overview():
    with session_scope() as db:
        rows = views.overview(
            db,
            as_of=_as_of(),
            include_ended=request.args.get("ended") == "1",
            include_non_io=request.args.get("allorders") == "1",
        )
        book = exports.overview_workbook(rows)
    return _xlsx(book, "adtini-pacing-overview")


@app.route("/export/monthly-impressions.xlsx")
def export_monthly_impressions():
    """Laura's monthly impressions report (MASTER + a tab per account
    director). ?month=YYYY-MM, default last month. Signed in, or with the
    export token, so a scheduled job can pull it on the 1st."""
    import monthly

    if settings.app_password and not _signed_in() and not _adtini_token_ok():
        return redirect(url_for("login", next=request.full_path))

    month = monthly.last_month()
    raw = (request.args.get("month") or "").strip()
    if raw:
        try:
            month = dt.datetime.strptime(raw, "%Y-%m").date()
        except ValueError:
            abort(400)
    if request.args.get("debug") == "zero" and _adtini_token_ok():
        with session_scope() as db:
            return jsonify(monthly.zero_serve_debug(db, month))
    stem = f"{month:%m}_{month:%B_%Y} Monthly Impressions"
    rows = _monthly_rows(month, wait=True)
    buyer = (request.args.get("buyer") or "").strip()
    if buyer:
        rows = [r for r in rows if r.buyer == buyer]
        stem += f" - {buyer}"
    with session_scope() as db:
        notes = monthly.load_notes(db, month)
    buffer = io.BytesIO()
    monthly.workbook(rows, notes).save(buffer)
    return _xlsx_bytes(buffer.getvalue(), stem)


# Building a month takes ~100s; it stays the same until new data loads.
_MONTHLY_CACHE: dict = {}
_MONTHLY_BUILDING: set = set()
_MONTHLY_LOCK = threading.Lock()


def _monthly_key(month):
    import monthly
    with session_scope() as db:
        return (month, monthly.data_stamp(db), settings.build)


def _build_monthly(key):
    import monthly
    try:
        with session_scope() as db:
            rows = monthly.report(db, key[0])
            monthly.store(db, key[0], rows, key[1], key[2])
        _MONTHLY_CACHE[key[0]] = (key, rows)
    finally:
        with _MONTHLY_LOCK:
            _MONTHLY_BUILDING.discard(key)


def _start_monthly_build(key):
    with _MONTHLY_LOCK:
        if key not in _MONTHLY_BUILDING:
            _MONTHLY_BUILDING.add(key)
            threading.Thread(target=_build_monthly, args=(key,), daemon=True).start()


def _monthly_rows(month, wait=False):
    """The month's report rows: memory, then the stored copy (built by the
    nightly sweep), then a fresh build. A stale stored copy is served at once
    while a rebuild runs. wait=False returns None while a first build runs."""
    import monthly
    key = _monthly_key(month)
    hit = _MONTHLY_CACHE.get(month)
    if hit and hit[0] == key:
        return hit[1]
    with session_scope() as db:
        stored = monthly.load_stored(db, month)
    if stored is not None:
        stamp, build, rows, frozen = stored
        if frozen or (month, stamp, build) == key:
            _MONTHLY_CACHE[month] = (key, rows)
        else:
            _start_monthly_build(key)
        return rows
    if wait:
        _build_monthly(key)
        return _MONTHLY_CACHE[month][1]
    _start_monthly_build(key)
    return None


@app.route("/monthly")
@login_required
def monthly_page():
    import monthly
    last = monthly.last_month()
    this = dt.date.today().replace(day=1)
    months = []  # previous months, before last month
    y, m = last.year, last.month
    for _ in range(12):
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        months.append(dt.date(y, m, 1))
    month = last
    raw = (request.args.get("month") or "").strip()
    if raw:
        try:
            month = dt.datetime.strptime(raw, "%Y-%m").date()
        except ValueError:
            abort(400)
    rows = _monthly_rows(month)
    buyer = (request.args.get("buyer") or "").strip()
    buyers = sorted({r.buyer for r in rows or [] if r.buyer})
    shown = [r for r in rows or [] if not buyer or r.buyer == buyer]
    with session_scope() as db:
        notes = monthly.load_notes(db, month)
    flags = [r.flag for r in shown]
    stats = {
        "orders": len(set().union(*(r.orders for r in shown))) if shown else 0,
        "lines": sum(r.lines for r in shown),
        "off": flags.count("off"), "mid": flags.count("mid"),
        "far": flags.count("far"), "ok": flags.count(""),
    }
    return render_template(
        "monthly.html", nav="monthly", month=month, months=months, last=last, this=this,
        rows=shown, buyers=buyers, buyer=buyer, building=rows is None,
        notes=notes, row_key=monthly.row_key, pill=products.lookup, stats=stats,
    )


@app.route("/monthly/why")
@login_required
def monthly_why():
    import monthly
    month = monthly.last_month()
    raw = (request.args.get("month") or "").strip()
    if raw:
        try:
            month = dt.datetime.strptime(raw, "%Y-%m").date()
        except ValueError:
            abort(400)
    q = (request.args.get("q") or "").strip()
    if len(q) < 3:
        abort(400)
    with session_scope() as db:
        if request.args.get("batch"):
            return jsonify(monthly.why_batch(db, month, q))
        return jsonify(monthly.why_missing(db, month, q))


@app.route("/monthly/note", methods=["POST"])
@login_required
def monthly_note():
    import monthly
    body = request.get_json(silent=True) or {}
    try:
        month = dt.datetime.strptime(str(body.get("month") or ""), "%Y-%m").date()
    except ValueError:
        abort(400)
    key = str(body.get("key") or "")[:400]
    if not key:
        abort(400)
    with session_scope() as db:
        monthly.save_note(db, month, key, str(body.get("body") or "")[:4000])
    return jsonify(ok=True)

@app.route("/export/orders/<int:order_id>.xlsx")
@login_required
def export_order(order_id: int):
    with session_scope() as db:
        grid_range = request.args.get("grid") or "month"
        if grid_range not in dict(views.GRID_RANGES):
            grid_range = "month"
        view = views.order_view(
            db, order_id, as_of=_as_of(), grid_range=grid_range
        )
        if view is None:
            abort(404)
        book = exports.order_workbook(view)
        name = f"{view.client.name}-{view.order.name}"
    return _xlsx(book, name)


def _xlsx_bytes(data: bytes, stem: str) -> Response:
    safe = "".join(c if c.isalnum() or c in "-_ " else "-" for c in stem)[:80].strip()
    return Response(
        data,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe}.xlsx"'},
    )


def _xlsx(book, stem: str) -> Response:
    buffer = io.BytesIO()
    book.save(buffer)
    buffer.seek(0)
    safe = "".join(c if c.isalnum() or c in "-_ " else "-" for c in stem)[:80].strip()
    return Response(
        buffer.read(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe}.xlsx"'},
    )


@app.errorhandler(500)
@app.errorhandler(Exception)
def on_error(error):
    """Log the traceback, and say something a person can act on.

    Flask's default 500 page says only that something went wrong, which is
    nothing to go on when the app is on Render and the reader is not.
    """
    if isinstance(error, HTTPException):
        return error
    app.logger.exception("unhandled error on %s", request.path)
    return render_template("error.html", detail=str(error)), 500


@app.before_request
def _mark_start():
    request._started = time.perf_counter()


@app.after_request
def _server_timing(response):
    """How long the server actually took, in the browser's own timing panel.

    A page can feel slow for reasons the server never sees - a cold
    instance, half a CPU, the network - and guessing between those wastes
    more time than measuring them.
    """
    started = getattr(request, "_started", None)
    if started is not None:
        response.headers["Server-Timing"] = (
            f"app;dur={(time.perf_counter() - started) * 1000:.0f}"
        )
    return response


@app.route("/api/sa-alerts", methods=["POST"])
def sa_alerts_post():
    """The launcher's nightly StackAdapt alerts. Replaces that run date's rows.

    Token auth (X-Alerts-Token = SA_ALERTS_TOKEN), not the login: a cron posts it.
    """
    token = os.getenv("SA_ALERTS_TOKEN", "")
    sent = request.headers.get("X-Alerts-Token", "")
    if not token or not hmac.compare_digest(token, sent):
        abort(403)
    body = request.get_json(silent=True) or {}
    try:
        run_date = dt.date.fromisoformat(body.get("run_date") or "")
    except ValueError:
        abort(400)
    rows = body.get("alerts") or []
    with session_scope() as db:
        db.query(SaAlert).filter(SaAlert.run_date == run_date).delete()
        for a in rows:
            db.add(SaAlert(
                run_date=run_date,
                external_order_id=str(a.get("order_id") or "")[:64] or None,
                external_line_item_id=str(a.get("line_item_id") or "")[:64] or None,
                group_id=str(a.get("group_id") or "")[:64] or None,
                group_name=(a.get("group") or "")[:400] or None,
                campaign_id=str(a.get("campaign_id") or "")[:64] or None,
                campaign_name=(a.get("campaign") or "")[:400] or None,
                kind=(a.get("kind") or "")[:40],
                alert=a.get("alert"),
                adjustment=a.get("adjustment"),
                status=(a.get("status") or "")[:300] or None,
            ))
    return {"ok": True, "run_date": run_date.isoformat(), "alerts": len(rows)}


LINES_TTL = 1800
TOTALS_TTL = 3 * 3600  # delivery only changes when a load lands
_LINES_LOCK = threading.Lock()
_LINES_BUSY: set[str] = set()


def _lines_file(name: str) -> str:
    """"full", "active" or "totals", as gzipped JSON on disk, shared by both workers.

    The list was a dict in each worker's memory, turned into 34 MB of text on
    every request. The launcher asks for it several times a minute, which took
    the service past 4 GB (12/31)."""
    return os.path.join(tempfile.gettempdir(), f"adtini-pacing-lines-{name}.json.gz")


def _lines_meta(name: str) -> dict | None:
    try:
        with open(_lines_file(name) + ".meta") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _lines_place(name: str, part: str, meta: dict) -> None:
    path = _lines_file(name)
    with open(part + ".meta", "w") as handle:
        json.dump(meta, handle)
    os.replace(part, path)
    os.replace(part + ".meta", path + ".meta")


def _lines_save(name: str, part: str, meta: dict) -> None:
    """Swap a finished file in, and keep a copy in the database: the disk starts empty on every deploy."""
    with open(part, "rb") as handle:
        body = handle.read()
    _lines_place(name, part, meta)
    with session_scope() as db:
        db.merge(ApiCopy(name=f"lines-{name}", body=body, meta=json.dumps(meta)))


def _lines_restore() -> None:
    with session_scope() as db:
        for name in ("totals", "active", "full"):
            if _lines_meta(name):
                continue
            row = db.get(ApiCopy, f"lines-{name}")
            if row:
                part = f"{_lines_file(name)}.{os.getpid()}"
                with open(part, "wb") as handle:
                    handle.write(row.body)
                _lines_place(name, part, json.loads(row.meta))


def _lines_stale(meta: dict | None, ttl: int = LINES_TTL) -> bool:
    # a newer RZ sync (e.g. the launcher's Sync button) makes the copy stale
    return (not meta or time.time() - meta["at"] > ttl
            or meta["rz_synced_at"] != _rz_synced_at())


def _lines_served(db, line: str | None = None) -> dict[str, list]:
    """{line id: [to date, last day, this month, last 7 days]}, every data source, in one pass."""
    today = dt.date.today()
    day, imps = DailyDelivery.date, DailyDelivery.impressions
    lid = DailyDelivery.external_line_item_id
    saved = rollups.done(db, before=today - dt.timedelta(days=8))
    rows = db.query(
        lid, func.sum(imps), func.max(day),
        # 12/27 launcher (kiri's December 90% rule for AdLib moves): this month's delivery and the last 7 days per
        # line, so a tool can tell what a line served in December and its current daily rate
        func.sum(case((day >= today.replace(day=1), imps), else_=0.0)),
        func.sum(case(((day >= today - dt.timedelta(days=8)) & (day < today - dt.timedelta(days=1)), imps), else_=0.0)),
    ).filter((lid == line) if line else lid.isnot(None), rollups.days_not_in(saved)).group_by(lid)
    M = DeliveryMonth
    ml = M.external_line_item_id
    past = {k: (total, last) for k, total, last in db.query(ml, func.sum(M.impressions), func.max(M.last_day)).filter(
        (ml == line) if line else ml.isnot(None), M.month.in_(saved)).group_by(ml)} if saved else {}
    out = {k: [int((total or 0) + past.get(k, (0, None))[0]), last.isoformat() if last else None, int(month or 0), int(week or 0)]
           for k, total, last, month, week in rows}
    out.update({k: [int(total or 0), last.isoformat() if last else None, 0, 0] for k, (total, last) in past.items() if k not in out})
    return out


def _lines_totals(db) -> dict[str, list]:
    """The delivery sums, kept for TOTALS_TTL: they read the whole delivery history, minutes of database time."""
    today = dt.date.today().isoformat()
    meta = _lines_meta("totals")
    if not _lines_stale(meta, TOTALS_TTL) and meta.get("day") == today:
        with gzip.open(_lines_file("totals"), "rt") as handle:
            return json.load(handle)
    served = _lines_served(db)
    part = f"{_lines_file('totals')}.{os.getpid()}"
    with gzip.open(part, "wt", compresslevel=3) as out:
        json.dump(served, out)
    _lines_save("totals", part, {"at": time.time(), "rz_synced_at": _rz_synced_at(), "day": today})
    return served


def _lines_build() -> None:
    """Write both lists line by line, then swap them in."""
    parts = {name: f"{_lines_file(name)}.{os.getpid()}" for name in ("active", "full")}
    outs = {name: gzip.open(part, "wb", compresslevel=3) for name, part in parts.items()}
    counts = dict.fromkeys(parts, 0)
    try:
        with session_scope() as db:
            head = _lines_head(db)
            served = _lines_totals(db)
            for out in outs.values():
                out.write((json.dumps(head)[:-1] + ', "lines": [').encode())
            for row in _lines_rows(db, served):
                text = json.dumps(row)
                for name in ("active", "full") if _line_active(row) else ("full",):
                    outs[name].write(((", " if counts[name] else "") + text).encode())
                    counts[name] += 1
        for name, out in outs.items():
            out.write(f'], "count": {counts[name]}}}'.encode())
    finally:
        for out in outs.values():
            out.close()
    for name, part in parts.items():
        _lines_save(name, part, {"at": time.time(), "rz_synced_at": head["rz_synced_at"]})


def _lines_warm() -> None:
    import fcntl

    try:
        with open(_lines_file("full") + ".lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return  # the other worker is building it
            if any(_lines_stale(_lines_meta(name)) for name in ("active", "full")):
                _lines_build()
    except Exception:
        logging.getLogger(__name__).exception("lines cache warm failed")
    finally:
        with _LINES_LOCK:
            _LINES_BUSY.clear()
        _free_memory()


def _lines_response(name: str) -> Response:
    """The stored copy, sent a piece at a time, so a request holds almost nothing."""
    handle = open(_lines_file(name), "rb")
    headers = {"Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("Accept-Encoding", ""):
        headers["Content-Encoding"] = "gzip"
        headers["Content-Length"] = str(os.fstat(handle.fileno()).st_size)
        source = handle
    else:
        source = gzip.GzipFile(fileobj=handle)

    def pieces():
        while chunk := source.read(262_144):
            yield chunk

    response = Response(pieces(), mimetype="application/json", headers=headers)
    response.call_on_close(handle.close)
    return response


@app.route("/api/lines")
def api_lines():
    """Cached 30 minutes (the build takes about a minute, longer than Render's request limit). A stale copy is
    served while a fresh one builds in the background; with no copy yet the answer is 202 {"warming": true},
    so the caller retries shortly. ?fresh=1 builds it inline (tests, scripts). ?line=<id> answers for one line,
    straight from the database: use it when one line is all that's needed."""
    if not _adtini_token_ok():
        abort(403)
    active = request.args.get("active") == "1"
    line = (request.args.get("line") or "").strip()
    if line or request.args.get("fresh") == "1" or app.config.get("TESTING"):
        return _lines_payload(active, line or None)
    name = "active" if active else "full"
    meta = _lines_meta(name)
    if not meta:
        _lines_restore()
        meta = _lines_meta(name)
    if _lines_stale(meta):
        with _LINES_LOCK:
            start = not _LINES_BUSY
            _LINES_BUSY.add("lines")
        if start:
            threading.Thread(target=_lines_warm, daemon=True).start()
    if not meta:
        return {"warming": True}, 202
    return _lines_response(name)


def _rz_synced_at() -> str | None:
    with session_scope() as db:
        at = (db.query(IngestedFile.ingested_at).filter(IngestedFile.s3_key.like("rz://orders/%"))
              .order_by(IngestedFile.s3_key.desc()).limit(1).scalar())
    return at.isoformat() + "Z" if at else None


@app.route("/api/rz/sync", methods=["GET", "POST"])
def api_rz_sync():
    """Run the RZ orders sync now (the launcher's Sync button). GET says whether one is running and when the
    last one landed. Token auth like /api/lines. Needs RZ_USER / RZ_PASS on this service."""
    if not _adtini_token_ok(request.get_json(silent=True) or {}):
        abort(403)
    if request.method == "POST":
        if not os.environ.get("RZ_USER") or not os.environ.get("RZ_PASS"):
            return {"error": "RZ_USER / RZ_PASS are not set on the pacing web service"}, 409
        msg = _start_sweep(rz_only=True)
        return {"message": msg, "running": _sweep_running(), "rz_synced_at": _rz_synced_at()}, 202
    return {"running": _sweep_running(), "rz_synced_at": _rz_synced_at()}


def _lines_payload(active: bool, line: str | None = None) -> dict:
    with session_scope() as db:
        lines = [r for r in _lines_rows(db, _lines_served(db, line), line) if not active or _line_active(r)]
        return {**_lines_head(db), "count": len(lines), "lines": lines}


def _lines_head(db) -> dict:
    rz = (db.query(func.max(IngestedFile.s3_key))
          .filter(IngestedFile.s3_key.like("rz://orders/%")).scalar())
    rz_at = (db.query(IngestedFile.ingested_at).filter(IngestedFile.s3_key == rz).scalar()) if rz else None
    # rz_synced_at: when that RZ sync landed (UTC), so the launcher can show a time, not just the day
    return {"rz_synced": rz.split("/")[-1] if rz else None,
            "rz_synced_at": rz_at.isoformat() + "Z" if rz_at else None}


def _line_active(row: dict) -> bool:
    """?active=1: Insertion Orders still to run (live, pending or paused), for the launcher's order list."""
    return (row["order_type"] == "Insertion Order"
            and (row["end_date"] is None or row["end_date"] >= dt.date.today().isoformat())
            and (row["status"] or row["order_status"] or "").startswith(("IO Live", "IO Pending", "IO Paused")))


def _lines_rows(db, served: dict[str, list], line: str | None = None):
    """Every Insertion Order line in the book, for tools that build from RZ data.

    The orders here come from the daily RZ sync, so dates, statuses and new IOs
    are current (the S3 orders exports only land on the 1st). delivered_to_date
    sums every day of delivery on the line (all data sources) through
    delivered_through. Token auth
    (X-Export-Token = EXPORT_TOKEN), not the login: scripts call it.
    """
    def iso(d):
        return d.isoformat() if d else None

    # Columns, not whole rows: the full book as objects was several hundred MB.
    query = (db.query(
        LineItem.external_id, LineItem.name, LineItem.product, LineItem.status, LineItem.start_date,
        LineItem.end_date, LineItem.monthly_impressions, LineItem.client_monthly_budget, LineItem.sold_strategies,
        Order.external_order_id, Order.name.label("order_name"), Order.order_type, Order.status.label("order_status"),
        Order.start_date.label("order_start"), Order.end_date.label("order_end"), Order.buyer,
        Client.buyer.label("client_buyer"), Client.name.label("client"), Client.market)
        .select_from(LineItem)
        .join(Order, LineItem.order_id == Order.id)
        .join(Client, Order.client_id == Client.id)
        .filter(LineItem.external_id == line if line else LineItem.external_id.isnot(None))
        .order_by(LineItem.id))
    for r in query.yield_per(2000):
        end = r.end_date or r.order_end
        total, last, month, week = served.get(r.external_id, (0, None, 0, 0))
        yield {
            "line_item_id": r.external_id,
            "line_item_name": r.name,
            "product": r.product,
            "status": r.status,
            "start_date": iso(r.start_date or r.order_start),
            "end_date": iso(end),
            "monthly_impressions": r.monthly_impressions,
            "client_monthly_budget": r.client_monthly_budget,
            "sold_strategies": r.sold_strategies,
            "order_id": r.external_order_id,
            "order_name": r.order_name,
            "order_type": r.order_type,
            "order_status": r.order_status,
            "order_start_date": iso(r.order_start),
            "order_end_date": iso(r.order_end),
            "buyer": r.buyer or r.client_buyer,
            "client": r.client,
            "market": r.market,
            "delivered_to_date": total,
            "delivered_through": last,
            "delivered_month": month,  # since the 1st of this month
            "delivered_7d": week,  # the 7 days ending 2 days ago (RZ lags a day)
        }


def _adtini_token_ok(body: dict | None = None) -> bool:
    """EXPORT_TOKEN, or the launcher's SA_ALERTS_TOKEN (it already holds that one as PACING_TOKEN)."""
    sent = request.headers.get("X-Export-Token", "") or str((body or {}).get("token") or "")
    tokens = [t for t in (os.getenv("EXPORT_TOKEN", ""), os.getenv("SA_ALERTS_TOKEN", "")) if t]
    return bool(sent) and any(hmac.compare_digest(t, sent) for t in tokens)


def _cors(resp):
    # The poller posts from the adtini tab, a different site, so the browser needs this.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Export-Token"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return resp


@app.route("/api/adtini/orders", methods=["POST", "OPTIONS"])
def adtini_orders_post():
    """The adtini poller's orders: one record, a list, or {"orders": [...]}.

    Upserts on adtini_order. Token in X-Export-Token or the body's "token"
    (EXPORT_TOKEN). Any content type: the poller sends text/plain so the
    browser skips the preflight.
    """
    if request.method == "OPTIONS":
        return _cors(app.make_response(("", 204)))
    try:
        body = json.loads(request.get_data(as_text=True) or "{}")
    except ValueError:
        return _cors(app.make_response(({"error": "bad json"}, 400)))
    if isinstance(body, list):
        body = {"orders": body}
    if not _adtini_token_ok(body):
        return _cors(app.make_response(({"error": "forbidden"}, 403)))
    rows = body.get("orders")
    if rows is None:
        rows = [{k: v for k, v in body.items() if k != "token"}]
    now = dt.datetime.utcnow()
    saved = 0
    with session_scope() as db:
        for r in rows:
            oid = str(r.get("adtini_order") or "").strip()[:64]
            if not oid:
                continue
            row = db.get(AdtiniOrder, oid) or AdtiniOrder(adtini_order=oid, first_seen=now)
            row.partner = (r.get("partner") or "")[:200] or None
            row.legacy_id = str(r.get("legacy_id") or "").strip()[:64] or None
            row.client = (r.get("client") or "")[:300] or None
            row.order_status = (r.get("order_status") or "")[:120] or None
            row.event = (r.get("event") or "")[:40] or None
            # 12/22 Minuteman 345463: a light poller pass sent product_details/order_hydrate empty and wiped the full
            # capture. Keep the last non-empty value of the page-JSON keys when a pass sends them empty.
            if row.payload:
                try:
                    old = json.loads(row.payload)
                except ValueError:
                    old = {}
                for k in _ADTINI_KEEP:
                    if not r.get(k) and old.get(k):
                        r[k] = old[k]
                if old.get("order_overview") and "Zip Code" in str(old.get("overview_text") or "") and "Zip Code" not in str(r.get("overview_text") or ""):
                    r["overview_text"] = old["overview_text"]
            row.payload = json.dumps(r)
            row.updated_at = now
            db.add(row)
            saved += 1
    return _cors(app.make_response(({"ok": True, "saved": saved}, 200)))


_ADTINI_KEEP = ("product_details", "order_hydrate", "order_overview", "creative_details", "flight_creatives", "conversion_urls",
                "products_text", "product_pages_text", "adtini_api")
_ADTINI_SLIM = ("adtini_order", "legacy_id", "event", "partner", "client", "order_status", "start_date", "end_date",
                "main_buyer", "geo", "conversions", "client_website")
_ADTINI_SLIM_PRODUCT = ("product", "status", "product_id", "start", "impressions", "monthly_budget")


# Slim launcher records per order, keyed by the row's updated_at. 12/23 Render
# restarts: ?slim=1 parsed every order's full page JSON (~0.5 MB each) on each
# call, a few calls a minute from the launcher, and the web service climbed
# to its 4 GB limit. Now a payload is parsed once per change.
_ADTINI_SLIM_CACHE: dict[str, tuple] = {}
_ADTINI_SLIM_LOCK = threading.Lock()


def _adtini_rec(row_payload: str | None) -> dict:
    rec = json.loads(row_payload or "{}")
    prods = rec.get("products_json")
    if isinstance(prods, str):
        try:
            prods = json.loads(prods)
        except ValueError:
            prods = []
    rec["products"] = prods or []
    return rec


def _adtini_slim(rec: dict) -> dict:
    # 12/18 launcher out of memory (2 GB): the full payloads parse to ~218 MB there. ?slim=1 sends only
    # the fields its order list reads.
    return {k: rec.get(k) for k in _ADTINI_SLIM if k in rec} | {
        "products": [{k: p.get(k) for k in _ADTINI_SLIM_PRODUCT if k in p}
                     | {"flights": [{k: f.get(k) for k in ("start", "end", "budget") if k in f}
                                    for f in (p.get("flights") or []) if isinstance(f, dict)]}
                     for p in rec["products"] if isinstance(p, dict)]}


def _free_memory() -> None:
    """Hand freed heap back to the OS after a big parse (glibc keeps it otherwise)."""
    import ctypes
    import gc

    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except OSError:
        pass


@app.route("/api/adtini/orders")
def adtini_orders_get():
    """Every adtini order the poller has sent, newest first, for the launcher.

    Token auth (X-Export-Token = EXPORT_TOKEN). products_json comes back parsed
    as "products".
    """
    if not _adtini_token_ok():
        abort(403)
    slim = request.args.get("slim") == "1"
    one = (request.args.get("order") or "").strip()
    out = []
    if slim and not one:
        with session_scope() as db:
            keys = db.query(AdtiniOrder.adtini_order, AdtiniOrder.updated_at, AdtiniOrder.first_seen) \
                .order_by(AdtiniOrder.updated_at.desc()).all()
            with _ADTINI_SLIM_LOCK:
                stale = [k for k, up, _ in keys if (_ADTINI_SLIM_CACHE.get(k) or (None,))[0] != up]
                for k in stale:
                    payload = db.query(AdtiniOrder.payload).filter(AdtiniOrder.adtini_order == k).scalar()
                    up = next(u for kk, u, _ in keys if kk == k)
                    _ADTINI_SLIM_CACHE[k] = (up, _adtini_slim(_adtini_rec(payload)))
                live = {k for k, _, _ in keys}
                for k in list(_ADTINI_SLIM_CACHE):
                    if k not in live:
                        del _ADTINI_SLIM_CACHE[k]
                for k, up, first in keys:
                    rec = dict(_ADTINI_SLIM_CACHE[k][1])
                    rec["updated_at"] = up.isoformat() if up else None
                    rec["first_seen"] = first.isoformat() if first else None
                    out.append(rec)
        if stale:
            _free_memory()
    elif one:
        with session_scope() as db:
            for row in db.query(AdtiniOrder).filter(AdtiniOrder.adtini_order == one):
                rec = _adtini_rec(row.payload)
                if slim:
                    rec = _adtini_slim(rec)
                rec["updated_at"] = row.updated_at.isoformat() if row.updated_at else None
                rec["first_seen"] = row.first_seen.isoformat() if row.first_seen else None
                out.append(rec)
    else:
        return Response(_adtini_full_pieces(), mimetype="application/json")
    last = out[0]["updated_at"] if out else None
    return {"count": len(out), "last_update": last, "orders": out}


def _adtini_full_pieces():
    """Every order with its full page JSON, one order at a time: together they are over 200 MB (12/31)."""
    with session_scope() as db:
        keys = (db.query(AdtiniOrder.adtini_order, AdtiniOrder.updated_at, AdtiniOrder.first_seen)
                .order_by(AdtiniOrder.updated_at.desc()).all())
    last = keys[0][1].isoformat() if keys and keys[0][1] else None
    yield json.dumps({"last_update": last})[:-1] + ', "orders": ['
    count = 0
    for oid, updated, first in keys:
        with session_scope() as db:
            payload = db.query(AdtiniOrder.payload).filter(AdtiniOrder.adtini_order == oid).scalar()
        rec = _adtini_rec(payload)
        rec["updated_at"] = updated.isoformat() if updated else None
        rec["first_seen"] = first.isoformat() if first else None
        yield (", " if count else "") + json.dumps(rec)
        count += 1
    yield f'], "count": {count}}}'
    _free_memory()


@app.route("/api/launcher/activity", methods=["GET", "POST"])
def launcher_activity():
    """The launcher's usage log. POST one event or {"events": [...]}; GET ?days=30 newest first.
    Token auth like /api/lines."""
    if not _adtini_token_ok():
        abort(403)
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        events = body.get("events") or [body]
        with session_scope() as db:
            for e in events:
                if not e.get("action"):
                    continue
                db.add(LauncherActivity(
                    user=(e.get("user") or "")[:120] or None, action=str(e["action"])[:120],
                    lines=(", ".join(map(str, e["lines"])) if isinstance(e.get("lines"), list) else e.get("lines")) or None,
                    status=e.get("status"), detail=(e.get("detail") or None)))
        return {"ok": True}
    days = int(request.args.get("days") or 30)
    since = dt.datetime.utcnow() - dt.timedelta(days=days)
    with session_scope() as db:
        rows = (db.query(LauncherActivity).filter(LauncherActivity.at >= since)
                .order_by(LauncherActivity.at.desc()).limit(5000).all())
        out = [{"at": r.at.isoformat() + "Z", "user": r.user, "action": r.action, "lines": r.lines,
                "status": r.status, "detail": r.detail} for r in rows]
    return {"count": len(out), "events": out}


@app.route("/api/launcher/edits", methods=["GET", "POST", "DELETE"])
def launcher_edits():
    """kiri 12/21 autosave: the launcher's review edits per line. GET ?lines=1,2 -> {line: {data, at, by}};
    POST {line, data, user}; DELETE ?line=1 (Reset to order). Token auth like /api/lines."""
    if not _adtini_token_ok():
        abort(403)
    if request.method == "POST":
        b = request.get_json(silent=True) or {}
        lid = str(b.get("line") or "").strip()[:40]
        if not lid or not isinstance(b.get("data"), dict):
            return {"error": "line and data needed"}, 400
        with session_scope() as db:
            row = db.get(LauncherLineEdits, lid) or LauncherLineEdits(line_item_id=lid)
            row.data = json.dumps(b["data"])
            row.updated_at = dt.datetime.utcnow()
            row.updated_by = (b.get("user") or "")[:120] or None
            db.merge(row)
        return {"ok": True}
    if request.method == "DELETE":
        lid = str(request.args.get("line") or "").strip()
        with session_scope() as db:
            row = db.get(LauncherLineEdits, lid)
            if row:
                db.delete(row)
        return {"ok": True}
    ids = [x.strip() for x in (request.args.get("lines") or "").split(",") if x.strip()][:200]
    out = {}
    with session_scope() as db:
        for r in db.query(LauncherLineEdits).filter(LauncherLineEdits.line_item_id.in_(ids)).all():
            out[r.line_item_id] = {"data": json.loads(r.data), "at": r.updated_at.isoformat() + "Z" if r.updated_at else None,
                                   "by": r.updated_by}
    return out


@app.route("/healthz")
def healthz():
    """Liveness, plus whether the schema is actually current.

    A health check that only proves the process is up would have reported
    green through the outage that made every page 500.
    """
    from sqlalchemy import inspect

    from db import engine

    try:
        tables = set(inspect(engine).get_table_names())
    except Exception as exc:
        return {"ok": False, "database": f"unreachable: {exc}"}, 503

    expected = {t.name for t in Base.metadata.sorted_tables}
    missing = sorted(expected - tables)
    if missing:
        return {
            "ok": False,
            "database": "reachable",
            "missing_tables": missing,
            "hint": "run `alembic upgrade head`",
        }, 503

    try:
        with session_scope() as db:
            db.execute(select(Order).limit(1)).first()
    except Exception as exc:
        # Almost always a column the models have and the database does not.
        return {
            "ok": False,
            "database": "reachable",
            "schema": f"out of date: {exc}",
            "hint": "run `alembic upgrade head`",
        }, 503

    return {"ok": True}


if __name__ == "__main__":
    # Local convenience: bring the schema up before serving, which the deploy
    # does with its own pre-deploy step.
    import subprocess

    subprocess.run(["alembic", "upgrade", "head"], check=False)
    app.run(debug=True, port=5000)
