"""Saved month totals (rollups.py): every page number matches the daily rows, and a changed day takes its month out."""
from __future__ import annotations

import contextlib
import datetime as dt
import random

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import rollups
import views
from models import Base, CampaignLink, Client, DailyDelivery, DeliveryMonth, LineItem, Order

AS_OF = dt.date(2026, 9, 20)
DAY = dt.timedelta(days=1)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as handle:
        yield handle


def _roll(session, today=AS_OF):
    @contextlib.contextmanager
    def scope():
        yield session
        session.flush()
    return rollups.roll(scope, today=today)


def _book(session, rng):
    """Orders with the awkward cases: flights cut mid-month, delivery before and after them, campaigns with no order
    id, names as ids, hand links, links shared by two lines, and lines sold for fewer months than the order runs."""
    client = Client(name="Acme")
    session.add(client)
    session.flush()
    n = 0
    for o in range(12):
        start = dt.date(2025, 10, 1) + DAY * rng.randrange(0, 300)
        end = max(start + DAY * rng.randrange(60, 500), AS_OF + DAY * rng.randrange(0, 90))
        order = Order(client_id=client.id, external_order_id=str(900 + o), name=f"Acme #{900 + o}",
                      pacing_type=rng.choice(["impression", "click"]), order_type="Insertion Order", status="IO Live",
                      start_date=start, end_date=end)
        session.add(order)
        session.flush()
        items = []
        for _ in range(3):
            n += 1
            own = rng.random() < 0.5
            s = start + DAY * rng.randrange(0, 60) if own else None
            months = rng.choice([2, 3, 6])
            goal = rng.choice([20_000.0, 30_000.0])
            item = LineItem(order_id=order.id, external_id=f"Acme #{900 + o} - {7000 + n}" if n % 7 == 0 else str(7000 + n),
                            name="Display Ads", product=rng.choice(["Display Ads", "Meta Display & Video Ads"]),
                            monthly_impressions=goal, total_impressions=goal * months, goal_cpm=2.5,
                            start_date=s, end_date=s + DAY * rng.randrange(40, 300) if own else None)
            session.add(item)
            items.append(item)
        session.flush()
        for k, item in enumerate(items):
            campaign, source = f"C-{item.external_id}", rng.choice(["AdLib", "StackAdapt", "Display"])
            linked = rng.random() < 0.4
            if linked:
                session.add(CampaignLink(line_item_id=item.id, data_source=source, campaign_id=campaign))
                if k and rng.random() < 0.6:
                    session.add(CampaignLink(line_item_id=items[0].id, data_source=source, campaign_id=campaign))
            first = (item.start_date or start) + DAY * rng.randrange(-40, 120)
            for i in range(rng.randrange(30, 330)):
                day = first + DAY * i
                if day > AS_OF or rng.random() < 0.2:
                    continue
                for strategy in ("a", "b"):
                    zero = rng.random() < 0.1 or i < 3
                    session.add(DailyDelivery(
                        date=day, data_source=source, campaign_id=campaign, strategy_id=strategy, client_name="Acme",
                        external_order_id=None if linked or rng.random() < 0.1 else order.external_order_id,
                        external_line_item_id=None if linked else item.external_id, product="Display Ads",
                        impressions=0 if zero else rng.randrange(100, 2000), clicks=rng.randrange(0, 9),
                        cost=rng.randrange(0, 40) / 4, conversions=rng.randrange(0, 2)))
    session.flush()


def _numbers(session):
    return {r.order.external_order_id: (
        r.total.as_dict(),
        [(p.name, p.served, p.expected, p.goal) for p in r.products], r.missing,
        r.ctr and (r.ctr.week, r.ctr.prior, r.ctr.adlib, r.ctr.stackadapt),
    ) for r in views.overview(session, as_of=AS_OF)}


@pytest.mark.parametrize("seed", range(8))
def test_the_overview_reads_the_same_from_saved_months(session, seed):
    _book(session, random.Random(seed))
    by_day = _numbers(session)
    assert _roll(session) > 6
    assert by_day and _numbers(session) == by_day


def test_an_old_day_that_changes_is_counted_right_away(session):
    from ingest import loader

    _book(session, random.Random(1))
    _roll(session)
    row = session.execute(select(DailyDelivery).where(
        DailyDelivery.date < dt.date(2026, 8, 1), DailyDelivery.external_line_item_id.isnot(None))).scalars().first()
    month = rollups.month_of(row.date)
    row.impressions += 5_000_000
    session.flush()
    rollups.changed(session, [row.date])
    assert month not in rollups.done(session)
    by_day_again = _numbers(session)
    assert _roll(session) == 1 and month in rollups.done(session)
    assert _numbers(session) == by_day_again
    assert loader.rollups is rollups


def test_this_month_is_never_saved(session):
    _book(session, random.Random(2))
    _roll(session)
    assert max(session.execute(select(DeliveryMonth.month)).scalars()) == dt.date(2026, 8, 1)
    assert _roll(session) == 0
