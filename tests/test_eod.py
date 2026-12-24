import json
import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal as D

from pricedb.eod import merge_bars, restated, update_variant
from pricedb.history import (
    NATIVE,
    inflate_fragments,
    key_manifest,
    key_series,
    read_series,
    write_manifest,
    write_variant,
)
from pricedb.models import DailyBar
from pricedb.storage.local import LocalStore


def bar(d: date, close: str) -> DailyBar:
    return DailyBar(d, close=D(close), open=D("1"), high=D("2"), low=D("0.5"),
                    adj_close=D(close), volume=10)


def test_merge_prefers_incoming_and_stays_sorted():
    existing = [bar(date(2026, 1, 2), "10"), bar(date(2026, 1, 3), "11")]
    incoming = [bar(date(2026, 1, 3), "99"), bar(date(2026, 1, 4), "12")]
    merged = merge_bars(existing, incoming)
    assert [b.trade_date.day for b in merged] == [2, 3, 4]
    assert merged[1].close == D("99"), "a restated day must win"


def test_merge_is_idempotent():
    bars = [bar(date(2026, 1, 2), "10")]
    assert merge_bars(bars, bars) == bars


def test_eod_rewrites_recent_only_and_leaves_full_untouched(tmp_path):
    """A realistic series: the byte saving only shows once `full` dwarfs gzip's header."""
    store = LocalStore(tmp_path)
    deep = [bar(date(y, m, 1), f"{100 + m}") for y in range(2010, 2026) for m in range(1, 13)]
    current = [bar(date(2026, 1, 2), "7")]
    write_variant(store, "s", NATIVE, deep + current, boundary=2026)

    full_before = store.get(key_series("s", NATIVE, "full"))
    assert len(full_before) > 500, "need a non-trivial full member for this to mean anything"

    summary, rolled, written = update_variant(
        store, "s", NATIVE, [bar(date(2026, 1, 5), "8")], boundary=2026
    )

    assert not rolled
    assert store.get(key_series("s", NATIVE, "full")) == full_before, "full must not change"
    assert written < len(full_before) / 4, "the whole point of the split"
    assert summary.rows == len(deep) + 2
    assert summary.last_date == date(2026, 1, 5)

    rows = read_series(store, "s", NATIVE)
    assert [r[0] for r in rows[-3:]] == ["2025-12-01", "2026-01-02", "2026-01-05"]
    assert rows[0][0] == "2010-01-01"


def test_year_rollover_moves_last_years_bars_into_full(tmp_path):
    store = LocalStore(tmp_path)
    # Written while 2026 was current, so 2026 sits in `recent`.
    write_variant(store, "s", NATIVE,
                  [bar(date(2025, 5, 1), "5"), bar(date(2026, 6, 1), "6")], boundary=2026)

    # First run of 2027: the boundary advances and 2026 must migrate into `full`.
    summary, rolled, _ = update_variant(
        store, "s", NATIVE, [bar(date(2027, 1, 4), "7")], boundary=2027
    )
    assert rolled is True
    assert summary.rows == 3

    rows = read_series(store, "s", NATIVE)
    assert [r[0] for r in rows] == ["2025-05-01", "2026-06-01", "2027-01-04"]

    # recent now holds 2027 alone; everything older is in full.

    from pricedb.history import decode_rows
    recent = decode_rows(inflate_fragments(store.get(key_series("s", NATIVE, "recent"))))
    assert [r[0] for r in recent] == ["2027-01-04"]


def test_update_into_an_empty_store_creates_the_variant(tmp_path):
    store = LocalStore(tmp_path)
    summary, rolled, _ = update_variant(
        store, "new", NATIVE, [bar(date(2026, 3, 2), "4")], boundary=2026
    )
    assert not rolled and summary.rows == 1
    assert read_series(store, "new", NATIVE)[0][0] == "2026-03-02"


