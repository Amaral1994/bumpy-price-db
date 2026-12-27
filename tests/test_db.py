from datetime import date
from decimal import Decimal as D

import pglast
import pytest

from pricedb import db
from pricedb.models import CorporateAction, DailyBar, FxRate


@pytest.mark.parametrize(
    "name",
    [
        "UPSERT_DAILY", "UPSERT_ACTION", "UPSERT_FX", "INSERT_FLAG", "START_JOB",
        "FINISH_JOB", "UPSERT_INSTRUMENT", "UPDATE_DATE_RANGE", "UPSERT_LATEST_QUOTE",
        "UPSERT_FX_LATEST", "CLEAR_FLAGS",
    ],
)
def test_statements_parse(name):
    pglast.parse_sql(getattr(db, name).replace("%s", "null"))


def test_instrument_upsert_never_rewrites_the_slug():
    """Rule 4: slugs are R2 object paths, so changing one orphans its history files."""
    assert "slug" in db.UPSERT_INSTRUMENT.split("on conflict")[0]
    assert "slug" not in db.UPSERT_INSTRUMENT.split("do update set")[1]


def test_instrument_upsert_keys_on_the_natural_key():
    assert "on conflict (slug)" in db.UPSERT_INSTRUMENT


def test_instrument_rows_turn_blank_csv_fields_into_null():
    rows = db.instrument_rows([
        {"slug": "bbg1-xnas", "composite_figi": "BBG000000001", "mic": "XNAS",
         "isin": "", "symbol": "A", "name": "A Inc", "type": "stock",
         "currency": "USD", "price_unit": "major", "timezone": "America/New_York"},
    ])
    assert len(rows) == 1
    assert rows[0][db.INSTRUMENT_COLUMNS.index("isin")] is None
    assert rows[0][db.INSTRUMENT_COLUMNS.index("slug")] == "bbg1-xnas"


def test_date_range_only_ever_widens():
    """Reloading one year of a ten-year series must not truncate first_date."""
    assert "least(coalesce(first_date" in db.UPDATE_DATE_RANGE
    assert "greatest(coalesce(last_date" in db.UPDATE_DATE_RANGE


class _Cur:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def executemany(self, sql, rows):
        self.calls.append((sql, list(rows)))


def test_latest_quote_refuses_a_non_positive_close():
    """Rule 6: a bad bar must not replace a good quote."""
    for bad in (D("0"), D("-1")):
        cur = _Cur()
        db.write_latest_quote(
            cur, 1, DailyBar(trade_date=date(2026, 12, 10), close=bad, source="yahoo"), 1
        )
        assert cur.calls == []


def test_latest_quote_writes_a_good_close():
    cur = _Cur()
    db.write_latest_quote(
        cur, 7, DailyBar(trade_date=date(2026, 12, 10), close=D("123.45"), source="yahoo"), 1
    )
    assert len(cur.calls) == 1
    assert cur.calls[0][1][0] == 7
    assert cur.calls[0][1][1] == D("123.45")


def test_replace_flags_clears_before_inserting():
    """Reloading must not accumulate duplicates: data_flags has no natural key."""
    cur = _Cur()
    n = db.replace_flags(cur, 3, [{"kind": "jump_gt_50pct", "trade_date": date(2026, 1, 2),
                                   "detail": {"pct": 61.2}}])
    assert n == 1
    assert "delete from data_flags" in cur.calls[0][0]
    assert cur.calls[0][1] == (3,)


def test_replace_flags_with_nothing_still_clears():
    cur = _Cur()
    assert db.replace_flags(cur, 3, []) == 0
    assert len(cur.calls) == 1
    assert "delete" in cur.calls[0][0]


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


def test_finish_job_wraps_notes_for_the_jsonb_column():
    """job_runs.notes is jsonb. A bare str binds as text and Postgres will not cast it,
    so the first job with something to report would have failed while reporting it."""
    cur = _Cur()
    db.finish_job(cur, 1, status="partial", notes="one thing went wrong")
    payload = cur.calls[0][1][4]
    assert payload is not None
    assert not isinstance(payload, str), "a raw str would fail against jsonb"


def test_finish_job_passes_null_through_untouched():
    cur = _Cur()
    db.finish_job(cur, 1, status="ok")
    assert cur.calls[0][1][4] is None


def test_finish_job_accepts_a_structured_summary():
    cur = _Cur()
    db.finish_job(cur, 1, status="ok", notes={"failures": [], "rows": 3})
    assert not isinstance(cur.calls[0][1][4], (str, type(None)))


def test_job_statuses_match_the_check_constraint():
    """The constant and the CHECK in 0001 must agree.

    `loadaliases` passed `"success"`, which no job uses, and the CHECK rejected it inside
    the UPDATE that reports the job's result -- so a successful load reported itself as a
    failure and rolled back 4,411 rows with it. Nothing caught it: the value only exists
    in Postgres, and a dry run never reaches finish_job.
    """
    import re
    from pathlib import Path

    from pricedb.db import JOB_STATUSES

    sql = Path("db/migrations/0001_init.sql").read_text()
    match = re.search(r"check \(status in \(([^)]*)\)\)", sql)
    assert match, "0001 no longer constrains job_runs.status the same way"
    declared = {s.strip().strip("'") for s in match.group(1).split(",")}
    assert declared == set(JOB_STATUSES)


def test_finish_job_refuses_a_status_the_database_would_reject():
    import pytest

    from pricedb import db

    class Cur:
        def execute(self, *a):  # noqa: D102
            raise AssertionError("must not reach the database")

    with pytest.raises(ValueError, match="not one of"):
        db.finish_job(Cur(), 1, status="success")


def test_every_finish_job_call_passes_an_allowed_status():
    """A grep, because the failure mode is a literal at a call site, not a code path."""
    import re
    from pathlib import Path

    from pricedb.db import JOB_STATUSES

    bad = []
    for path in Path("src/pricedb").rglob("*.py"):
        for status in re.findall(r"finish_job\([^)]*status=\"(\w+)\"", path.read_text()):
            if status not in JOB_STATUSES:
                bad.append(f"{path}: {status}")
    assert not bad, bad
