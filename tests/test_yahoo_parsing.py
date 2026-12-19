"""Offline tests for the Yahoo adapter's value parsing.

The network-facing parts are exercised by the backfill; these cover the parsing that
turned out to matter, after a real crash on MB.MI (Mediobanca), whose adjusted close
Yahoo returns between -4.2e19 and +1.8e22 across 2,487 rows.
"""

from datetime import date
from decimal import Decimal as D

import pytest

from pricedb.sources.yahoo import PRICE_MAX, YahooSource, _dec


def test_quantizes_away_float32_noise():
    """Yahoo returns float-backed values; 104.57250213623047 is noise, not precision."""
    assert _dec(104.57250213623047) == D("104.572502")
    assert _dec(342.8500061035156) == D("342.850006")


def test_strips_trailing_zeros_without_exponent_form():
    assert _dec(100.0) == D("100")
    assert str(_dec(100.0)) == "100"
    assert _dec(0.5) == D("0.5")


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), float("-inf"), "abc", {}])
def test_missing_and_junk_become_none(value):
    assert _dec(value) is None


@pytest.mark.parametrize("value", [0, 0.0, -1, -5.5, -4.247117429568491e19])
def test_non_positive_prices_are_rejected(value):
    """Rule 6: a negative adjusted close is not a price, so it is read as missing."""
    assert _dec(value) is None


@pytest.mark.parametrize("value", [1.8784445365868021e22, 1e12, 1e30])
def test_implausible_magnitudes_are_rejected(value):
    """These crashed the backfill before PRICE_MAX existed (decimal.InvalidOperation)."""
    assert _dec(value) is None
    assert D(str(value)) >= PRICE_MAX


def test_volume_bypasses_quantization():
    """Volume is a count: it must not be rounded to 6 decimal places or bounded as a price."""
    assert _dec(284105, quantize=False) == D("284105")
    assert _dec(0, quantize=False) == D("0")


# --------------------------------------------------------------- bounded fetches


class _Frame:
    """Just enough of a DataFrame for _frame's callers to be exercised."""

    empty = True

    def iterrows(self):
        return iter(())


def _capture_calls(monkeypatch):
    """Record the kwargs every yf.Ticker(...).history(...) call is made with."""
    calls: list[dict] = []

    class _Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            calls.append({"symbol": self.symbol, **kwargs})
            return _Frame()

    import sys
    import types

    fake = types.ModuleType("yfinance")
    fake.Ticker = _Ticker
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    return calls


def test_a_windowed_history_does_not_download_the_full_series(monkeypatch):
    """The EOD retry path asks for three bars; it must not fetch thirty years.

    `_frame` used to take `period="max"` unconditionally and filter client-side, so
    every symbol missing from an EOD batch cost a full multi-decade download. Correct,
    and ruinous: at 1,646 instruments it ran the job past its 90-minute timeout having
    logged nothing. Yahoo honours start/end, so the request itself is bounded.
    """
    from datetime import date

    from pricedb.sources.base import SourceError
    from pricedb.sources.yahoo import YahooSource

    calls = _capture_calls(monkeypatch)
    src = YahooSource()
    with pytest.raises(SourceError):
        # Empty frame -> SourceError; the call itself is what is under test.
        src.get_daily_history("ULVR.L", start=date(2026, 12, 15), end=date(2026, 12, 18))

    assert len(calls) == 1
    assert "period" not in calls[0], "a windowed fetch must not ask for a period"
    assert calls[0]["start"] == date(2026, 12, 15)
    # yfinance treats `end` as exclusive, so the last wanted day must be inside it.
    assert calls[0]["end"] == date(2026, 12, 19)


def test_an_unbounded_history_still_asks_for_everything(monkeypatch):
    """The backfill passes no window and must keep getting the whole series."""
    from pricedb.sources.base import SourceError
    from pricedb.sources.yahoo import YahooSource

    calls = _capture_calls(monkeypatch)
    with pytest.raises(SourceError):
        YahooSource().get_daily_history("ULVR.L")

    assert calls == [
        {
            "symbol": "ULVR.L",
            "period": "max",
            "auto_adjust": False,
            "actions": True,
            "raise_errors": True,
        }
    ]


# --------------------------------------------------------------- stale retry (19 Dec)

def _bars(*days):
    """DailyBars on the given 2026-12 days, cheapest possible."""
    from pricedb.sources.base import DailyBar
    return [
        DailyBar(trade_date=date(2026, 12, d), open=None, high=None, low=None,
                 close=D("1"), adj_close=None, volume=None, source="yahoo")
        for d in days
    ]


def test_an_empty_symbol_is_retried():
    out = {"A": _bars(17, 18), "B": []}
    assert YahooSource._needs_retry(out, None) == ["B"]


def test_a_short_series_is_retried_too():
    """The failure mode that actually happened: bars present, just not the latest.

    251 Xetra ETFs took a stale series from a run reporting `ok 1646, failed 0`.
    """
    out = {"A": _bars(17, 18), "STALE": _bars(16, 17)}
    assert YahooSource._needs_retry(out, None) == ["STALE"]


def test_a_shut_venue_is_not_mistaken_for_a_stale_one():
    """A market holiday must not drag every symbol on that venue into the retry.

    Without `expected_last` the batch maximum is the reference, so a venue that simply
    did not trade looks identical to one served short -- hundreds of pointless fetches
    on every US or European holiday.
    """
    out = {"US": _bars(17, 18), "SHUT": _bars(16, 17)}
    assert YahooSource._needs_retry(out, None) == ["SHUT"]
    expected = {"US": date(2026, 12, 18), "SHUT": date(2026, 12, 17)}
    assert YahooSource._needs_retry(out, expected) == []


def test_a_total_outage_does_not_trigger_a_full_retry_pass():
    """No data anywhere means no reference; retrying 1,646 symbols singly learns nothing."""
    assert YahooSource._needs_retry({"A": [], "B": []}, None) == []
    assert YahooSource._needs_retry(
        {"A": [], "B": []}, {"A": date(2026, 12, 18), "B": date(2026, 12, 18)}
    ) == []


def test_an_open_session_does_not_make_a_symbol_look_stale():
    """`expected_last` is the last *closed* session, so a missing in-progress bar is fine."""
    out = {"EU": _bars(17, 18)}
    assert YahooSource._needs_retry(out, {"EU": date(2026, 12, 18)}) == []