def test_read_modify_write_does_not_corrupt_decimals(tmp_path):
    """json.loads would return floats; the decoder must preserve exact written values."""
    store = LocalStore(tmp_path)
    precise = DailyBar(date(2026, 1, 2), close=D("104.572502"), open=D("105.139999"),
                       high=D("106.4525"), low=D("104.434998"),
                       adj_close=D("104.572502"), volume=284105)
    write_variant(store, "p", NATIVE, [precise], boundary=2026)
    update_variant(store, "p", NATIVE, [bar(date(2026, 1, 5), "1")], boundary=2026)

    rows = read_series(store, "p", NATIVE)
    assert str(rows[0][4]) == "104.572502"
    assert str(rows[0][1]) == "105.139999"


def test_backfilled_slugs_reads_one_listing_not_a_head_per_instrument(tmp_path):
    """The EOD job appends to existing series, so it should cover exactly those."""
    from pricedb.eod import backfilled_slugs
    from pricedb.history import key_series
    from pricedb.storage import LocalStore

    store = LocalStore(str(tmp_path))
    for slug in ("bbg1-xnas", "bbg2-xlon"):
        store.put(key_series(slug, "native", "full"), b"x",
                  content_type="application/x-ndjson", content_encoding="gzip")
    # A recent member without a full one is not a backfilled instrument.
    store.put(key_series("bbg3-xetr", "native", "recent"), b"x",
              content_type="application/x-ndjson", content_encoding="gzip")
    # Converted variants must not be mistaken for separate instruments.
    store.put(key_series("bbg1-xnas", "USD", "full"), b"x",
              content_type="application/x-ndjson", content_encoding="gzip")

    assert backfilled_slugs(store) == {"bbg1-xnas", "bbg2-xlon"}


def test_backfilled_slugs_is_empty_on_an_empty_store(tmp_path):
    from pricedb.eod import backfilled_slugs
    from pricedb.storage import LocalStore

    assert backfilled_slugs(LocalStore(str(tmp_path))) == set()


def test_eod_does_nothing_when_nothing_is_backfilled(tmp_path):
    """Guards the case this was written for: a schedule firing before any backfill."""
    from pricedb.eod import run

    assert run(limit=5, store_root=str(tmp_path), lookback=5, dry_run=True) == []


# ------------------------------------------------------- concurrent instrument writes


def _rows(n: int) -> list[dict[str, str]]:
    return [{"slug": f"slug-{i}", "yahoo_symbol": f"SYM{i}"} for i in range(n)]


def test_results_come_back_in_input_order():
    """as_completed yields out of order; the summary and its failure list must not.

    Results are indexed back into their input slot rather than appended.
    """
    from pricedb.eod import EodResult, _map_instruments

    def one(row):
        # Finish in reverse, so append-order would be the exact opposite of input order.
        time.sleep(0.02 * (10 - int(row["slug"].split("-")[1])))
        return EodResult(row["slug"], row["yahoo_symbol"], "ok")

    out = _map_instruments(one, _rows(10), concurrency=8)
    assert [r.slug for r in out] == [f"slug-{i}" for i in range(10)]


def test_one_failing_instrument_does_not_lose_the_others():
    """Rule 12, under concurrency: a raise inside a worker must not sink the pool."""
    from pricedb.eod import EodResult, _map_instruments

    def one(row):
        if row["slug"] == "slug-3":
            # Mirrors run()'s own handler, which is what actually catches this.
            return EodResult(row["slug"], row["yahoo_symbol"], "failed", error="boom")
        return EodResult(row["slug"], row["yahoo_symbol"], "ok")

    out = _map_instruments(one, _rows(6), concurrency=4)
    assert len(out) == 6
    assert [r.status for r in out] == ["ok", "ok", "ok", "failed", "ok", "ok"]


def test_workers_actually_overlap():
    """Guards against a 'parallel' map that is quietly serial."""
    from pricedb.eod import EodResult, _map_instruments

    live = 0
    peak = 0
    lock = threading.Lock()

    def one(row):
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.05)
        with lock:
            live -= 1
        return EodResult(row["slug"], row["yahoo_symbol"], "ok")

    _map_instruments(one, _rows(16), concurrency=8)
    assert peak > 1, "no overlap at all -- the map is serial"
    assert peak <= 8, f"exceeded the requested concurrency ({peak})"


