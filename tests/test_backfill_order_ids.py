import datetime as dt

from ingest.backfill import _months


def test_months_cover_through_today():
    got = list(_months(dt.date(2026, 11, 15), dt.date(2027, 1, 3)))
    assert got == [
        (dt.date(2026, 11, 1), dt.date(2026, 12, 1)),
        (dt.date(2026, 12, 1), dt.date(2027, 1, 1)),
        (dt.date(2027, 1, 1), dt.date(2027, 2, 1)),
    ]


def test_sql_fills_only_blank_rows_on_single_order_lines():
    import sqlalchemy as sa
    from ingest.backfill import _SQL

    eng = sa.create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE orders (id INTEGER PRIMARY KEY, external_order_id TEXT)"))
        c.execute(sa.text("CREATE TABLE line_items (id INTEGER PRIMARY KEY, order_id INTEGER, external_id TEXT)"))
        c.execute(sa.text("CREATE TABLE daily_delivery (id INTEGER PRIMARY KEY, date DATE, external_order_id TEXT, external_line_item_id TEXT)"))
        c.execute(sa.text("INSERT INTO orders VALUES (1,'51822'),(2,'60000'),(3,'60001')"))
        c.execute(sa.text("INSERT INTO line_items VALUES (1,1,'122986'),(2,2,'999'),(3,3,'999')"))
        c.execute(sa.text("""INSERT INTO daily_delivery VALUES
            (1,'2026-12-02','', '122986'),
            (2,'2026-12-02',NULL,'122986'),
            (3,'2026-12-02','77','122986'),
            (4,'2026-12-02','', '999'),
            (5,'2026-11-02','', '122986')"""))
        n = c.execute(_SQL, {"start": "2026-12-01", "stop": "2027-01-01"}).rowcount
        rows = dict(c.execute(sa.text("SELECT id, external_order_id FROM daily_delivery")).all())
    assert n == 2
    assert rows == {1: "51822", 2: "51822", 3: "77", 4: "", 5: ""}
