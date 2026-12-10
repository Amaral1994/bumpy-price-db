from datetime import date
from decimal import Decimal as D

from pricedb.fx import RateTable, convert_series
from pricedb.models import DailyBar, FxRate


def rt(*rows) -> RateTable:
    return RateTable([FxRate("EUR", q, date(*d), D(r), "frankfurter") for q, d, r in rows])


def test_eur_to_is_forward_filled_over_non_publication_days():
    table = rt(("USD", (2024, 1, 2), "1.10"), ("USD", (2024, 1, 5), "1.20"))
    assert table.eur_to("USD", date(2024, 1, 2)) == D("1.10")
    assert table.eur_to("USD", date(2024, 1, 4)) == D("1.10")   # carried forward
    assert table.eur_to("USD", date(2024, 1, 5)) == D("1.20")
    assert table.eur_to("USD", date(2024, 1, 9)) == D("1.20")


def test_no_rate_before_the_series_begins():
    table = rt(("USD", (1999, 1, 4), "1.18"))
    assert table.eur_to("USD", date(1998, 12, 31)) is None
    assert table.first_date("USD") == date(1999, 1, 4)


def test_eur_is_the_identity_base():
    table = rt(("USD", (2024, 1, 2), "1.10"))
    assert table.eur_to("EUR", date(2024, 1, 2)) == D(1)
    assert table.cross("EUR", "EUR", date(2024, 1, 2)) == D(1)


def test_cross_rates_are_computed_through_eur():
    table = rt(("USD", (2024, 1, 2), "1.10"), ("GBP", (2024, 1, 2), "0.88"))
    # 1 USD -> GBP  ==  0.88 / 1.10
    assert table.cross("USD", "GBP", date(2024, 1, 2)) == D("0.88") / D("1.10")
    assert table.cross("EUR", "USD", date(2024, 1, 2)) == D("1.10")
    assert table.cross("USD", "EUR", date(2024, 1, 2)) == D(1) / D("1.10")


def test_cross_is_none_when_either_leg_is_missing():
    table = rt(("USD", (2024, 1, 2), "1.10"))
    assert table.cross("USD", "JPY", date(2024, 1, 2)) is None


def test_convert_series_truncates_where_rates_do_not_reach():
    """Converted history is shorter than native history — the documented gotcha."""
    table = rt(("USD", (1999, 1, 4), "1.18"))
    bars = [
        DailyBar(date(1998, 6, 1), close=D("10")),   # predates the rate series
        DailyBar(date(1999, 1, 4), close=D("20")),
        DailyBar(date(1999, 1, 5), close=D("30")),
    ]
    out, skipped = convert_series(bars, table, "EUR", "USD")
    assert [b.trade_date for b in out] == [date(1999, 1, 4), date(1999, 1, 5)]
    assert skipped == [date(1998, 6, 1)]
    assert out[0].close == D("23.600000")


def test_convert_series_is_identity_for_same_currency():
    table = rt(("USD", (2024, 1, 2), "1.10"))
    bars = [DailyBar(date(2024, 1, 2), close=D("10"))]
    out, skipped = convert_series(bars, table, "USD", "USD")
    assert out == bars and skipped == []


def test_conversion_scales_every_price_field():
    table = rt(("USD", (2024, 1, 2), "2"))
    b = DailyBar(date(2024, 1, 2), close=D("10"), open=D("9"), high=D("11"),
                 low=D("8"), adj_close=D("7"), volume=500)
    out, _ = convert_series([b], table, "EUR", "USD")
    got = out[0]
    assert (got.open, got.high, got.low, got.close, got.adj_close) == (
        D("18"), D("22"), D("16"), D("20"), D("14"),
    )
    assert got.volume == 500, "volume must not be converted"