def test_concurrency_of_one_is_still_serial():
    """The escape hatch has to actually escape -- no pool, no interleaving."""
    from pricedb.eod import EodResult, _map_instruments

    seen: list[str] = []

    def one(row):
        seen.append(row["slug"])
        return EodResult(row["slug"], row["yahoo_symbol"], "ok")

    out = _map_instruments(one, _rows(5), concurrency=1)
    assert seen == [f"slug-{i}" for i in range(5)]
    assert [r.slug for r in out] == seen


def test_r2_pool_is_bigger_than_the_write_concurrency():
    """botocore defaults to 10 connections; more workers than that would serialise
    on the pool and log `Connection pool is full` instead of going faster."""
    from pricedb.eod import DEFAULT_CONCURRENCY
    from pricedb.storage.r2 import MAX_POOL_CONNECTIONS

    assert MAX_POOL_CONNECTIONS > DEFAULT_CONCURRENCY


# ------------------------------------------------------ unfinished-session guard


def _bars_through(last: date) -> list[DailyBar]:
    return [bar(date(2026, 12, d), str(10 + d)) for d in range(15, last.day + 1)]


def test_a_bar_for_a_session_still_open_is_held_back(monkeypatch):
    """Yahoo returns a partial bar mid-session; stored, it becomes that day's close."""
    from pricedb import eod

    monkeypatch.setattr("pricedb.intraday.venue_is_open", lambda cal, when: True)
    bars = _bars_through(date(2026, 12, 18))
    kept, held = eod.drop_unfinished_sessions(
        bars, "XLON", now=datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    )
    assert held == 1
    assert [b.trade_date.day for b in kept] == [15, 16, 17]


def test_a_closed_session_keeps_its_final_bar(monkeypatch):
    """The 23:00 UTC firing must still write the day it just finished."""
    from pricedb import eod

    monkeypatch.setattr("pricedb.intraday.venue_is_open", lambda cal, when: False)
    bars = _bars_through(date(2026, 12, 18))
    kept, held = eod.drop_unfinished_sessions(
        bars, "XLON", now=datetime(2026, 12, 18, 23, 0, tzinfo=UTC)
    )
    assert held == 0
    assert [b.trade_date.day for b in kept] == [15, 16, 17, 18]


def test_undecided_defers_the_bar_unlike_intraday(monkeypatch):
    """The polarity is deliberately the opposite of intraday's, and must stay that way.

    intraday treats unknown as "refresh anyway", because a wrong "closed" freezes an
    instrument forever. Here a wrong "closed" writes a provisional price, while a wrong
    "open" only defers the bar to the next run -- where it is yesterday, and lands. So
    unknown must defer. A stale exchange_calendars then costs one run of latency, not
    bad data.
    """
    from pricedb import eod

    monkeypatch.setattr("pricedb.intraday.venue_is_open", lambda cal, when: None)
    kept, held = eod.drop_unfinished_sessions(
        _bars_through(date(2026, 12, 18)), None,
        now=datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
    )
    assert held == 1, "an unknown calendar must defer today's bar, not write it"
    assert [b.trade_date.day for b in kept] == [15, 16, 17]


def test_history_only_bars_never_consult_the_calendar(monkeypatch):
    """No bar for today means nothing to decide -- and no needless calendar call."""
    from pricedb import eod

    def boom(cal, when):
        raise AssertionError("calendar consulted with no current-day bar present")

    monkeypatch.setattr("pricedb.intraday.venue_is_open", boom)
    bars = _bars_through(date(2026, 12, 17))
    kept, held = eod.drop_unfinished_sessions(
        bars, "XLON", now=datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    )
    assert held == 0 and len(kept) == 3


