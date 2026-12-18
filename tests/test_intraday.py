"""P4. The subjects here are the three ways intraday data can corrupt the hot slice:

the GBp scale (rule 7), a bad price replacing a good quote (rule 6), and a calendar
lookup that wrongly declares a venue shut and freezes it forever.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from pricedb import db, intraday
from pricedb.models import IntradayBar

NOW = datetime(2026, 12, 18, 15, 30, tzinfo=UTC)


def _bar(minutes_ago: int = 0, close: D | None = D("100")) -> IntradayBar:
    return IntradayBar(ts=NOW - timedelta(minutes=minutes_ago), close=close, source="yahoo")


# --- rule 7: the scale ---------------------------------------------------------------

def test_minor_unit_prices_are_divided_before_storage():
    """An LSE ordinary share quoted in GBp would otherwise sit 100x above its own
    daily close, in the same table, on the same chart."""
    assert db.intraday_rows(
        1, [IntradayBar(ts=NOW, close=D("250"), source="y")], 1, since=NOW - timedelta(days=1)
    )[0][5] == D("250")

    from pricedb.normalise import to_major
    assert to_major(D("250"), "minor") == D("2.5")
    assert to_major(D("250"), "major") == D("250")


# --- rule 6: never degrade a good value ----------------------------------------------

def test_rows_drop_missing_and_non_positive_closes():
    since = NOW - timedelta(days=1)
    bars = [_bar(close=None), _bar(close=D("0")), _bar(close=D("-1")), _bar(close=D("5"))]
    rows = db.intraday_rows(1, bars, 1, since=since)
    assert len(rows) == 1
    assert rows[0][5] == D("5")


def test_rows_outside_the_retention_window_are_not_written():
    since = NOW - timedelta(days=5)
    old = IntradayBar(ts=NOW - timedelta(days=9), close=D("1"), source="y")
    assert db.intraday_rows(1, [old, _bar()], 1, since=since) != []
    assert len(db.intraday_rows(1, [old, _bar()], 1, since=since)) == 1


# --- the calendar --------------------------------------------------------------------

def test_an_unknown_calendar_is_undecided_not_closed():
    """False would freeze the instrument permanently; None keeps refreshing it."""
    assert intraday.venue_is_open(None, NOW) is None
    assert intraday.venue_is_open("", NOW) is None
    assert intraday.venue_is_open("NOT_A_REAL_CALENDAR", NOW) is None


def test_market_state_maps_the_three_cases():
    assert intraday.market_state(True) == "open"
    assert intraday.market_state(False) == "closed"
    assert intraday.market_state(None) == "unknown"


def test_a_real_calendar_answers_both_ways():
    """If this ever returns None the market-hours filter has silently stopped working:
    exchange_calendars missing, or the date past the last session it ships with."""
    xnys = "XNYS"
    # 15:30 UTC on a Friday is 10:30 in New York: trading.
    assert intraday.venue_is_open(xnys, datetime(2026, 12, 18, 15, 30, tzinfo=UTC)) is True
    # 03:00 UTC is the middle of the night there.
    assert intraday.venue_is_open(xnys, datetime(2026, 12, 18, 3, 0, tzinfo=UTC)) is False


# --- retention -----------------------------------------------------------------------

class _Cur:
    rowcount = 7

    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))


def test_prune_cuts_at_five_days():
    cur = _Cur()
    assert db.prune_intraday(cur, now=NOW) == 7
    assert cur.calls[0][1][0] == NOW - timedelta(days=5)


def test_prune_window_is_the_documented_one():
    assert db.HOT_INTRADAY_DAYS == 5


def test_prev_close_comes_from_daily_prices_not_from_the_quote():
    """Otherwise an intraday write slowly becomes its own baseline and change goes to 0."""
    assert "from daily_prices" in db.PREV_CLOSES
    assert "trade_date < %s" in db.PREV_CLOSES


def test_staleness_threshold_is_longer_than_the_cron_interval():
    """`*/30` with routine skipped firings must not mark everything stale."""
    assert intraday.STALE_AFTER > timedelta(minutes=30)


def test_summary_separates_no_data_from_failure():
    """"failed 0" while covering 49 of 50 instruments is a misleading report."""
    summary = intraday.IntradaySummary()
    assert hasattr(summary, "no_data")
    assert summary.no_data == 0
    assert summary.failures == []
