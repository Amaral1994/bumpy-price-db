"""Backfill-level decisions that are not validation.

`HISTORY_FLOOR` drops rows the source will happily serve, so it needs the same scrutiny
as anything that deletes data: which instruments, measured how, and what fails if a key
goes stale.
"""

from datetime import date
from decimal import Decimal as D

from pricedb.models import DailyBar


def bar(d: date, close: str) -> DailyBar:
    return DailyBar(d, close=D(close), open=D("1"), high=D("2"), low=D("0.5"),
                    adj_close=D(close), volume=10)

# --------------------------------------------- history floor (19 Dec 2026, option c)

def test_the_floor_drops_only_what_precedes_it():
    from pricedb.backfill import apply_floor

    bars = [bar(date(1998, 5, 1), "10"), bar(date(1999, 5, 4), "11"),
            bar(date(1999, 5, 5), "12"), bar(date(2000, 1, 3), "13")]
    kept, dropped = apply_floor("bbg000c0m876-xlon", bars)      # ULVR, floor 1999-05-05
    assert dropped == 2
    assert [b.trade_date for b in kept] == [date(1999, 5, 5), date(2000, 1, 3)]


def test_an_instrument_without_a_floor_is_untouched():
    from pricedb.backfill import apply_floor

    bars = [bar(date(1962, 1, 2), "1"), bar(date(2026, 12, 18), "2")]
    kept, dropped = apply_floor("bbg000b9xry4-xnas", bars)       # AAPL
    assert dropped == 0 and kept == bars


def test_every_floor_names_a_slug_that_still_exists():
    """A stale key must fail loudly, not quietly do nothing.

    Editing `universe.csv` instead of `YAHOO_OVERRIDES` taught this: a correction that
    silently stops applying is worse than one that never existed. Three of these slugs
    were themselves rewritten earlier today when 15 identities were corrected.
    """
    from pricedb.backfill import HISTORY_FLOOR, check_floors, load_universe

    rows = load_universe()
    check_floors(rows)
    assert HISTORY_FLOOR, "the floor table should not be empty while the fix is in force"
    assert set(HISTORY_FLOOR) <= {r["slug"] for r in rows}


def test_a_stale_floor_is_rejected():
    import pytest

    from pricedb.backfill import check_floors

    with pytest.raises(SystemExit, match="not in the universe"):
        check_floors([{"slug": "something-else"}])


def test_the_floors_cover_the_instruments_that_were_measured_bad():
    """BA is in; BTRW, GDWN and PAG are deliberately out.

    Their jumps are moderate one-way moves that hold, which is plausible price action --
    truncating BTRW to 2002 would have cost 3,570 rows to erase a single 1.86x move.
    """
    from pricedb.backfill import HISTORY_FLOOR, load_universe

    by_slug = {r["slug"]: r["symbol"] for r in load_universe()}
    symbols = {by_slug[s] for s in HISTORY_FLOOR}
    assert {"ULVR", "COA", "BA"} <= symbols
    assert not ({"BTRW", "GDWN", "PAG"} & symbols)


def test_iridium_is_floored_at_the_merger_not_at_its_first_trade():
    """The only floor whose reason is a *predecessor entity* rather than corruption.

    Iridium's listing was GHL Acquisition Corp, a SPAC, until 2009-09-29. The earlier
    rows are not bad data -- they are a cash trust's price, and storing them under
    Iridium's identity would be the same error as serving one venue's prices under
    another's. Pinned because the date is a fact about the company, not a judgement
    call, and because `slug` is immutable so the floor cannot be renegotiated cheaply.
    """
    from datetime import date

    from pricedb.backfill import HISTORY_FLOOR

    assert HISTORY_FLOOR["bbg001t21jt7-xnas"] == date(2009, 9, 29)


def test_the_floor_removes_every_defective_iridium_row():
    """Measured: the SPAC era holds 100% of the defects and the Iridium era holds none.

    If a re-export ever changes that split, the floor is no longer doing this job and
    the assumption behind it needs re-checking rather than silently decaying.
    """
    from datetime import date
    from pathlib import Path

    import pytest

    from pricedb.backfill import apply_floor
    from pricedb.sources.csvfile import CsvSource

    if not Path("manual-history-search/IRDM.csv").exists():
        pytest.skip("IRDM.csv not present")

    bars = CsvSource("manual-history-search").get_daily_history("IRDM")
    kept, dropped = apply_floor("bbg001t21jt7-xnas", bars)

    assert dropped > 0
    assert kept[0].trade_date >= date(2009, 9, 29)
    assert not [b for b in kept if b.volume == 0], "a zero-volume bar is filler, not a session"
    assert not [b for b in kept if b.open == b.high == b.low == b.close]
