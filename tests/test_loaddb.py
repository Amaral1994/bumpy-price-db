"""The loader has no database here, so these pin the parts that decide what is written.

Rule 12 is the main subject: one unreadable instrument must not cost the others their
work, and flag reloading must not accumulate duplicates.
"""

from __future__ import annotations

import gzip
import json
from datetime import date, timedelta
from decimal import Decimal as D

from pricedb import db, loaddb
from pricedb.history import encode_rows, key_series
from pricedb.models import DailyBar
from pricedb.storage import LocalStore


def _bars(n: int, start_year: int = 2020) -> list[DailyBar]:
    """n consecutive days from 1 January of `start_year`, ascending as the store holds them."""
    start = date(start_year, 1, 1)
    return [
        DailyBar(trade_date=start + timedelta(days=i), close=D("100") + i, source="yahoo")
        for i in range(n)
    ]


def _store(tmp_path, slug: str, bars: list[DailyBar]) -> LocalStore:
    store = LocalStore(str(tmp_path))
    store.put(key_series(slug, "native", "full"), gzip.compress(encode_rows(bars), mtime=0),
              content_type="application/x-ndjson", content_encoding="gzip")
    return store


class _Cur:
    def __init__(self):
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql.strip().split()[0].lower(), params))

    def executemany(self, sql, rows):
        self.statements.append((sql.strip().split()[0].lower(), list(rows)))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_load_one_writes_only_the_hot_slice(tmp_path):
    """Rule 8: Postgres holds two years; the rest stays in R2 alone."""
    bars = _bars(900, start_year=2023)
    store = _store(tmp_path, "s1", bars)
    cur = _Cur()

    result = loaddb.load_one(
        cur, store, "s1", 1, 1, cutoff=date(2024, 1, 1), flags=[]
    )

    assert result.status == "ok"
    assert result.bars < len(bars)
    written = [p for verb, p in cur.statements if verb == "insert" and isinstance(p, list)]
    assert written, "expected a daily_prices insert"
    assert all(row[1] >= date(2024, 1, 1) for row in written[0])


def test_load_one_dates_span_the_whole_series_not_the_hot_slice(tmp_path):
    """first_date advertises what R2 holds, or the API truncates every long chart."""
    bars = _bars(900, start_year=2023)
    cur = _Cur()
    loaddb.load_one(cur, _store(tmp_path, "s2", bars), "s2", 1, 1,
                    cutoff=date(2024, 1, 1), flags=[])

    updates = [p for verb, p in cur.statements if verb == "update"]
    assert updates
    assert updates[0][0] == bars[0].trade_date
    assert updates[0][2] == bars[-1].trade_date


def test_load_one_skips_an_instrument_with_no_history(tmp_path):
    result = loaddb.load_one(_Cur(), LocalStore(str(tmp_path)), "missing", 1, 1,
                             cutoff=date(2024, 1, 1), flags=[])
    assert result.status == "skipped"
    assert result.bars == 0


def test_latest_quote_uses_the_previous_bar_as_prev_close(tmp_path):
    bars = _bars(3)
    cur = _Cur()
    loaddb.load_one(cur, _store(tmp_path, "s3", bars), "s3", 1, 1,
                    cutoff=date(2000, 1, 1), flags=[])

    quotes = [p for verb, p in cur.statements
              if verb == "insert" and isinstance(p, tuple) and len(p) == 7]
    assert quotes
    assert quotes[0][1] == bars[-1].close
    assert quotes[0][2] == bars[-2].close


def test_flags_come_from_the_latest_backfill_summary(tmp_path):
    store = LocalStore(str(tmp_path))
    for stamp, pct in (("20260101T000000Z", 51), ("20260202T000000Z", 77)):
        store.put(
            f"jobs/backfill/{stamp}.json",
            json.dumps({"items": [
                {"slug": "s1", "status": "ok",
                 "flag_rows": [{"kind": "jump_gt_50pct", "trade_date": "2026-01-02",
                                "detail": {"pct": pct}}]},
            ]}).encode(),
            content_type="application/json",
        )

    flags = loaddb.latest_backfill_flags(store)
    assert flags["s1"][0]["detail"]["pct"] == 77, "the later run must win"


def test_failed_instruments_are_not_counted_as_flags_or_rows(tmp_path):
    store = LocalStore(str(tmp_path))
    store.put("jobs/backfill/x.json",
              json.dumps({"items": [{"slug": "s9", "status": "failed",
                                     "flag_rows": [{"kind": "zero_price"}]}]}).encode(),
              content_type="application/json")
    assert loaddb.latest_backfill_flags(store) == {}


def test_a_corrupt_summary_does_not_stop_the_others(tmp_path):
    store = LocalStore(str(tmp_path))
    store.put("jobs/backfill/a.json", b"{ not json",
              content_type="application/json")
    store.put("jobs/backfill/b.json",
              json.dumps({"items": [{"slug": "s1", "status": "ok", "flag_rows": []}]}).encode(),
              content_type="application/json")
    assert loaddb.latest_backfill_flags(store) == {"s1": []}


def test_hot_cutoff_drives_what_the_loader_keeps():
    assert db.hot_cutoff(date(2026, 12, 18)) == date(2024, 12, 18)
