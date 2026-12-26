"""The manual CSV import source.

The interesting risk here is not parsing -- it is the date column. A spreadsheet export
carries the exporting machine's locale, and `02/01/2020` reads as two different days
depending on where it was written. Getting that wrong does not fail: it reorders the
series into something that still looks like prices, which is the shape of bug this
project keeps finding (`yfinance.isin`, OpenFIGI `micCode`, monthly bars served as
daily). So most of these tests are about refusing to guess.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from pricedb.sources.base import SourceError
from pricedb.sources.csvfile import CsvSource, infer_dates

GOOGLE_HEADER = "Date,Open,High,Low,Close,Volume"


def write(tmp_path, symbol: str, body: str):
    (tmp_path / f"{symbol}.csv").write_text(body, encoding="utf-8")
    return CsvSource(tmp_path)


def test_google_sheets_export_parses_as_day_first(tmp_path):
    """2, 3 then 6 January: the 4th and 5th are a weekend, so this can only be DD/MM."""
    src = write(tmp_path, "IRDM", "\r\n".join([
        GOOGLE_HEADER,
        "02/01/2020 16:00:00,24.65,24.84,24.35,24.84,624067",
        "03/01/2020 16:00:00,24.42,24.91,24.39,24.89,485522",
        "06/01/2020 16:00:00,24.62,25.09,24.51,25.04,369976",
    ]) + "\r\n")
    bars = src.get_daily_history("IRDM")
    assert [b.trade_date for b in bars] == [
        date(2020, 1, 2), date(2020, 1, 3), date(2020, 1, 6)
    ]
    assert bars[0].close == D("24.84")
    assert bars[0].volume == 624067
    assert all(b.source == "manual_csv" for b in bars)


def test_a_us_export_parses_as_month_first(tmp_path):
    """12/01 then 12/02 then 12/04: day-first would put two of these on a weekend."""
    src = write(tmp_path, "X", "\n".join([
        GOOGLE_HEADER,
        "12/01/2026,1,1,1,1,10",
        "12/02/2026,1,1,1,1,10",
        "12/04/2026,1,1,1,1,10",
    ]))
    assert [b.trade_date for b in src.get_daily_history("X")] == [
        date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 4)
    ]


def test_an_ambiguous_date_column_is_refused_not_guessed(tmp_path):
    """Every value <= 12 in both positions and every reading a weekday: unknowable."""
    src = write(tmp_path, "X", "\n".join([
        GOOGLE_HEADER,
        "01/12/2026,1,1,1,1,10",
        "02/12/2026,1,1,1,1,10",
    ]))
    with pytest.raises(SourceError, match="ambiguous"):
        src.get_daily_history("X")


def test_iso_dates_need_no_inference(tmp_path):
    src = write(tmp_path, "X", "\n".join([
        GOOGLE_HEADER,
        "2026-12-01,1,2,0.5,1.5,10",
    ]))
    bars = src.get_daily_history("X")
    assert bars[0].trade_date == date(2026, 12, 1)
    assert (bars[0].open, bars[0].high, bars[0].low) == (D("1"), D("2"), D("0.5"))


def test_a_reading_that_lands_on_weekends_is_rejected():
    """01/03/2026 is Sunday 1 March day-first and Saturday 3 January month-first.

    Neither ordering yields a trading day, so the column is not a daily equity series
    whichever way it is read, and importing it would invent sessions that never ran.
    """
    with pytest.raises(SourceError, match="weekend"):
        infer_dates(["01/03/2026", "02/08/2026"])


def test_a_row_without_a_close_is_dropped_not_zeroed(tmp_path):
    """Rule 6: never write an empty value as data. Yahoo publishes such rows too."""
    src = write(tmp_path, "X", "\n".join([
        GOOGLE_HEADER,
        "2026-12-01,1,1,1,1,10",
        "2026-12-02,1,1,1,#N/A,10",
        "2026-12-03,1,1,1,2,10",
    ]))
    bars = src.get_daily_history("X")
    assert [b.trade_date for b in bars] == [date(2026, 12, 1), date(2026, 12, 3)]


def test_adj_close_is_null_rather_than_a_copy_of_close(tmp_path):
    """The export says nothing about dividend adjustment, so neither do we."""
    src = write(tmp_path, "X", f"{GOOGLE_HEADER}\n2026-12-01,1,1,1,1,10")
    assert src.get_daily_history("X")[0].adj_close is None


def test_duplicate_trade_dates_are_refused(tmp_path):
    src = write(tmp_path, "X", "\n".join([
        GOOGLE_HEADER,
        "2026-12-01,1,1,1,1,10",
        "2026-12-01,1,1,1,2,10",
    ]))
    with pytest.raises(SourceError, match="duplicate"):
        src.get_daily_history("X")


def test_start_and_end_bound_the_window(tmp_path):
    src = write(tmp_path, "X", "\n".join([
        GOOGLE_HEADER,
        "2026-12-01,1,1,1,1,10",
        "2026-12-02,1,1,1,1,10",
        "2026-12-03,1,1,1,1,10",
    ]))
    bars = src.get_daily_history("X", start=date(2026, 12, 2), end=date(2026, 12, 2))
    assert [b.trade_date for b in bars] == [date(2026, 12, 2)]


def test_a_missing_file_is_a_source_error(tmp_path):
    with pytest.raises(SourceError, match="no CSV"):
        CsvSource(tmp_path).get_daily_history("NOPE")


def test_the_live_endpoints_refuse_rather_than_return_nothing(tmp_path):
    """An import source has no today. Returning {} would read as 'market closed'."""
    src = CsvSource(tmp_path)
    for call in (
        lambda: src.get_daily_bars(["X"], date(2026, 12, 1)),
        lambda: src.get_intraday_bars(["X"]),
        lambda: src.get_quotes(["X"]),
    ):
        with pytest.raises(SourceError, match="import-only"):
            call()


def test_it_satisfies_the_price_source_protocol():
    from pricedb.sources.base import PriceSource
    assert isinstance(CsvSource("."), PriceSource)


# --- keeping an imported instrument out of the jobs that would refetch it ----------

def test_an_instrument_with_no_yahoo_symbol_is_held_back_from_the_live_jobs():
    """EOD and intraday fetch by `yahoo_symbol`; a blank one means there is nothing
    usable to fetch. IRDM is why: Yahoo still answers for the ticker, with monthly bars
    pretending to be daily, so asking it nightly could only ever corrupt a finished
    series."""
    from pricedb.backfill import live_rows

    rows = [
        {"slug": "a-xnas", "yahoo_symbol": "AAPL"},
        {"slug": "b-xnas", "yahoo_symbol": ""},
        {"slug": "c-xnas", "yahoo_symbol": "   "},
        {"slug": "d-xnas"},
    ]
    live, imported = live_rows(rows)
    assert [r["slug"] for r in live] == ["a-xnas"]
    assert imported == ["b-xnas", "c-xnas", "d-xnas"]


def test_the_seed_holds_iridium_back_but_keeps_it_backfillable():
    """The CSV import is keyed on `symbol`, so a blank Yahoo mapping does not strand it."""
    import csv as _csv
    from pathlib import Path

    with Path("seed/universe.csv").open(newline="") as fh:
        row = next(r for r in _csv.DictReader(fh) if r["slug"] == "bbg001t21jt7-xnas")
    assert row["yahoo_symbol"] == ""
    assert row["symbol"] == "IRDM"
    assert row["composite_figi"] == ""          # withdrawn: keyed on the share class
    assert row["share_class_figi"] == "BBG001T21JT7"
    assert row["slug"] == "bbg001t21jt7-xnas"