def test_deferring_is_self_healing():
    """A bar held back today is plain history tomorrow, so it lands on the next run."""
    from pricedb import eod

    bars = _bars_through(date(2026, 12, 18))
    today, _ = eod.drop_unfinished_sessions(
        bars, None, now=datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    )
    tomorrow, held = eod.drop_unfinished_sessions(
        bars, None, now=datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    )
    assert len(today) == 3 and len(tomorrow) == 4 and held == 0


# ------------------------------------------------- last_closed_session (19 Dec 2026)

def test_a_session_still_open_is_not_the_last_closed_one():
    """Xetra closes 16:30 UTC, so at 13:35 the latest *closed* session is the day before.

    This is the whole point of the helper: expecting the in-progress session would make
    every European instrument look stale on the 12:00 UTC pass, and the retry would
    cover the entire continent to recover nothing.
    """
    from pricedb.eod import last_closed_session

    during = datetime(2026, 12, 18, 13, 35, tzinfo=UTC)
    assert last_closed_session("XETR", during) == date(2026, 12, 17)
    after = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)
    assert last_closed_session("XETR", after) == date(2026, 12, 18)


def test_a_weekend_looks_back_to_friday():
    from pricedb.eod import last_closed_session

    saturday = datetime(2026, 12, 19, 23, 0, tzinfo=UTC)
    assert last_closed_session("XETR", saturday) == date(2026, 12, 18)


def test_an_unknown_calendar_has_no_opinion():
    """None, not a guess: the batch maximum then serves as the reference instead."""
    from pricedb.eod import last_closed_session

    now = datetime(2026, 12, 18, 23, 0, tzinfo=UTC)
    assert last_closed_session(None, now) is None
    assert last_closed_session("", now) is None
    assert last_closed_session("NOT_A_CALENDAR", now) is None


def test_a_holiday_is_skipped_rather_than_reported_empty():
    """25 December is shut on XETR; the reference must fall back to the prior session."""
    from pricedb.eod import last_closed_session

    boxing_day = datetime(2026, 12, 26, 23, 0, tzinfo=UTC)
    got = last_closed_session("XETR", boxing_day)
    assert got is not None and got <= date(2026, 12, 24)


# ----------------------------------------- unchanged writes are skipped (19 Dec 2026)

def _spy(store):
    """Record every key put through `store`, still writing it."""
    keys: list[str] = []
    real = store.put

    def put(key, body, **kw):
        keys.append(key)
        return real(key, body, **kw)

    store.put = put
    return keys


def test_rewriting_identical_bars_costs_no_put(tmp_path):
    """Deterministic gzip is what makes the second daily pass nearly free in Class A ops."""
    store = LocalStore(str(tmp_path))
    bars = [bar(date(2026, 12, 17), "10"), bar(date(2026, 12, 18), "11")]

    summary, _, written = update_variant(store, "slug-x", NATIVE, bars, boundary=2026)
    assert written > 0, "the first write must actually happen"

    keys = _spy(store)
    again, _, written_again = update_variant(store, "slug-x", NATIVE, bars, boundary=2026)
    assert keys == [], f"identical bars should write nothing, wrote {keys}"
    assert written_again == 0
    assert again.rows == summary.rows, "the summary must stay truthful when nothing is written"
    assert again.last_date == summary.last_date


def test_a_changed_bar_is_still_written(tmp_path):
    store = LocalStore(str(tmp_path))
    update_variant(store, "slug-y", NATIVE, [bar(date(2026, 12, 17), "10")], boundary=2026)
    keys = _spy(store)
    _, _, written = update_variant(
        store, "slug-y", NATIVE,
        [bar(date(2026, 12, 17), "10"), bar(date(2026, 12, 18), "11")],
        boundary=2026,
    )
    assert written > 0 and keys, "a new bar must reach the store"


def test_a_revised_close_for_a_known_day_is_written(tmp_path):
    """Skipping must compare bytes, not dates: Yahoo restates a close after the fact."""
    store = LocalStore(str(tmp_path))
    update_variant(store, "slug-r", NATIVE, [bar(date(2026, 12, 17), "10")], boundary=2026)
    keys = _spy(store)
    _, _, written = update_variant(
        store, "slug-r", NATIVE, [bar(date(2026, 12, 17), "12.5")], boundary=2026
    )
    assert written > 0 and keys, "a corrected price is a change even on a known date"


