"""The order page's three views, and the strategy split beneath them.

The split is the only thing that says which targeting to push when a product
is under-pacing: the orders export stops at the product line item and the
delivery feed only says what ran. It lives nowhere else, so it has to be
editable here - including adding targeting bought mid-flight that no export
will ever mention.
"""
from __future__ import annotations

import datetime as dt
import importlib
import os
import subprocess
import sys

import pytest


@pytest.fixture()
def site(tmp_path):
    url = f"sqlite:///{tmp_path}/strategy.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url},
        check=True,
        capture_output=True,
    )
    os.environ["DATABASE_URL"] = url
    os.environ["APP_PASSWORD"] = ""

    import config

    config.get_settings.cache_clear()
    import db as db_module

    importlib.reload(db_module)
    import views
    import app as app_module

    importlib.reload(views)
    importlib.reload(app_module)

    from models import Client, DailyDelivery, LineItem, Order, StrategyTerms

    with db_module.session_scope() as session:
        client = Client(name="Bud's Auto")
        session.add(client)
        session.flush()
        order = Order(
            client_id=client.id,
            external_order_id="44100",
            name="Bud's Auto #44100",
            pacing_type="impression",
            order_type="Insertion Order",
            status="IO Live",
            start_date=dt.date(2026, 8, 1),
            end_date=dt.date(2027, 1, 31),
        )
        session.add(order)
        session.flush()

        meta = LineItem(
            order_id=order.id, external_id="88001", name="Meta",
            product="Meta Display & Video Ads", sort_order=0,
            monthly_impressions=128_000.0, total_impressions=1_536_000.0,
            goal_cpm=2.96,
        )
        # Sold in ad spend, on an order that otherwise paces impressions.
        ppc = LineItem(
            order_id=order.id, external_id="88002", name="PPC",
            product="Pay-Per-Click Ads", sort_order=1,
            pacing_type="click",
            monthly_spend=3_000.0, total_spend=18_000.0,
        )
        session.add_all([meta, ppc])
        session.flush()

        session.add_all([
            StrategyTerms(
                order_id=order.id, line_item_id=meta.id, label="FB - Retargeting",
                match_key="retargeting", monthly_target=10_000.0,
                total_target=120_000.0, rate=4.56, sort_order=0,
            ),
            StrategyTerms(
                order_id=order.id, label="FB - Categories",
                match_key="categories", monthly_target=118_000.0,
                total_target=1_416_000.0, rate=1.35, sort_order=1,
            ),
        ])

        for day in range(1, 21):
            for strategy, name, impressions in (
                ("S-RT", "Meta - Retargeting", 400.0),
                ("S-CT", "Meta - Categories", 3_800.0),
            ):
                session.add(
                    DailyDelivery(
                        date=dt.date(2026, 8, day),
                        data_source="Meta",
                        campaign_id="CMP-1",
                        strategy_id=f"{strategy}-{day}",
                        client_name="Bud's Auto",
                        external_order_id="44100",
                        external_line_item_id="88001",
                        product="Meta Display & Video Ads",
                        strategy_name=name,
                        strategy_type=name.split(" - ")[-1],
                        impressions=impressions,
                        clicks=4.0,
                        conversions=1.0,
                        cost=impressions * 0.003,
                    )
                )
        order_id = order.id

    app_module.app.config["TESTING"] = True
    return app_module, order_id


def test_all_three_tabs_render(site):
    app_module, order_id = site
    client = app_module.app.test_client()
    for tab in ("order", "campaign", "strategy", "nonsense"):
        page = client.get(f"/orders/{order_id}?tab={tab}")
        assert page.status_code == 200, tab


def test_the_strategy_tab_paces_each_targeting_separately(site):
    """The whole point: a product under-pacing does not say which targeting."""
    import db as db_module
    from models import LineItem

    app_module, order_id = site
    with db_module.session_scope() as session:
        meta_id = (
            session.query(LineItem).filter(LineItem.external_id == "88001").one().id
        )
    # Each product's own page carries its split.
    page = app_module.app.test_client().get(
        f"/orders/{order_id}/details/{meta_id}"
    ).get_data(as_text=True)

    # Shown as adtini names them, without the product code the pill carries.
    assert ">Website Retargeting</option>" in page
    assert ">Category Targeting</option>" in page
    # 20 days at 400 and 20 days at 3,800, matched onto the sold split.
    assert "8,000" in page
    assert "76,000" in page


def client_page(app_module, order_id, tab):
    return app_module.app.test_client().get(
        f"/orders/{order_id}?tab={tab}"
    ).get_data(as_text=True)


def test_a_strategy_finds_its_product_from_its_label(site):
    """"FB - Categories" is Meta's categories, not the order's.

    Only one of the two seeded rows carries a line item id; the other has to
    be placed by what its label names, matched against the products actually
    on this order.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        blocks = views.strategy_blocks(session, view)

    meta = next(b for b in blocks if b.code == "M")
    assert sorted(r.label for r in meta.rows) == [
        "FB - Categories", "FB - Retargeting"
    ]
    # The PPC line has no strategies, and must not inherit Meta's.
    ppc = next(b for b in blocks if b.code == "PPC")
    assert ppc.rows == []


def test_a_buyer_can_add_targeting_no_export_mentions(site):
    from models import StrategyTerms

    import db as db_module

    app_module, order_id = site
    client = app_module.app.test_client()

    with db_module.session_scope() as session:
        from models import LineItem

        meta_id = (
            session.query(LineItem).filter(LineItem.external_id == "88001").one().id
        )

    client.post(
        f"/orders/{order_id}/strategies",
        data={"line_item_id": str(meta_id), "label": "Lookalike"},
        follow_redirects=True,
    )

    with db_module.session_scope() as session:
        added = (
            session.query(StrategyTerms)
            .filter(StrategyTerms.added_by_hand.is_(True))
            .one()
        )
        # Prefixed with the product's code, so it reads like the rest and
        # finds its product again on the next page load.
        assert added.label == "M - Lookalike"
        assert added.line_item_id == meta_id


def test_a_strategy_split_can_be_edited_and_removed(site):
    from models import StrategyTerms

    import db as db_module

    app_module, order_id = site
    client = app_module.app.test_client()

    with db_module.session_scope() as session:
        term = (
            session.query(StrategyTerms)
            .filter(StrategyTerms.label == "FB - Retargeting")
            .one()
        )
        term_id = term.id

    client.post(
        f"/orders/{order_id}/strategies/save",
        data={
            f"st-{term_id}-label": "FB - Retargeting",
            f"st-{term_id}-monthly": "12,500",
            f"st-{term_id}-total": "150000",
            f"st-{term_id}-rate": "5.10",
        },
        follow_redirects=True,
    )
    with db_module.session_scope() as session:
        term = session.get(StrategyTerms, term_id)
        assert (term.monthly_target, term.total_target, term.rate) == (
            12_500, 150_000, 5.10
        )

    client.post(
        f"/orders/{order_id}/strategies/{term_id}/delete", follow_redirects=True
    )
    with db_module.session_scope() as session:
        assert session.get(StrategyTerms, term_id) is None


def test_a_product_sold_in_spend_paces_on_spend(site):
    """Products on one order are not all sold the same way.

    A PPC line on a Display order paces against ad spend. Pacing it in
    impressions - which is how the order paces - answers nothing, and adding
    its dollars to the order's impressions would make a number that means
    nothing and looks like it means something.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)

    kinds = {g.pacing_type: g for g in view.groups}
    assert set(kinds) == {"impression", "click"}
    assert kinds["click"].total.total_target == 18_000
    assert kinds["impression"].total.total_target == 1_536_000
    # The order's own total covers its own kind and says what it left out.
    assert view.total.total_target == 1_536_000
    assert view.total.mixed_types == ["click"]


