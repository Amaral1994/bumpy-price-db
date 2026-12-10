from datetime import date
from decimal import Decimal as D

import pytest

from pricedb.models import DailyBar
from pricedb.normalise import (
    is_fatal,
    normalise_bar,
    parse_source_currency,
    to_major,
    validate_series,
)


def bar(day: int, close: str, **kw) -> DailyBar:
    return DailyBar(trade_date=date(2024, 1, day), close=D(close), **kw)


@pytest.mark.parametrize(
    ("raw", "currency", "unit"),
    [
        ("USD", "USD", "major"),
        ("EUR", "EUR", "major"),
        ("GBP", "GBP", "major"),   # LSE ETFs: pounds
        ("GBp", "GBP", "minor"),   # LSE ordinary shares: pence
        ("GBX", "GBP", "minor"),
        ("ZAc", "ZAR", "minor"),
        ("ILA", "ILS", "minor"),
    ],
)
def test_parse_source_currency(raw, currency, unit):
    got = parse_source_currency(raw)
    assert (got.currency, got.unit) == (currency, unit)


@pytest.mark.parametrize("raw", [None, "", "  ", "bogus", "US", "USDD", "12A"])
def test_parse_source_currency_rejects_junk(raw):
    assert parse_source_currency(raw) is None


def test_gbp_and_gbp_pence_are_not_confused():
    """The whole of rule 7 rests on this single distinction being case-sensitive."""
    assert parse_source_currency("GBp").unit == "minor"
    assert parse_source_currency("GBP").unit == "major"


def test_to_major_divides_only_minor_units():
    assert to_major(D("3778"), "minor") == D("37.78")
    assert to_major(D("104.5725"), "major") == D("104.5725")
    assert to_major(None, "minor") is None


def test_normalise_bar_converts_every_price_field():
    b = DailyBar(date(2024, 1, 2), close=D("5045"), open=D("5000"), high=D("5100"),
                 low=D("4990"), adj_close=D("4800"), volume=1234)
    n = normalise_bar(b, "minor")
    assert (n.open, n.high, n.low, n.close, n.adj_close) == (
        D("50"), D("51"), D("49.9"), D("50.45"), D("48"),
    )
    assert n.volume == 1234, "volume is a count, never scaled"


def test_normalise_bar_is_a_noop_for_major_units():
    b = bar(2, "100.5")
    assert normalise_bar(b, "major") is b


def test_validate_drops_unusable_rows_but_keeps_real_moves():
    bars = [
        bar(2, "100"),
        bar(3, "0"),                              # dropped: zero close
        bar(4, "-5"),                             # dropped: negative close
        bar(5, "100", high=D("90"), low=D("95")),  # dropped: high < low
        bar(8, "250"),                            # kept but flagged: +150%
        bar(9, "255"),
    ]
    kept, rejected = validate_series(bars)
    assert [k.trade_date.day for k in kept] == [2, 8, 9]

    fatal = [r for r in rejected if is_fatal(r.kind)]
    flagged = [r for r in rejected if not is_fatal(r.kind)]
    assert {r.trade_date.day for r in fatal} == {3, 4, 5}
    assert [r.kind for r in flagged] == ["jump_gt_50pct"]
    assert flagged[0].trade_date.day == 8


def test_a_real_crash_is_flagged_not_discarded():
    """Rule 6 flags >50% moves for review; silently dropping them would hide real events."""
    kept, rejected = validate_series([bar(2, "100"), bar(3, "40")])
    assert len(kept) == 2
    assert [r.kind for r in rejected] == ["jump_gt_50pct"]