def test_an_unchanged_manifest_is_not_rewritten_for_its_timestamp(tmp_path):
    from pricedb.history import VariantSummary, write_manifest

    store = LocalStore(str(tmp_path))
    kw = {
        "symbol": "AAPL", "native_currency": "USD", "price_unit": "major",
        "source": "yahoo",
        "variants": {
            NATIVE: VariantSummary(NATIVE, 2, date(2026, 12, 17), date(2026, 12, 18), 10, 20)
        },
    }
    write_manifest(store, "slug-z", **kw)

    keys = _spy(store)
    write_manifest(store, "slug-z", **kw)
    assert keys == [], "only updated_at changed, so there is nothing to publish"

    kw["variants"] = {
        NATIVE: VariantSummary(NATIVE, 3, date(2026, 12, 17), date(2026, 12, 21), 10, 25)
    }
    write_manifest(store, "slug-z", **kw)
    assert len(keys) == 1, "a real change must still be written"


def test_a_missing_manifest_is_always_written(tmp_path):
    """Its absence is what marks an instrument for retry, so it can never be skipped."""
    from pricedb.history import VariantSummary, key_manifest, write_manifest

    store = LocalStore(str(tmp_path))
    write_manifest(
        store, "slug-w", symbol="AAPL", native_currency="USD", price_unit="major",
        source="yahoo",
        variants={NATIVE: VariantSummary(NATIVE, 1, None, None, 1, 1)},
    )
    assert store.get(key_manifest("slug-w")) is not None


# -- provider restatement -----------------------------------------------------------
#
# Yahoo back-adjusts its whole series when a split lands, but EOD rewrites only the
# fetched window. So on the day of a split the series would splice new-scale bars onto
# old-scale ones -- a cliff of our own making. Detected by comparing the overlap.

def test_a_split_sized_disagreement_is_caught():
    stored = [bar(date(2026, 12, 16), "400"), bar(date(2026, 12, 17), "404")]
    # The provider has divided everything by 4 overnight.
    incoming = [bar(date(2026, 12, 17), "101"), bar(date(2026, 12, 18), "102")]
    assert restated(stored, incoming) == [date(2026, 12, 17)]


def test_float32_rounding_is_not_a_restatement():
    # 347.87 comes back from Yahoo as 347.8699951171875; that must not trigger a
    # re-backfill of a 9,000-row series.
    stored = [bar(date(2026, 12, 17), "347.87")]
    incoming = [bar(date(2026, 12, 17), "347.8699951171875")]
    assert restated(stored, incoming) == []


def test_a_reverse_split_is_caught_too():
    stored = [bar(date(2026, 12, 17), "0.05")]
    incoming = [bar(date(2026, 12, 17), "1.00")]  # 1-for-20
    assert restated(stored, incoming) == [date(2026, 12, 17)]


def test_a_date_with_nothing_stored_is_not_a_restatement():
    # The ordinary case: every new bar is new. Comparing against nothing must stay quiet.
    assert restated([], [bar(date(2026, 12, 18), "100")]) == []


def test_only_the_overlap_is_compared():
    stored = [bar(date(2026, 12, 10), "400")]
    incoming = [bar(date(2026, 12, 17), "101")]
    assert restated(stored, incoming) == []


def test_the_run_flags_a_restatement_and_names_where_it_starts(tmp_path):
    from pricedb.storage import make_store

    store = make_store(str(tmp_path))
    update_variant(store, "slug-s", NATIVE, [bar(date(2026, 12, 17), "400")], boundary=2026)
    sink: list[date] = []
    update_variant(
        store, "slug-s", NATIVE, [bar(date(2026, 12, 17), "100")],
        boundary=2026, restatements=sink,
    )
    assert sink == [date(2026, 12, 17)]


