"""The static Meta presets (Last Month / Quarter / Year) fall due when the month turns over, not 28 days after
their last refresh: groups refreshed on 21 Nov kept October as "Last Month" through December (2 Dec 2026)."""
from datetime import datetime, timedelta

from routers.cron import static_cutoff_hours, static_month_boundary


def test_boundary_is_noon_on_the_first():
    assert static_month_boundary(datetime(2026, 12, 2, 9)) == datetime(2026, 12, 1, 12)
    assert static_month_boundary(datetime(2026, 12, 1, 12, 5)) == datetime(2026, 12, 1, 12)


def test_before_noon_on_the_first_the_previous_month_still_holds():
    # Accounts behind UTC are still in November at 01:00 UTC on 1 Dec.
    assert static_month_boundary(datetime(2026, 12, 1, 1)) == datetime(2026, 11, 1, 12)
    assert static_month_boundary(datetime(2027, 1, 1, 3)) == datetime(2026, 12, 1, 12)


def test_a_refresh_from_21_nov_is_due_on_2_dec():
    now = datetime(2026, 12, 2, 9)
    cutoff = now - timedelta(hours=static_cutoff_hours(now))
    assert cutoff == datetime(2026, 12, 1, 12)
    assert datetime(2026, 11, 21, 7) < cutoff          # due
    assert not datetime(2026, 12, 1, 12, 10) < cutoff  # refreshed after the turn: not due