# --- the buying team abbreviates ------------------------------------------
def test_the_targeting_matcher_reads_the_teams_own_shorthand():
    """A third of their sheet rows are abbreviations, and matched nothing.

    "SM - KW", "MC - GF", "FB - R" read by substring against full names like
    "keyword" hit nothing, so a third of every strategy split went unpaired -
    sold rows showing no delivery beside delivery claimed by nothing.

    A single letter cannot be searched for inside a whole label without
    landing in the middle of a word, so the product comes off the front first
    and the shorthand is matched against what is left.
    """
    from sheets import match_key

    assert match_key("SM - KW") == "keyword"
    assert match_key("MC - GF") == "geo-fencing"
    assert match_key("SM - GR") == "geo-retargeting"
    assert match_key("FB - R") == "retargeting"
    assert match_key("SM - B") == "behavioral"
    assert match_key("MC Categories") == "category"
    assert match_key("FB/IG - Categories") == "category"
    assert match_key("SM - CP") == "cross platform"
    assert match_key("D - Beh") == "behavioral"
    # "SM - B2B B" names an audience and a targeting. B2B is the more
    # distinguishing of the two and stays its own key: pairing it with plain
    # behavioral would quietly merge two rows the sheet keeps apart, and an
    # unpaired row is visible where a wrongly paired one is not.
    assert match_key("SM - B2B B") == "b2b"
    assert match_key("SM - B") == "behavioral"


def test_the_full_names_still_win_over_the_shorthand():
    """Longest first, so geo-retargeting is not read as retargeting."""
    from sheets import match_key

    assert match_key("FB - Retargeting") == "retargeting"
    assert match_key("MC - Geo-Retargeting") == "geo-retargeting"
    assert match_key("SM - Behavioral") == "behavioral"
    assert match_key("CTV - Geo-Fencing") == "geo-fencing"


def test_a_product_with_no_targeting_matches_nothing():
    """"Performance Max" names a product, not a way of targeting.

    Guessing one would pair a sold row with delivery it has nothing to do
    with, which is worse than leaving it unpaired and visible.
    """
    from sheets import match_key

    assert match_key("Performance Max") is None
    assert match_key("PPC") is None
    assert match_key("Video") is None
    assert match_key("") is None


# --- what is running, and drafting a split from it -------------------------
def test_the_running_targeting_and_its_share_are_shown(site):
    """What is running needs nobody to type it; the sold split does.

    A product with no split entered used to show an empty card - true, and
    useless. The shares actually running are the obvious first draft of the
    split, and seeing them is most of the work.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        blocks = views.strategy_blocks(session, view)

    meta = next(b for b in blocks if b.code == "M")
    shares = {o.label: round(o.share, 3) for o in meta.observed}
    # 20 days at 3,800 against 20 days at 400. Named the way the buying
    # team writes them, not the way the feed does.
    assert shares == {
        "M - Categories": 0.905, "M - Retargeting": 0.095
    }
    assert meta.observed_total == 84_000
    assert all(o.claimed for o in meta.observed), "both have a sold row"


def test_a_split_can_be_drafted_from_what_is_running(site):
    """Apportion the product's sold figures by the shares in the feed."""
    from models import LineItem, StrategyTerms

    import db as db_module

    app_module, order_id = site
    client = app_module.app.test_client()

    # Clear the seeded split so there is a gap to fill.
    with db_module.session_scope() as session:
        for term in session.query(StrategyTerms).all():
            session.delete(term)
        meta_id = (
            session.query(LineItem).filter(LineItem.external_id == "88001").one().id
        )

    client.post(
        f"/orders/{order_id}/strategies/seed",
        data={"line_item_id": str(meta_id)},
        follow_redirects=True,
    )

    with db_module.session_scope() as session:
        drafted = {
            t.label: (t.monthly_target, t.total_target)
            for t in session.query(StrategyTerms).all()
        }

    # The product sold 128,000 a month and 1,536,000 in total.
    assert len(drafted) == 2
    monthly = sum(v[0] for v in drafted.values())
    total = sum(v[1] for v in drafted.values())
    assert round(monthly) == 128_000
    assert round(total) == 1_536_000


def test_drafting_never_overwrites_a_row_a_buyer_entered(site):
    """It fills gaps. Someone's typed numbers are not a gap."""
    from models import LineItem, StrategyTerms

    import db as db_module

    app_module, order_id = site
    client = app_module.app.test_client()

    with db_module.session_scope() as session:
        meta_id = (
            session.query(LineItem).filter(LineItem.external_id == "88001").one().id
        )
        before = {
            t.label: t.monthly_target for t in session.query(StrategyTerms).all()
        }

    client.post(
        f"/orders/{order_id}/strategies/seed",
        data={"line_item_id": str(meta_id)},
        follow_redirects=True,
    )

    with db_module.session_scope() as session:
        after = {
            t.label: t.monthly_target for t in session.query(StrategyTerms).all()
        }
    # The seeded rows are named differently from the feed's, so drafting adds
    # the feed's - but it must not have touched what was already there.
    for label, monthly in before.items():
        assert after[label] == monthly