def test_eod_trailer_decodes_as_one_gzip_member(tmp_path):
    """The end-to-end contract: what EOD leaves behind must gunzip exactly.

    The trailer is the fragile part of the format -- the edge appends eight bytes it
    never verifies, and `update_variant` builds them by extending `full`'s stored CRC
    rather than by reading the series back. A wrong CRC surfaces as a corrupt download
    for every client at once, so this asserts against a real decoder rather than against
    our own arithmetic.
    """
    import gzip

    from pricedb.history import gzip_stream, key_manifest, write_manifest

    store = LocalStore(tmp_path)
    deep = [bar(date(y, 6, 1), f"{100 + y % 7}") for y in range(2010, 2026)]
    first = write_variant(store, "s", NATIVE, deep + [bar(date(2026, 1, 2), "7")], boundary=2026)
    write_manifest(
        store, "s", symbol="S.XNAS", native_currency="USD", price_unit="major",
        source="yahoo", variants={NATIVE: first},
    )
    stored = json.loads(store.get(key_manifest("s")))["variants"][NATIVE]

    summary, _, _ = update_variant(
        store, "s", NATIVE, [bar(date(2026, 1, 5), "8")], boundary=2026, stored=stored,
    )

    body = gzip_stream(
        store.get(key_series("s", NATIVE, "full")) + store.get(key_series("s", NATIVE, "recent")),
        summary.crc32,
        summary.isize,
    )
    text = gzip.decompress(body)          # raises BadGzipFile on a wrong CRC or length
    assert text.decode().strip().split("\n")[-1].startswith('["2026-01-05"')
    assert len(text.decode().strip().split("\n")) == summary.rows == len(deep) + 2
    assert summary.rows == 18


def test_eod_reads_full_only_when_the_manifest_cannot_tell_it(tmp_path):
    """Schema 1 left no CRC, so the first run after the migration pays one read."""
    store = LocalStore(tmp_path)
    write_variant(store, "s", NATIVE, [bar(date(2025, 6, 1), "5")], boundary=2026)

    reads: list[str] = []
    real_get = store.get
    store.get = lambda key: (reads.append(key), real_get(key))[1]  # type: ignore[method-assign]

    update_variant(store, "s", NATIVE, [bar(date(2026, 1, 5), "8")], boundary=2026,
                   stored={"rows": 1, "first_date": "2025-06-01",
                           "full": {"bytes": 9, "rows": 1, "crc32": 1, "isize": 2}})
    assert not any("full" in k for k in reads), "the manifest already said everything"

    reads.clear()
    update_variant(store, "s", NATIVE, [bar(date(2026, 1, 6), "9")], boundary=2026, stored=None)
    assert any("full" in k for k in reads), "no manifest facts -- it must fall back"


