import datetime as dt

from pacing.calendar import month_through


def test_monthly_pace_runs_to_yesterday_in_the_same_month():
    # kiri 12/11: monthly on-pace is the 1st of the month to yesterday
    assert month_through(dt.date(2026, 12, 8), today=dt.date(2026, 12, 11)) == dt.date(2026, 12, 10)


def test_old_or_other_month_dates_keep_as_of():
    assert month_through(dt.date(2026, 9, 15), today=dt.date(2026, 12, 11)) == dt.date(2026, 9, 15)
    assert month_through(dt.date(2026, 11, 30), today=dt.date(2026, 12, 2)) == dt.date(2026, 11, 30)