def test_each_product_is_charted_in_its_own_unit(site):
    """Impressions for a product sold in impressions, spend for one in spend.

    They cannot share an axis: a Display line running 40,000 a day beside a
    PPC line spending $90 would flatten one against the other and say
    nothing about either.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        charts = views.product_charts(views.order_view(session, order_id))

    units = {c["label"]: c["unit"] for c in charts}
    assert units["Impressions"] == "Impressions per day"
    assert [s["label"] for s in charts[0]["series"]] == ["Meta"]


def test_a_spend_product_reports_its_strategies_in_spend(site):
    """Asking a Pay-Per-Click line for impressions reports nothing ran.

    Its strategies were measured in the order's unit rather than their own,
    so every one of them read as zero on a product that was spending fine.
    """
    import datetime as dt

    from models import DailyDelivery

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        for day in range(1, 11):
            session.add(
                DailyDelivery(
                    date=dt.date(2026, 8, day),
                    data_source="Google Ads Search",
                    campaign_id="PPC-1",
                    strategy_id=f"SRCH-{day}",
                    client_name="Bud's Auto",
                    external_order_id="44100",
                    external_line_item_id="88002",
                    product="Pay-Per-Click Ads",
                    strategy_name="Search",
                    impressions=0.0,
                    clicks=30.0,
                    cost=55.0,
                )
            )

    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        blocks = views.strategy_blocks(session, view)

    ppc = next(b for b in blocks if b.code == "PPC")
    assert ppc.observed_total == 550.0, "10 days at $55, not zero impressions"


# --- one page, with drawers ------------------------------------------------
def test_everything_is_on_one_page(site):
    """The three tabs were one question split across three page loads.

    A buyer checking an order wanted all of it: what was sold, what is
    reading, what each targeting is doing.
    """
    app_module, order_id = site
    body = app_module.app.test_client().get(f"/orders/{order_id}").get_data(
        as_text=True
    )

    for marker in (
        "Campaign Elements",          # what was sold
        "Products",
        "Campaign links",               # which DSP campaign feeds which line
    ):
        assert marker in body, marker
    assert 'class="tabs"' not in body, "the tab bar is gone"


def test_an_old_tab_link_still_opens_the_page(site):
    """Links to the tabs are out there and must not 404 or blow up."""
    app_module, order_id = site
    client = app_module.app.test_client()
    for tab in ("order", "product", "strategy", "campaign", "nonsense"):
        assert client.get(f"/orders/{order_id}?tab={tab}").status_code == 200, tab


def test_the_page_is_well_formed(site):
    """The drawers were spliced into a page that was already nested deep.

    A stray closing tag reparents half the page in a browser and nothing
    server-side notices.
    """
    from html.parser import HTMLParser

    app_module, order_id = site
    body = app_module.app.test_client().get(f"/orders/{order_id}").get_data(
        as_text=True
    )

    void = {"input", "br", "hr", "img", "meta", "link", "i"}

    class Check(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack: list[str] = []
            self.bad: list[tuple[str, str]] = []

        def handle_starttag(self, tag, attrs):
            if tag not in void:
                self.stack.append(tag)

        def handle_endtag(self, tag):
            if tag in void:
                return
            if tag in self.stack:
                while self.stack and self.stack[-1] != tag:
                    self.bad.append(("unclosed", self.stack.pop()))
                self.stack.pop()
            else:
                self.bad.append(("stray close", tag))

    check = Check()
    check.feed(body)
    assert check.bad == []
    assert check.stack == []


# --- drafting across the whole book ----------------------------------------
def test_drafting_fills_every_live_order_that_has_no_split(site):
    """Doing this by hand across a thousand orders is not work that finishes."""
    from models import StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        for term in session.query(StrategyTerms).all():
            session.delete(term)

    with db_module.session_scope() as session:
        result = views.draft_missing_splits(session)

    assert result.orders_seen == 1
    assert result.orders_drafted == 1
    assert result.strategies_added == 2

    with db_module.session_scope() as session:
        drafted = session.query(StrategyTerms).all()
        assert {t.source for t in drafted} == {"drafted from delivery"}
        assert all(t.line_item_id is not None for t in drafted)


def test_drafting_skips_an_order_that_already_has_a_split(site):
    """It fills gaps. A split already entered is not a gap."""
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        result = views.draft_missing_splits(session)

    assert result.orders_seen == 0
    assert result.strategies_added == 0


def test_drafting_is_safe_to_run_twice(site):
    """Someone will press it twice. The second press must change nothing."""
    from models import StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        for term in session.query(StrategyTerms).all():
            session.delete(term)

    with db_module.session_scope() as session:
        views.draft_missing_splits(session)
    with db_module.session_scope() as session:
        again = views.draft_missing_splits(session)

    assert again.strategies_added == 0
    with db_module.session_scope() as session:
        assert session.query(StrategyTerms).count() == 2


def test_two_products_on_one_order_can_run_the_same_targeting(site):
    """Two Mobile Conquesting lines both running behavioral is two rows.

    The label was unique per order, so the second one could not be written
    at all - drafting across the book died on a unique violation partway
    through. A strategy belongs to a product, so that is the grain.
    """
    import datetime as dt

    from models import DailyDelivery, LineItem, Order, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        for term in session.query(StrategyTerms).all():
            session.delete(term)
        order = session.get(Order, order_id)
        # A second line item of the same product as the first.
        twin = LineItem(
            order_id=order.id, external_id="88003", name="Meta 2",
            product="Meta Display & Video Ads", sort_order=2,
            monthly_impressions=40_000.0, total_impressions=480_000.0,
            goal_cpm=2.96,
        )
        session.add(twin)
        session.flush()
        for day in range(1, 11):
            session.add(
                DailyDelivery(
                    date=dt.date(2026, 8, day),
                    data_source="Meta",
                    campaign_id="CMP-2",
                    strategy_id=f"TWIN-{day}",
                    client_name="Bud's Auto",
                    external_order_id="44100",
                    external_line_item_id="88003",
                    product="Meta Display & Video Ads",
                    strategy_name="Meta - Categories",
                    strategy_type="Categories",
                    impressions=900.0,
                )
            )

    with db_module.session_scope() as session:
        views.draft_missing_splits(session)

    with db_module.session_scope() as session:
        rows = session.query(StrategyTerms).all()
        by_label = {}
        for row in rows:
            by_label.setdefault(row.label, []).append(row.line_item_id)

    # The same targeting, on two products, is two rows on one order.
    assert len(by_label["M - Categories"]) == 2
    assert len(set(by_label["M - Categories"])) == 2


def test_a_strategy_is_named_the_way_the_buying_team_writes_it():
    """The feed's names are unreadable and do not line up with their sheets.

    "FB - Home Improvement Center/Interior Design Facebook Premium" is what
    the feed calls it: a category audience on Meta's Premium placement.
    Shown the feed's way the strategy tab could not be checked against their
    own numbers at all.
    """
    import sheets
    import views

    def label(product, name):
        key = sheets.match_key(name) or name.lower()
        return views.strategy_label(product, key, name)

    meta = "Meta Display & Video Ads"
    assert label(meta, "FB - Retargeting Facebook Premium") == "M - Retargeting"
    assert label(
        meta, "FB - Home Improvement Center/Interior Design Facebook Premium"
    ) == "M - Categories"
    assert label("Display Ads", "D - Behavioral") == "D - Behavioral"

    # An audience list with no targeting word in it is category targeting.
    # "M - Air Conditioning & Heating Mobile" is Mobile Conquesting's
    # category targeting, and Mobile Conquesting has no AI targeting to
    # confuse it with - though "ai" inside "Air" said otherwise until the
    # match was made to respect word boundaries.
    mobile = "Mobile Conquesting Display & Video Ads"
    assert label(mobile, "M - Air Conditioning & Heating Mobile") == "MC - Categories"
    assert label(meta, "Some New Audience") == "M - Categories"

    # Not on a product bought against search terms rather than an audience:
    # calling one of those a category would be wrong, not merely vague.
    assert label("Pay-Per-Click Ads", "Some New Thing") == "Some New Thing"


def test_performance_max_reports_one_combined_strategy():
    """PMax runs search themes, categories and retargeting out of one
    campaign and reports no split. Breaking the feed's rows out by name
    invented a Retargeting line nobody bought."""
    import views

    def label(product, feed_name):
        key = __import__("sheets").match_key(feed_name) or feed_name.lower()
        return views.strategy_label(product, key, feed_name)

    combined = "Search Theme/Category/Retargeting"
    for feed_name in (
        "Google Ads Combined order:", "PMax - Retargeting", "Some New Thing",
    ):
        assert label("Performance Max Ads", feed_name) == combined


def test_every_performance_max_row_rolls_into_that_one_strategy():
    """Not just the label - the rows have to merge, or the same combined
    name appears three times with the delivery split between them."""
    import views

    def series(name, total):
        return views.StrategySeries(
            line_item_id=1, label=name, product="Performance Max Ads",
            by_date={dt.date(2026, 8, 1): total}, total=total,
            impressions=0.0, clicks=0.0, cost=total, conversions=0.0,
        )

    grouped = views.group_by_targeting("Performance Max Ads", [
        series("PMax - Retargeting", 100.0),
        series("Google Ads Combined order:", 50.0),
    ])
    assert len(grouped) == 1
    key, label_text, merged, raw = grouped[0]
    assert label_text == "Search Theme/Category/Retargeting"
    assert merged.total == 150.0
    assert merged.by_date[dt.date(2026, 8, 1)] == 150.0
    assert raw == ["Google Ads Combined order:", "PMax - Retargeting"]


def test_the_breakout_costs_each_strategy_at_the_products_rate(site):
    """Performance and cost per strategy, with nothing entered by hand.

    This is the part that matters - the sold split is optional and most
    orders will never have one.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        blocks = views.strategy_blocks(session, view)

    meta = next(b for b in blocks if b.code == "M")
    assert meta.rate == 2.96

    categories = next(o for o in meta.observed if o.label == "M - Categories")
    # 20 days at 3,800 impressions, bought at a $2.96 CPM.
    assert categories.delivered == 76_000
    assert categories.days == 20
    assert categories.per_day == 3_800
    assert round(categories.spend, 2) == round(76_000 * 2.96 / 1000, 2)
    assert round(meta.observed_spend, 2) == round(84_000 * 2.96 / 1000, 2)