def test_row_count_survives_consecutive_runs_reading_the_manifest(tmp_path):
    """`rows` must not decay to the current year across repeated EOD runs.

    The normal path takes `full`'s row count from the manifest instead of parsing the
    fragment, and then writes a fresh manifest from the summary. `update_variant` built
    that summary without `full_rows`, so the field defaulted to **0** -- and because the
    next run trusts the manifest, the zero became the new truth. Total `rows` collapsed
    to just the current year, and the `x-rows` header with it.

    Measured live on 24 Dec 2026 before the fix: every instrument reported 246-251 rows
    against 3,685-11,601 actually delivered -- AAPL claimed 246 and served 11,601.
    The *data* was never touched; only the count that the app is told to check a short
    read against, which is the one number that must not be quietly wrong.

    One run looks correct, because the first read still comes from the backfill's
    manifest. It takes two to see it, and every existing test passed `stored=None`,
    which takes the fragment-reading fallback and so could never reproduce it.
    """
    store = LocalStore(tmp_path)
    deep = [bar(date(y, m, 1), f"{100 + m}")
            for y in range(2010, 2026) for m in range(1, 13)]
    seeded = write_variant(
        store, "s", NATIVE, deep + [bar(date(2026, 1, 2), "7")], boundary=2026
    )
    write_manifest(store, "s", symbol="S", native_currency="USD", price_unit="major",
                   source="test", variants={NATIVE: seeded})
    assert seeded.full_rows == len(deep), "the backfill records it correctly"

    expected = len(deep) + 2  # history + the stored 2026 bar + the one added below

    def stored_entry() -> dict:
        return json.loads(store.get(key_manifest("s")))["variants"][NATIVE]

    seen = []
    for day in (5, 6, 7):
        summary, rolled, _ = update_variant(
            store, "s", NATIVE, [bar(date(2026, 1, day), "8")],
            boundary=2026, stored=stored_entry(),
        )
        assert not rolled
        # Persist the summary the way the job does, so the next run reads it back.
        write_manifest(store, "s", symbol="S", native_currency="USD",
                       price_unit="major", source="test",
                       variants={NATIVE: summary})
        seen.append(summary.rows)
        assert stored_entry()["full"]["rows"] == len(deep), \
            "full's row count must round-trip through the manifest"

    assert seen == [expected, expected + 1, expected + 2], seen
    # And the count must still describe what a client actually receives.
    assert len(read_series(store, "s", NATIVE)) == seen[-1]


def test_a_zero_row_count_on_a_nonempty_full_is_distrusted(tmp_path):
    """Self-healing for manifests already written with `full.rows == 0`.

    The fix above stops the decay, but every manifest written while it was happening
    still claims zero, and the normal path believes the manifest. A non-empty `full`
    fragment with no rows in it cannot happen, so that combination is read as damage and
    the count re-derived -- which repairs the bucket on the next run instead of needing a
    pass over all 1,670 instruments.
    """
    store = LocalStore(tmp_path)
    deep = [bar(date(y, m, 1), f"{100 + m}")
            for y in range(2010, 2026) for m in range(1, 13)]
    seeded = write_variant(
        store, "s", NATIVE, deep + [bar(date(2026, 1, 2), "7")], boundary=2026
    )
    write_manifest(store, "s", symbol="S", native_currency="USD", price_unit="major",
                   source="test", variants={NATIVE: seeded})

    damaged = json.loads(store.get(key_manifest("s")))["variants"][NATIVE]
    assert damaged["full"]["isize"] > 0
    damaged["full"]["rows"] = 0

    summary, _, _ = update_variant(
        store, "s", NATIVE, [bar(date(2026, 1, 5), "8")], boundary=2026, stored=damaged,
    )
    assert summary.full_rows == len(deep), "should have re-derived, not believed the 0"
    assert summary.rows == len(deep) + 2
    assert summary.rows == len(read_series(store, "s", NATIVE))


def test_a_genuinely_empty_full_still_uses_the_manifest(tmp_path):
    """The guard must not re-read for an instrument whose history is all current-year.

    `rows: 0` is correct when `full` is empty -- a listing younger than the boundary, of
    which this universe has several. Treating that as damage would reinstate the whole
    read-the-series-every-night cost for exactly the instruments that need it least.
    """
    store = LocalStore(tmp_path)
    seeded = write_variant(store, "s", NATIVE, [bar(date(2026, 1, 2), "7")], boundary=2026)
    write_manifest(store, "s", symbol="S", native_currency="USD", price_unit="major",
                   source="test", variants={NATIVE: seeded})
    stored = json.loads(store.get(key_manifest("s")))["variants"][NATIVE]
    assert stored["full"]["rows"] == 0 and stored["full"]["isize"] == 0

    calls = []
    original = store.get

    def counting(key):
        calls.append(key)
        return original(key)

    store.get = counting  # type: ignore[method-assign]
    summary, _, _ = update_variant(
        store, "s", NATIVE, [bar(date(2026, 1, 5), "8")], boundary=2026, stored=stored,
    )
    assert summary.rows == 2
    assert not [k for k in calls if k.endswith("full.ndjson.z")], \
        f"re-read full for an empty series: {calls}"
