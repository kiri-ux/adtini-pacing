import datetime as dt

from pacing.engine import PacingRow, sold_window_head

D = dt.date


def _row(status):
    return PacingRow(line_item_id=1, label="Display", pacing_type="impressions",
                     start_date=D(2024, 2, 1), end_date=D(2027, 1, 31),
                     monthly_target=100_000, total_target=2_400_000,
                     months_running=24, status=status)


def test_live_line_past_its_sold_months_runs_to_rz_end():
    # Keystone Altoona 100668: sold 24 months from 10/29/24, RZ end 1/31/27.
    got = sold_window_head(_row("IO Live"), D(2024, 2, 1), D(2027, 1, 31),
                           D(2024, 10, 29), 2_293_948, D(2026, 11, 30))
    assert got == (D(2024, 10, 29), D(2027, 1, 31))


def test_completed_line_keeps_its_sold_months():
    got = sold_window_head(_row("Completed"), D(2024, 2, 1), D(2027, 1, 31),
                           D(2024, 10, 29), 2_293_948, D(2026, 11, 30))
    assert got[1] < D(2026, 11, 30)