def test_the_products_overall_goal_is_the_line_items_own(site):
    """Not a sum over its strategies.

    A sold split is optional and most products will never have one, so
    summing an empty split said every product had a goal of zero.
    """
    from models import StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        for term in session.query(StrategyTerms).all():
            session.delete(term)

    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        meta = next(b for b in views.strategy_blocks(session, view) if b.code == "M")

    assert meta.rows == [], "no sold split"
    assert meta.total.total_target == 1_536_000, "the product's own goal"
    assert meta.total.to_date == 84_000


def test_the_breakout_keeps_the_performance_metrics(site):
    """Clicks, CTR and conversions, per strategy, in the same query.

    A second query for each thing the table wants to say is how a page gets
    slow one column at a time.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        meta = next(b for b in views.strategy_blocks(session, view) if b.code == "M")

    categories = next(o for o in meta.observed if o.label == "M - Categories")
    # 20 days at 3,800 impressions and 4 clicks.
    assert categories.impressions == 76_000
    assert categories.clicks == 80
    assert round(categories.ctr, 6) == round(80 / 76_000, 6)
    assert meta.observed_clicks == 160
    assert meta.observed_ctr == 160 / 84_000


def test_drafting_names_rows_the_way_the_breakout_does(site):
    """They used to disagree, so a drafted row matched nothing on the page.

    The breakout rolled delivery up by targeting and named it "M -
    Retargeting"; the drafting used the feed's own name. The rows appeared
    beside each other claiming the same delivery under two names.
    """
    from models import StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        for term in session.query(StrategyTerms).all():
            session.delete(term)

    with db_module.session_scope() as session:
        views.draft_missing_splits(session)

    with db_module.session_scope() as session:
        drafted = {t.label for t in session.query(StrategyTerms).all()}
        view = views.order_view(session, order_id)
        meta = next(b for b in views.strategy_blocks(session, view) if b.code == "M")
        shown = {o.label for o in meta.observed}

    assert drafted == shown
    assert all(o.claimed for o in meta.observed)


# --- the orders export says what was bought --------------------------------
def test_the_sold_strategies_come_from_the_orders_export():
    """The export carries a strategy column per product, and none was read.

    "Meta Strategy", "Display Strategy", "OTT + Video Strategy" - the only
    place the strategies the client actually bought exist. They sat in the
    unmapped list while the breakout inferred everything from delivery.
    """
    import io

    import pandas as pd

    from ingest.orders import normalize

    head = (
        "client,orders_id,product,id,orders_status,status,orders_start_date,"
        "end_date,monthly_campaign_impressions,total_campaign_impressions,"
        "months_running,Meta Strategy,Display Strategy,OTT Strategy,"
        "campaign_manager,order_type"
    )

    def row(product, line_item):
        return ",".join([
            "Bud's Auto", "44100", product, line_item, "Approved", "Approved",
            "2026-08-01 21:00:00", "2027-01-31 21:00:00", "100000",
            "0.999999999999", "6",
            "Retargeting; Categories", "Behavioral", "Geo-Fencing",
            "N A (n@x.com)", "Insertion Order",
        ])

    frame = normalize(pd.read_csv(io.StringIO("\n".join([
        head,
        row("Meta Display & Video Ads", "1"),
        row("Display Ads", "2"),
        row("Connected TV Ads", "3"),
    ])), dtype=str))

    sold = dict(zip(frame.rows["product"], frame.rows["sold_strategies"]))
    # Each product takes its own column, not the first one in the file.
    assert sold["Meta Display & Video Ads"] == "Retargeting; Categories"
    assert sold["Display Ads"] == "Behavioral"
    assert sold["Connected TV Ads"] == "Geo-Fencing"
    # And they stop being reported as columns nobody understood.
    assert "Meta Strategy" not in frame.unmapped


def test_a_sold_strategy_list_is_split_however_it_was_typed():
    from models import LineItem
    from views import sold_strategy_names

    def names(raw):
        return sold_strategy_names(LineItem(name="x", sold_strategies=raw))

    assert names("Retargeting; Categories") == ["Retargeting", "Categories"]
    assert names("Behavioral, AI, Keyword") == ["Behavioral", "AI", "Keyword"]
    assert names("Geo-Fencing / Geo-Retargeting") == [
        "Geo-Fencing", "Geo-Retargeting"
    ]
    assert names("") == []
    assert names(None) == []


def test_what_was_bought_is_paired_with_what_is_running(site):
    """Bought and not running is as worth seeing as running and not bought."""
    from models import LineItem

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter(LineItem.external_id == "88001").one()
        item.sold_strategies = "Retargeting; Categories; Keyword"

    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        meta = next(b for b in views.strategy_blocks(session, view) if b.code == "M")

    assert meta.sold_names == ["Retargeting", "Categories", "Keyword"]
    assert {o.label: o.sold for o in meta.observed} == {
        "M - Categories": True, "M - Retargeting": True
    }
    # Bought, but nothing has run under it.
    assert meta.not_running == ["Keyword"]


# --- two ways to be sold, not three ----------------------------------------
def test_ad_spend_does_not_turn_performance_max_into_platform_spend():
    """The picker offers two; the engine works in three.

    Performance Max paces the client's budget against the client's cost.
    Choosing "Ad spend" on one must leave that alone - mapped to plain click
    pacing it would drop the client-cost gross and read permanently under.
    """
    from app import PACING_CHOICES, _chosen_pacing_type

    assert [value for value, _ in PACING_CHOICES] == ["impression", "click"]
    assert _chosen_pacing_type("click", "event") == "event"
    assert _chosen_pacing_type("click", "click") == "click"
    assert _chosen_pacing_type("click", None) == "click"
    assert _chosen_pacing_type("impression", "event") == "impression"


def test_a_status_that_has_not_launched_but_has_delivered_is_called_out(site):
    """Both cannot be true, and which one is wrong changes everything.

    Either the status is stale in the export, or this delivery is being read
    onto the wrong order - in which case every figure on the page is wrong.
    """
    from models import Order

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        session.get(Order, order_id).status = "IO Pending Launch"

    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        assert view.status_contradicts_delivery

    body = app_module.app.test_client().get(f"/orders/{order_id}").get_data(
        as_text=True
    )
    assert "has delivered" in body

    with db_module.session_scope() as session:
        session.get(Order, order_id).status = "IO Live"
    with db_module.session_scope() as session:
        assert not views.order_view(session, order_id).status_contradicts_delivery


# --- serve per month, and performance over time ----------------------------
def test_serve_is_totalled_per_month(site):
    """A month is how the buying team thinks about pacing.

    The sold figures are monthly and the conversations are monthly, and
    reading that off a grid of fifty columns is work nobody should have to
    do.
    """
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        view = views.order_view(session, order_id)
        months = views.month_serve(view)

    assert [m.label for m in months] == ["Aug 2026"]
    # 20 days at 3,800 plus 20 at 400, on the Meta line.
    assert months[0].served == 84_000
    # The order's own metric, and only the lines read in it. The PPC line is
    # sold in dollars: adding its $3,000 into an impressions goal made a
    # number that meant nothing and looked like it meant something.
    assert months[0].goal == view.rows[0].monthly_target
    assert months[0].spend_goal == view.rows[1].monthly_target
    assert months[0].has_spend is True


def test_a_spend_line_is_counted_in_dollars_not_impressions(site):
    """Both figures on one tile, each in its own units."""
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        months = views.month_serve(views.order_view(session, order_id))

    # The Meta line's impressions. Nothing under the PPC line delivered.
    assert months[0].served == 84_000
    assert months[0].spent == 0.0
    assert months[0].is_money is False


def test_an_order_with_no_spend_line_shows_no_spend_figure(site):
    import db as db_module
    import views
    from models import LineItem

    app_module, order_id = site
    with db_module.session_scope() as session:
        session.query(LineItem).filter_by(external_id="88002").delete()
    with db_module.session_scope() as session:
        months = views.month_serve(views.order_view(session, order_id))

    assert months[0].has_spend is False


def test_the_performance_chart_draws_every_metric_on_one_frame(site):
    """One frame, no picker. A CTR that climbs while conversions fall is the
    thing worth seeing, and it is invisible when each sits behind a button."""
    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        chart = views.performance_chart(views.order_view(session, order_id))

    assert "sets" not in chart, "no switching - every series is drawn at once"
    assert len(chart["dates"]) == 20

    by_label = {s["label"]: s for s in chart["series"]}
    assert set(by_label) == {"Clicks", "Conversions", "CTR"}

    # Counts and a ratio cannot share a scale: on one axis CTR lies flat
    # along the floor. Clicks and conversions left, CTR right.
    assert by_label["Clicks"]["axis"] == "left"
    assert by_label["Conversions"]["axis"] == "left"
    assert by_label["CTR"]["axis"] == "right"

    # And the chart is told CTR is a ratio, so it is not drawn as dollars.
    assert by_label["CTR"]["format"] == "percent"
    assert chart["metric"] == "count"

    # The order as a whole, not per strategy: both Meta strategies summed.
    assert by_label["Clicks"]["values"][0] == 8.0

    impressions = chart["dates"] and by_label["CTR"]["values"][0]
    assert 0 < impressions < 1, "CTR is a fraction, not a percentage figure"


def test_visits_are_not_offered_because_the_feed_has_none(site):
    """The delivery feed carries impressions, clicks, conversions,
    viewthroughs and click conversions. There is no visit in it, and a chart
    of zeroes would read as a product that gets none."""
    import views

    assert "visits" not in {key for key, _, _ in views.PERFORMANCE_METRICS}


def test_two_lines_with_the_same_targeting_stay_separate_rows():
    import views

    def series(name, total):
        return views.StrategySeries(
            line_item_id=1, label=name, product="Search Ads",
            by_date={dt.date(2026, 8, 1): total}, total=total,
            impressions=total, clicks=0.0, cost=0.0, conversions=0.0,
        )

    grouped = views.group_by_targeting("Search Ads", [
        series("SM - Keyword - Roofing", 100.0),
        series("SM - Keyword - Siding", 50.0),
        series("SM - Keyword - Roofing", 25.0),
    ])
    assert sorted(k for k, *_ in grouped) == ["keyword", "keyword#2"]
    totals = {k: s.total for k, _, s, _ in grouped}
    assert totals == {"keyword": 125.0, "keyword#2": 50.0}


def test_same_strategy_type_under_two_names_is_two_rows():
    """The feed labels both "SM - Keyword" from the strategy type; the
    strategy names are what tell the markets apart."""
    import views

    def series(name, total):
        return views.StrategySeries(
            line_item_id=1, label="SM - Keyword", product="Social Mirror Ads",
            by_date={dt.date(2026, 8, 1): total}, total=total,
            impressions=total, clicks=0.0, cost=0.0, conversions=0.0,
            names={name} if name else set(),
        )

    grouped = views.group_by_targeting("Social Mirror Ads", [
        series("Lava - Nampa + Utah Keyword Search", 100.0),
        series("Lava - Twin Falls Keyword Search", 50.0),
        series(None, 5.0),
    ])
    totals = {k: s.total for k, _, s, _ in grouped}
    assert totals == {"keyword": 105.0, "keyword#2": 50.0}


def test_a_line_keeps_its_number_when_another_overtakes_it():
    import views

    def series(name, start, total):
        return views.StrategySeries(
            line_item_id=1, label="SM - Keyword", product="Social Mirror Ads",
            by_date={start: total}, total=total,
            impressions=total, clicks=0.0, cost=0.0, conversions=0.0, names={name},
        )

    grouped = views.group_by_targeting("Social Mirror Ads", [
        series("Twin Falls Keyword", dt.date(2026, 9, 1), 900.0),
        series("Nampa Keyword", dt.date(2026, 8, 1), 100.0),
    ])
    keys = {next(iter(s.names)): k for k, _, s, _ in grouped}
    assert keys == {"Nampa Keyword": "keyword", "Twin Falls Keyword": "keyword#2"}


def test_a_second_line_of_a_split_targeting_gets_its_own_row(site):
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        for term in session.query(StrategyTerms).filter_by(order_id=order_id):
            term.line_item_id = item.id
        session.flush()
        before = session.query(StrategyTerms).filter_by(line_item_id=item.id).count()
        for name in ("Meta - Nampa Categories", "Meta - Twin Falls Categories"):
            for day in range(1, 6):
                session.add(DailyDelivery(
                    date=dt.date(2026, 8, day), data_source="Meta",
                    campaign_id="CMP-1", strategy_id=f"{name}-{day}",
                    client_name="Bud's Auto", external_order_id="44100",
                    external_line_item_id="88001",
                    product="Meta Display & Video Ads",
                    strategy_name=name, strategy_type="Categories",
                    impressions=500.0,
                ))

    with db_module.session_scope() as session:
        added = views.add_extra_lines(session, as_of=dt.date(2026, 8, 10))
    with db_module.session_scope() as session:
        added_again = views.add_extra_lines(session, as_of=dt.date(2026, 8, 10))
        labels = [t.label for t in session.query(StrategyTerms).filter_by(line_item_id=item.id)]

    assert added == 2 and added_again == 0
    assert len(labels) == before + 2
    assert {"FB - Categories 2", "FB - Categories 3"} <= set(labels)


def test_a_second_line_linked_by_hand_before_the_split_gets_its_own_row(site):
    """Linked onto the first Keyword row back when it had nowhere else to go,
    the second line stayed merged into it."""
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        for term in session.query(StrategyTerms).filter_by(order_id=order_id):
            term.line_item_id = item.id
            if views.term_keys(term)[0] == "category":
                term.linked_keys = "category#2"
        session.flush()
        for name in ("Meta - Nampa Categories", "Meta - Twin Falls Categories"):
            for day in range(1, 6):
                session.add(DailyDelivery(
                    date=dt.date(2026, 8, day), data_source="Meta",
                    campaign_id="CMP-1", strategy_id=f"{name}-{day}",
                    client_name="Bud's Auto", external_order_id="44100",
                    external_line_item_id="88001",
                    product="Meta Display & Video Ads",
                    strategy_name=name, strategy_type="Categories",
                    impressions=500.0,
                ))

    with db_module.session_scope() as session:
        added = views.add_extra_lines(session, as_of=dt.date(2026, 8, 10))
    with db_module.session_scope() as session:
        linked = [t.linked_keys for t in session.query(StrategyTerms)
                  .filter_by(line_item_id=item.id) if t.linked_keys]

    assert added == 2
    assert linked == []


def test_an_audience_list_with_no_targeting_word_is_category():
    import views

    s = views.StrategySeries(
        line_item_id=1, label="MC - F25+/HHI $100K+/Beauty/Plastic Surgery",
        product="Mobile Conquesting Display & Video Ads",
        by_date={dt.date(2026, 8, 1): 10.0}, total=10.0,
        impressions=10.0, clicks=0.0, cost=0.0, conversions=0.0,
    )
    (key, label, _, _), = views.group_by_targeting(
        "Mobile Conquesting Display & Video Ads", [s])
    assert (key, label) == ("category", "MC - Categories")


def test_a_lone_blank_row_takes_its_products_goals(site):
    from models import LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        ppc = session.query(LineItem).filter_by(external_id="88002").one()
        session.add(StrategyTerms(
            order_id=order_id, line_item_id=ppc.id, label="PPC - Keyword",
            match_key="keyword", sort_order=5,
        ))
    with db_module.session_scope() as session:
        assert views.fill_lone_rows(session) == 1
    with db_module.session_scope() as session:
        term = session.query(StrategyTerms).filter_by(label="PPC - Keyword").one()
        assert (term.monthly_target, term.total_target) == (3_000.0, 18_000.0)


def test_cross_platform_is_not_a_mobile_conquesting_strategy():
    import views
    from models import LineItem

    item = LineItem(product="Mobile Conquesting Display & Video Ads",
                    sold_strategies="Geo-Fencing, Cross Platform, Retargeting")
    assert views.sold_strategy_names(item) == ["Geo-Fencing", "Retargeting"]
    item.product = "Meta Display & Video Ads"
    assert "Cross Platform" in views.sold_strategy_names(item)


def test_an_unsold_line_can_be_linked_to_a_strategy_with_no_row_yet(site):
    from models import LineItem, StrategyTerms

    import db as db_module

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        item_id = item.id

    app_module.app.test_client().post(
        f"/orders/{order_id}/details/{item_id}/link",
        data={"key": "retargeting", "term": "new:FB - Retargeting"},
    )
    with db_module.session_scope() as session:
        term = session.query(StrategyTerms).filter_by(
            line_item_id=item_id, label="FB - Retargeting").one()
        assert term.linked_keys == "retargeting"


def test_the_same_strategy_on_two_dsps_is_one_line():
    """An AdLib line and its StackAdapt move, named the same (the AdLib name
    may still carry the line item id): one row."""
    import views

    def s(source, campaign, first, name, label):
        return views.StrategySeries(
            line_item_id=1, label=label, product="Native Video Ads",
            by_date={dt.date(2026, 10, first): 10.0}, total=10.0,
            names={name}, campaigns={(source, campaign)},
        )

    grouped = views.group_by_targeting("Native Video Ads", [
        s("StackAdapt", "519721", 13, "NRF - Retail Industry Content Native Video", "NV - Video"),
        s("Adlib Database", "3972", 1,
          "NRF - Retail Industry Content Native Video - 139578", "NV - Behavioral"),
        s("StackAdapt", "519721", 13, "NRF - Retargeting Lookalike Native Video", "NV - Video"),
        s("Adlib Database", "3972", 1,
          "NRF - Retargeting Lookalike Native Video - 139578", "NV - Retargeting Lookalike"),
    ])
    keys = {key: series.campaigns for key, _, series, _ in grouped}
    both = {("StackAdapt", "519721"), ("Adlib Database", "3972")}
    assert keys == {"content": both, "lookalike": both}


def test_one_dsp_under_two_campaign_ids_is_one_line():
    """A Meta campaign rebuilt under a new id stays the row it was."""
    import views

    def s(campaign, first):
        return views.StrategySeries(
            line_item_id=1, label="Categories", product="Meta Display & Video Ads",
            by_date={dt.date(2026, 10, first): 10.0}, total=10.0,
            names={"Chalfant - Facebook/Instagram Premium"},
            campaigns={("Facebook & Instagram Targeting", campaign)},
        )

    grouped = views.group_by_targeting(
        "Meta Display & Video Ads", [s("111", 1), s("222", 13)])
    assert len(grouped) == 1


def test_a_row_left_by_a_misread_targeting_moves_to_the_free_line(site):
    """AdLib typed an AI line "Behavioral", so the draft gave it a second
    Behavioral row. Read by name it is AI, and the empty row follows it."""
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        session.query(StrategyTerms).filter_by(order_id=order_id).delete()
        session.query(DailyDelivery).filter_by(external_line_item_id="88001").delete()
        session.add(StrategyTerms(order_id=order_id, line_item_id=item.id,
                                  label="FB - Categories", sort_order=0,
                                  monthly_target=1000.0))
        session.add(StrategyTerms(order_id=order_id, line_item_id=item.id,
                                  label="FB - Categories 2", sort_order=1))
        for name in ("Meta - Nampa Categories", "Meta - Retargeting"):
            for day in range(1, 6):
                session.add(DailyDelivery(
                    date=dt.date(2026, 8, day), data_source="Meta",
                    campaign_id="CMP-1", strategy_id=f"{name}-{day}",
                    client_name="Bud's Auto", external_order_id="44100",
                    external_line_item_id="88001",
                    product="Meta Display & Video Ads",
                    strategy_name=name, strategy_type="Categories",
                    impressions=500.0,
                ))
        item_id = item.id

    with db_module.session_scope() as session:
        moved = views.retarget_orphan_rows(session, as_of=dt.date(2026, 8, 10))
    with db_module.session_scope() as session:
        moved_again = views.retarget_orphan_rows(session, as_of=dt.date(2026, 8, 10))
        labels = [t.label for t in session.query(StrategyTerms)
                  .filter_by(line_item_id=item_id).order_by(StrategyTerms.sort_order)]

    assert moved == 1 and moved_again == 0
    assert labels[0] == "FB - Categories"
    assert "Retargeting" in labels[1]


def test_b2b_and_premium_give_way_to_the_targeting_they_ride_with():
    from sheets import match_key

    assert match_key("Keystone Payroll - AI B2B Display") == "ai"
    assert match_key("Keystone Payroll - Behavioral B2B Display") == "behavioral"
    assert match_key("X - AI Facebook Premium") == "ai"
    assert match_key("SM - B2B B") == "b2b"
    assert match_key("B2B") == "b2b"
    assert match_key("Premium") == "category"


def test_two_left_rows_and_one_free_line_moves_the_first(site):
    """Keystone: two empty Behavioral rows and an unclaimed Retargeting line.
    The first takes Retargeting; the other, with no goals, is removed."""
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        session.query(StrategyTerms).filter_by(order_id=order_id).delete()
        session.query(DailyDelivery).filter_by(external_line_item_id="88001").delete()
        for n, label in enumerate(("FB - Categories", "FB - Categories 2",
                                   "B2B FB - Categories")):
            session.add(StrategyTerms(order_id=order_id, line_item_id=item.id,
                                      label=label, sort_order=n,
                                      monthly_target=1000.0 if n == 0 else None))
        for name in ("Meta - Nampa Categories", "Meta - Retargeting"):
            for day in range(1, 6):
                session.add(DailyDelivery(
                    date=dt.date(2026, 8, day), data_source="Meta",
                    campaign_id="CMP-1", strategy_id=f"{name}-{day}",
                    client_name="Bud's Auto", external_order_id="44100",
                    external_line_item_id="88001",
                    product="Meta Display & Video Ads",
                    strategy_name=name, strategy_type="Categories",
                    impressions=500.0,
                ))
        item_id = item.id

    with db_module.session_scope() as session:
        moved = views.retarget_orphan_rows(session, as_of=dt.date(2026, 8, 10))
    with db_module.session_scope() as session:
        labels = [t.label for t in session.query(StrategyTerms)
                  .filter_by(line_item_id=item_id).order_by(StrategyTerms.sort_order)]

    assert moved == 2
    assert "Retargeting" in labels[1]
    assert len(labels) == 2


def test_ctv_and_video_rows_take_their_own_half():
    """King Barr CTV + Video: Behavioral runs on both halves; each row
    takes the delivery of its own half."""
    import views
    from models import StrategyTerms

    def s(name, product, first):
        return views.StrategySeries(
            line_item_id=1, label=name, product=product,
            by_date={dt.date(2026, 11, first): 10.0}, total=10.0, names={name},
        )

    grouped = views.group_by_targeting("CTV + Video", [
        s("King Barr - Behavioral CTV", "CTV", 1),
        s("King Barr - Behavioral Video", "Video", 2),
    ])
    ran = {k: series for k, _, series, _ in grouped}
    taken: set[str] = set()
    got = {}
    for label in ("V - Behavioral", "CTV - Behavioral"):
        series, keys = views.claim(StrategyTerms(label=label), ran, taken)
        taken.update(keys)
        got[label] = series.product
    assert got == {"V - Behavioral": "Video", "CTV - Behavioral": "CTV"}


def test_an_empty_repeat_row_with_nothing_to_take_is_removed(site):
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        session.query(StrategyTerms).filter_by(order_id=order_id).delete()
        session.query(DailyDelivery).filter_by(external_line_item_id="88001").delete()
        session.add(StrategyTerms(order_id=order_id, line_item_id=item.id,
                                  label="FB - Categories", sort_order=0,
                                  monthly_target=1000.0))
        session.add(StrategyTerms(order_id=order_id, line_item_id=item.id,
                                  label="FB - Categories 2", sort_order=1))
        session.add(StrategyTerms(order_id=order_id, line_item_id=item.id,
                                  label="FB - Categories 3", sort_order=2,
                                  monthly_target=500.0))
        for day in range(1, 6):
            session.add(DailyDelivery(
                date=dt.date(2026, 8, day), data_source="Meta",
                campaign_id="CMP-1", strategy_id=f"cat-{day}",
                client_name="Bud's Auto", external_order_id="44100",
                external_line_item_id="88001",
                product="Meta Display & Video Ads",
                strategy_name="Meta - Nampa Categories", strategy_type="Categories",
                impressions=500.0,
            ))
        item_id = item.id

    with db_module.session_scope() as session:
        changed = views.retarget_orphan_rows(session, as_of=dt.date(2026, 8, 10))
    with db_module.session_scope() as session:
        labels = [t.label for t in session.query(StrategyTerms)
                  .filter_by(line_item_id=item_id).order_by(StrategyTerms.sort_order)]

    assert changed == 1
    assert labels == ["FB - Categories", "FB - Categories 3"]


def test_a_running_line_the_split_does_not_list_gets_its_own_row(site):
    """A keyword campaign the order never listed joins the split, linked."""
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        for term in session.query(StrategyTerms).filter_by(order_id=order_id):
            term.line_item_id = item.id
        session.flush()
        before = session.query(StrategyTerms).filter_by(line_item_id=item.id).count()
        for day in range(1, 6):
            session.add(DailyDelivery(
                date=dt.date(2026, 8, day), data_source="Meta",
                campaign_id="CMP-9", strategy_id=f"rt-{day}",
                client_name="Bud's Auto", external_order_id="44100",
                external_line_item_id="88001",
                product="Meta Display & Video Ads",
                strategy_name="Meta - Keyword", strategy_type="Keyword",
                impressions=300.0,
            ))

    with db_module.session_scope() as session:
        added = views.add_extra_lines(session, as_of=dt.date(2026, 8, 10))
    with db_module.session_scope() as session:
        again = views.add_extra_lines(session, as_of=dt.date(2026, 8, 10))
        terms = session.query(StrategyTerms).filter_by(line_item_id=item.id).all()

    assert added == 1 and again == 0
    assert len(terms) == before + 1
    new = [t for t in terms if t.source == "running, not in split"]
    assert len(new) == 1 and views.term_keys(new[0])[0] == "keyword"


def test_a_line_that_stopped_serving_is_not_added(site):
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        for term in session.query(StrategyTerms).filter_by(order_id=order_id):
            term.line_item_id = item.id
        session.add(DailyDelivery(
            date=dt.date(2026, 7, 1), data_source="Meta",
            campaign_id="CMP-9", strategy_id="rt-old",
            client_name="Bud's Auto", external_order_id="44100",
            external_line_item_id="88001",
            product="Meta Display & Video Ads",
            strategy_name="Meta - Keyword", strategy_type="Keyword",
            impressions=300.0,
        ))

    with db_module.session_scope() as session:
        assert views.add_extra_lines(session, as_of=dt.date(2026, 8, 10)) == 0


def test_an_empty_auto_row_twinning_a_row_is_folded_into_it(site):
    """Rooterman 135309: the nightly job left an empty "D - Behavioral Targeting"
    row beside the Behavioral row already serving."""
    import datetime as dt

    from models import LineItem, StrategyTerms

    import db as db_module
    import views

    app_module, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        terms = session.query(StrategyTerms).filter_by(order_id=order_id).all()
        for term in terms:
            term.line_item_id = item.id
        first = terms[0]
        session.add(StrategyTerms(
            order_id=order_id, line_item_id=item.id, label=first.label + " copy",
            match_key=first.match_key, sort_order=99, source="running, not in split",
            linked_keys="some feed key",
        ))
        session.flush()
        before = session.query(StrategyTerms).filter_by(line_item_id=item.id).count()
        own = views.term_keys(first)[0]

    with db_module.session_scope() as session:
        views.add_extra_lines(session, as_of=dt.date(2026, 8, 10))
    with db_module.session_scope() as session:
        rows = session.query(StrategyTerms).filter_by(line_item_id=item.id).all()
        twin = next(t for t in rows if views.term_keys(t)[0] == own)
        assert len(rows) == before - 1
        assert "some feed key" in (twin.linked_keys or "")


def test_two_lines_in_one_batch_do_not_break_the_extra_lines_pass(site):
    """The first line's delivery took the name of the batch's, so the next
    line crashed the pass and the night's drafts were rolled back with it."""
    import datetime as dt

    from models import DailyDelivery, LineItem, StrategyTerms

    import db as db_module
    import views

    _, order_id = site
    with db_module.session_scope() as session:
        item = session.query(LineItem).filter_by(external_id="88001").one()
        for term in session.query(StrategyTerms).filter_by(order_id=order_id):
            term.line_item_id = item.id
        other = LineItem(order_id=order_id, external_id="88009", product=item.product,
                         name="Second", pacing_type="impression")
        session.add(other)
        session.flush()
        session.add(StrategyTerms(order_id=order_id, line_item_id=other.id, label="Behavioral",
                                  match_key="behavioral", sort_order=1))
        session.add(DailyDelivery(
            date=dt.date(2026, 8, 9), data_source="Meta", campaign_id="CMP-9", strategy_id="kw",
            client_name="Bud's Auto", external_order_id="44100", external_line_item_id="88001",
            product=item.product, strategy_name="Meta - Keyword", strategy_type="Keyword",
            impressions=300.0,
        ))
    with db_module.session_scope() as session:
        assert views.add_extra_lines(session, as_of=dt.date(2026, 8, 10)) >= 1
