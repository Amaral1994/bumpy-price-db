from datetime import date
from decimal import Decimal as D

import pglast
import pytest

from pricedb import db
from pricedb.models import CorporateAction, DailyBar, FxRate


@pytest.mark.parametrize(
    "name",
    ["UPSERT_DAILY", "UPSERT_ACTION", "UPSERT_FX", "INSERT_FLAG", "START_JOB", "FINISH_JOB"],
)
def test_statements_parse(name):
    pglast.parse_sql(getattr(db, name).replace("%s", "null"))


def test_upsert_never_erases_a_good_value_with_null():
    """Rule 6 at the write layer: an incoming NULL must not overwrite stored data."""
    for col in ("open", "high", "low", "adj_close", "volume"):
        assert f"{col}" in db.UPSERT_DAILY
        assert f"coalesce(excluded.{col}" in db.UPSERT_DAILY
    # close is NOT NULL and validated upstream, so it is assigned directly.
    assert "close     = excluded.close" in db.UPSERT_DAILY


def test_hot_cutoff_is_two_years():
    assert db.hot_cutoff(date(2026, 12, 10)) == date(2024, 12, 10)


def test_daily_rows_trims_to_the_hot_window():
    """Postgres holds only the hot slice; the rest lives in R2 (rule 8)."""
    bars = [
        DailyBar(date(1990, 1, 2), close=D("1")),
        DailyBar(date(2025, 6, 2), close=D("2")),
        DailyBar(date(2026, 6, 2), close=D("3")),
    ]
    rows = db.daily_rows(7, bars, 1, cutoff=db.hot_cutoff(date(2026, 12, 10)))
    assert [r[1] for r in rows] == [date(2025, 6, 2), date(2026, 6, 2)]
    assert rows[0][0] == 7 and rows[0][-1] == 1


def test_action_and_fx_row_shapes():
    acts = [CorporateAction("split", date(2024, 6, 1), ratio=D("4"), source="yahoo")]
    rows = db.action_rows(3, acts, 1)
    assert rows == [(3, "split", date(2024, 6, 1), D("4"), None, None, 1)]

    fx = [FxRate("EUR", "USD", date(2024, 1, 2), D("1.1"), "frankfurter")]
    assert db.fx_rows(fx, 5) == [("EUR", "USD", date(2024, 1, 2), D("1.1"), 5)]
