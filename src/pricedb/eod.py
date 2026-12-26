"""Daily EOD update.

The point of the full/recent split: a daily run rewrites only the current year's member
plus the manifest, so each instrument costs ~2 KB of writes instead of ~70 KB. `full` is
touched exactly once a year, when the calendar year rolls over.

The fetch window is several days wide rather than one day. GitHub cron is best-effort and
skips firings outright, so re-reading a few days makes a missed run self-healing and
idempotent (the upserts and the merge are both by trade date).
"""

from __future__ import annotations

import argparse
import json
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from .backfill import TARGET_CURRENCIES, build_rate_table, live_rows, load_universe
from .fx import RateTable, convert_series
from .history import (
    NATIVE,
    VariantSummary,
    decode_rows,
    inflate_fragments,
    key_manifest,
    key_series,
    rows_to_bars,
    split_by_year,
    write_manifest,
    write_variant,
)
from .models import DailyBar
from .normalise import is_fatal, normalise_bar, parse_source_currency, validate_series
from .sources.base import SourceError
from .sources.yahoo import YahooSource
from .storage import make_store
from .storage.base import ObjectStore

LOOKBACK_DAYS = 5


@dataclass
class EodResult:
    slug: str
    symbol: str
    status: str
    new_dates: list[str] = field(default_factory=list)
    bytes_written: int = 0
    rolled_year: bool = False
    # Earliest date the provider restated, when it did. A re-backfill of this
    # instrument is the fix; see `restated`.
    restated_from: str | None = None
    flags: list[str] = field(default_factory=list)
    error: str | None = None


def merge_bars(existing: list[DailyBar], incoming: list[DailyBar]) -> list[DailyBar]:
    """Incoming bars win per trade date; the result is sorted and deduplicated."""
    by_date = {b.trade_date: b for b in existing}
    by_date.update({b.trade_date: b for b in incoming})
    return [by_date[d] for d in sorted(by_date)]


# A re-fetched bar should match what is stored for the same date. Past this ratio it does
# not, and the provider has restated history behind us.
#
# 2% absorbs the rounding Yahoo does to its own float32 (347.87 comes back as
# 347.8699951171875) and the odd late correction to a single close. The smallest real
# restatement is a 1-for-20 reverse split at 20x, so there is no contest between them.
RESTATEMENT_TOLERANCE = Decimal("0.02")


def restated(existing: list[DailyBar], incoming: list[DailyBar]) -> list[date]:
    """Dates where a re-fetched close disagrees with the stored one.

    Yahoo back-adjusts its whole series when a split lands (see the module docstring in
    `sources/yahoo.py`), but EOD rewrites only the fetched window and leaves `full` alone
    for the rest of the year. So on the day of a split the series would splice new-scale
    bars onto old-scale ones -- a cliff that is an artefact of our own write strategy,
    not of the market.

    Comparing the overlap costs nothing: both sides are already in hand for the merge.
    Keying on the disagreement rather than on a split event also catches any other
    retroactive restatement, which is the more general bug and needs no second source.
    """
    stored = {b.trade_date: b for b in existing}
    out = []
    for bar in incoming:
        was = stored.get(bar.trade_date)
        if was is None or not was.close or not bar.close:
            continue
        drift = abs(bar.close - was.close) / was.close
        if drift > RESTATEMENT_TOLERANCE:
            out.append(bar.trade_date)
    return sorted(out)


def update_variant(
    store: ObjectStore, slug: str, currency: str, incoming: list[DailyBar], *,
    boundary: int, restatements: list[date] | None = None, stored: dict | None = None,
) -> tuple[VariantSummary, bool, int]:
    """Merge `incoming` into one variant, rewriting `recent` only where possible.

    Returns (summary, rolled_year, bytes_written). `full` is rewritten only when merged
    bars fall before the boundary year, which happens on the first run of a new year.

    `stored` is this variant's entry from the instrument's manifest, which the caller has
    already read. Given it, the normal path never touches `full` at all: row count, first
    date and the CRC the trailer needs all come from the manifest. Without it the job
    fetched and JSON-parsed the entire series every night -- 9.77M rows across four
    variants -- to learn a number it had already written down.
    """
    recent_body = store.get(key_series(slug, currency, "recent"))
    existing = rows_to_bars(decode_rows(inflate_fragments(recent_body))) if recent_body else []
    # Before the merge discards the old values: a sink rather than a fourth return
    # value, so the dozen existing call sites keep working.
    if restatements is not None:
        restatements.extend(restated(existing, incoming))
    merged = merge_bars(existing, incoming)

    to_full, to_recent = split_by_year(merged, boundary)
    written = 0
    rolled = False

    if to_full:
        # Year rollover: last year's bars must move out of recent and into full. The one
        # path that genuinely needs the whole series, and it runs once a year.
        full_body = store.get(key_series(slug, currency, "full"))
        full_bars = rows_to_bars(decode_rows(inflate_fragments(full_body))) if full_body else []
        combined = merge_bars(full_bars, to_full)
        summary = write_variant(store, slug, currency, combined + to_recent, boundary=boundary)
        written = summary.full_bytes + summary.recent_bytes
        rolled = True
        return summary, rolled, written

    # Normal path: rewrite the recent fragment alone, leave full untouched.
    from .history import CONTENT_TYPE, deflate_fragment, encode_rows

    recent_text = encode_rows(to_recent)
    body = deflate_fragment(recent_text)
    # Raw deflate carries no timestamp, so identical bars compress to identical bytes and an
    # unchanged variant can be recognised by comparison alone. The old body is already
    # in hand from the merge above, so this costs no extra request -- and it is what
    # makes the second daily pass nearly free: the catch-up exists for the venues Yahoo
    # publishes late, and writing the other ~1,400 instruments again to find out nothing
    # changed is what would have taken Class A from ~145k/month to ~283k.
    if recent_body is not None and body == recent_body:
        written = 0
    else:
        store.put(key_series(slug, currency, "recent"), body, content_type=CONTENT_TYPE)
        written = len(body)

    full = _full_facts(store, slug, currency, stored)
    first = date.fromisoformat(full["first_date"]) if full["first_date"] else (
        to_recent[0].trade_date if to_recent else None
    )
    summary = VariantSummary(
        currency=currency,
        rows=full["rows"] + len(to_recent),
        first_date=first,
        last_date=to_recent[-1].trade_date if to_recent else None,
        full_bytes=full["bytes"],
        recent_bytes=len(body),
        # Accumulating onto `full`'s stored CRC is what keeps the trailer correct without
        # reading the series back -- see the note in history.py.
        crc32=zlib.crc32(recent_text, full["crc32"]),
        isize=full["isize"] + len(recent_text),
        full_crc32=full["crc32"],
        full_isize=full["isize"],
        # Carry `full`'s row count back into the manifest. Omitting it let the field
        # default to 0, and because the NEXT run reads the count from the manifest
        # rather than from the fragment, the zero became the new truth: total `rows`
        # collapsed to the current year, and `x-rows` with it. One run looked fine --
        # it takes two to see it, which is why a single-run test missed it.
        full_rows=full["rows"],
    )
    return summary, rolled, written


def _full_facts(
    store: ObjectStore, slug: str, currency: str, stored: dict | None
) -> dict:
    """Row count, first date, size and CRC of the `full` fragment.

    From the manifest when it has them, which is the whole point of writing them. The
    fallback reads and parses the fragment, so it must stay rare: it fires only for a
    variant written before schema 2, and the next run records the facts and ends it.
    """
    part = (stored or {}).get("full") or {}
    # `rows: 0` alongside a non-empty fragment is impossible, and is the signature of the
    # manifests written while `full_rows` defaulted to zero. Distrusting it makes the
    # next run re-derive the count and record it, so the damage repairs itself rather
    # than needing a pass over every instrument -- at the cost of one full read per
    # variant, once.
    trustworthy = int(part.get("isize", 0)) == 0 or int(part.get("rows", 0)) > 0
    if "crc32" in part and "isize" in part and "rows" in part and trustworthy:
        return {
            "rows": int(part.get("rows", 0)),
            "first_date": (stored or {}).get("first_date"),
            "bytes": int(part.get("bytes", 0)),
            "crc32": int(part["crc32"]),
            "isize": int(part["isize"]),
        }

    body = store.get(key_series(slug, currency, "full"))
    if not body:
        return {"rows": 0, "first_date": None, "bytes": 0, "crc32": 0, "isize": 0}
    text = inflate_fragments(body)
    bars = rows_to_bars(decode_rows(text))
    return {
        "rows": len(bars),
        "first_date": bars[0].trade_date.isoformat() if bars else None,
        "bytes": len(body),
        "crc32": zlib.crc32(text),
        "isize": len(text),
    }



def last_closed_session(calendar: str | None, now: datetime) -> date | None:
    """The last session `calendar` has finished trading, or None when unknown.

    This is the reference a stale series is measured against, and it deliberately means
    *closed*, not merely *latest*: a session still in progress is one whose bar
    `drop_unfinished_sessions` would discard anyway, so expecting it would make every
    European instrument look stale on the 12:00 UTC pass and retry the whole venue.

    None means "no opinion" -- an unknown or missing calendar falls back to the newest
    date in the batch, exactly as `venue_is_open` returns None rather than False. Over-
    retrying costs one fetch; a wrong "up to date" hides a stale instrument for a day.
    """
    if not calendar:
        return None
    try:
        import exchange_calendars as xcals

        cal = xcals.get_calendar(calendar)
        # 14 days spans any national holiday run without scanning the whole calendar.
        sessions = cal.sessions_in_range(
            (now.date() - timedelta(days=14)).isoformat(), now.date().isoformat()
        )
        for session in reversed(list(sessions)):
            if cal.closes.loc[session] <= now:
                return session.date()
    except Exception:  # noqa: BLE001 - unknown code, or sessions not loaded for this date
        return None
    return None


def drop_unfinished_sessions(
    bars: list[DailyBar], calendar: str | None, *, now: datetime,
) -> tuple[list[DailyBar], int]:
    """Drop bars for a session that has not closed yet.

    Yahoo happily returns a bar for a day still in progress. Written to `recent` it
    becomes that day's *close* until a later run overwrites it, so the API would serve a
    half-formed intraday value as a settled figure. This is what blocks running EOD more
    than once a day, and the timing cannot be threaded around: Europe's closes land after
    07:28 UTC while European markets open at 08:00. So the window carries the guard.

    **Undecided means still open here, the opposite of `intraday.venue_is_open`'s
    convention, because the asymmetry of harm is reversed.** There, a wrong "closed"
    freezes an instrument forever, so unknown must mean refresh. Here, a wrong "closed"
    writes a provisional price, while a wrong "open" only defers the bar to the next run
    -- and the next run sees it as yesterday, so it lands anyway. Deferring is the benign
    error. That also means a stale `exchange_calendars` (4.13 ships sessions only to
    2027-12-17) degrades to "everything lands one run late", not to bad data.
    """
    today = now.date()
    if not any(b.trade_date >= today for b in bars):
        return bars, 0
    from .intraday import venue_is_open

    if venue_is_open(calendar, now) is False:
        return bars, 0          # session done; today's bar is final
    kept = [b for b in bars if b.trade_date < today]
    return kept, len(bars) - len(kept)


def update_one(
    row: dict[str, str], bars: list[DailyBar], source: YahooSource, table: RateTable,
    store: ObjectStore, *, boundary: int, declared_currency: str | None = None,
    now: datetime | None = None,
) -> EodResult:
    slug, symbol = row["slug"], row["yahoo_symbol"]
    now = now or datetime.now(UTC)
    res = EodResult(slug=slug, symbol=symbol, status="failed")
    if not bars:
        res.status = "no_data"
        return res

    manifest_body = store.get(key_manifest(slug))
    manifest = json.loads(manifest_body) if manifest_body else {}

    # Prefer the unit the backfill already reconciled; fall back to the seed (rule 7).
    currency = manifest.get("native_currency") or row["currency"].upper()
    unit = manifest.get("price_unit") or row["price_unit"]
    if declared_currency and (parsed := parse_source_currency(declared_currency)):
        if parsed.currency != currency or parsed.unit != unit:
            res.flags.append("unit_suspect")
            currency, unit = parsed.currency, parsed.unit

    bars, provisional = drop_unfinished_sessions(bars, row.get("calendar"), now=now)
    if provisional:
        res.flags.append(f"provisional:{provisional}")
    if not bars:
        res.status = "no_data"
        return res

    bars = [normalise_bar(b, unit) for b in bars]
    kept, rejections = validate_series(bars)
    if dropped := sum(1 for r in rejections if is_fatal(r.kind)):
        res.flags.append(f"dropped:{dropped}")
    if not kept:
        raise SourceError("all incoming rows rejected by validation")

    variants: dict[str, VariantSummary] = {}
    restatements: list[date] = []
    stored_variants = manifest.get("variants") or {}
    summary, rolled, written = update_variant(
        store, slug, NATIVE, kept, boundary=boundary, restatements=restatements,
        stored=stored_variants.get(NATIVE),
    )
    if restatements:
        # The provider rewrote history we already hold -- almost always a split, which
        # Yahoo applies backwards across the whole series. Our own write strategy only
        # refreshes the window, so the series is now spliced across two price scales and
        # a full re-backfill of this instrument is the remedy. Flagged, not silently
        # patched: rewriting every variant from here would turn one nightly job into a
        # backfill for as many instruments as happened to split that day.
        res.flags.append(f"restated:{len(restatements)}")
        res.restated_from = min(restatements).isoformat()
    variants[NATIVE] = summary
    res.rolled_year |= rolled
    res.bytes_written += written

    for target in TARGET_CURRENCIES:
        if target == currency:
            continue
        converted, _ = convert_series(kept, table, currency, target)
        if not converted:
            continue
        summary, rolled, written = update_variant(
            store, slug, target, converted, boundary=boundary,
            stored=stored_variants.get(target),
        )
        variants[target] = summary
        res.rolled_year |= rolled
        res.bytes_written += written

    write_manifest(
        store, slug, symbol=symbol, native_currency=currency, price_unit=unit,
        source=source.code, variants=variants,
    )
    res.status = "ok"
    res.new_dates = [b.trade_date.isoformat() for b in kept]
    return res


def backfilled_slugs(store: ObjectStore) -> set[str]:
    """Slugs that already have native history in the store.

    One LIST, not a HEAD per instrument. The EOD job updates an existing series; an
    instrument the backfill has not reached yet has nothing to append to, so including it
    costs a provider fetch and a write for no gain. Deriving the set from the store means
    the job widens itself as the backfill progresses, with no number to keep in step.
    """
    marker = "/" + key_series("", NATIVE, "full").rsplit("/", 1)[-1]
    return {
        obj.key[len("history/"):-len(marker)]
        for obj in store.list("history/")
        if obj.key.endswith(marker)
    }


DEFAULT_CONCURRENCY = 16


def _map_instruments(
    fn, rows: list[dict[str, str]], *, concurrency: int,
) -> list[EodResult]:
    """Apply `fn` to each instrument, up to `concurrency` at a time, in input order.

    The job is latency-bound, not CPU-bound: measured 19 Dec 2026, fetching all 1,646
    symbols took 104 seconds and the remaining 119 minutes were ~6,600 serial PUTs at
    ~1.1 s each. Threads are the right tool -- every worker sits in boto3's socket.

    Parallel *per instrument*, never per object. `update_one` writes an instrument's
    manifest last, after its data files, so an interrupted instrument has no manifest
    and is retried; splitting one instrument's writes across workers would break that.
    """
    if concurrency <= 1:
        return [fn(row) for row in rows]

    results: list[EodResult | None] = [None] * len(rows)
    done = 0
    step = max(1, len(rows) // 10)
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {pool.submit(fn, row): i for i, row in enumerate(rows)}
        for fut in as_completed(futures):
            i = futures[fut]
            results[i] = fut.result()
            done += 1
            if done % step == 0 or done == len(rows):
                print(f"  {done}/{len(rows)} instruments", flush=True)
    # fn swallows its own exceptions (rule 12), so no slot can still be None.
    return [r for r in results if r is not None]


def run(
    *, limit: int | None, store_root: str, lookback: int, boundary: int | None = None,
    dry_run: bool = False, only_backfilled: bool = True,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> list[EodResult]:
    rows = load_universe(limit=limit)
    rows, imported = live_rows(rows)
    if imported:
        print(f"eod: skipping {len(imported)} manually imported instrument(s) with no "
              f"provider series: {', '.join(sorted(imported))}")
    store = make_store(store_root)

    if only_backfilled:
        known = backfilled_slugs(store)
        skipped = len(rows) - len(known & {r["slug"] for r in rows})
        rows = [r for r in rows if r["slug"] in known]
        if skipped:
            print(f"eod: skipping {skipped} instrument(s) with no history yet "
                  "(pass --all to include them)")
        if not rows:
            print("eod: nothing backfilled yet, nothing to update")
            return []
    boundary = boundary or date.today().year
    end = date.today()
    start = end - timedelta(days=lookback)

    print(f"eod: {len(rows)} instruments, window {start}..{end}"
          + ("  [DRY RUN]" if dry_run else ""))

    source = YahooSource()
    # One calendar lookup per venue, not per instrument: 1,646 rows share 15 calendars.
    now = datetime.now(UTC)
    per_calendar = {
        cal: last_closed_session(cal, now)
        for cal in {r.get("calendar") or "" for r in rows}
    }
    expected_last = {
        r["yahoo_symbol"]: per_calendar.get(r.get("calendar") or "")
        for r in rows
    }
    expected_last = {k: v for k, v in expected_last.items() if v is not None}
    window = source.get_daily_window(
        [r["yahoo_symbol"] for r in rows], start=start, end=end,
        expected_last=expected_last,
    )
    fetched = sum(1 for v in window.values() if v)
    print(f"  fetched {fetched}/{len(rows)} symbols")
    behind = [
        r["yahoo_symbol"] for r in rows
        if (want := expected_last.get(r["yahoo_symbol"]))
        and (bars := window.get(r["yahoo_symbol"]))
        and max(b.trade_date for b in bars) < want
    ]
    if behind:
        # Survived its own retry, so the source genuinely has nothing newer. Visible in
        # the log and the summary rather than reported as success, which is what let 251
        # instruments go stale unnoticed on 19 Dec 2026.
        print(f"  WARNING: {len(behind)} symbol(s) still behind their venue's last "
              f"close after retry, e.g. {', '.join(sorted(behind)[:5])}")

    table = build_rate_table({r["currency"].upper() for r in rows})

    if dry_run:
        return [
            EodResult(row["slug"], row["yahoo_symbol"],
                      "would_update" if window.get(row["yahoo_symbol"]) else "no_data",
                      new_dates=[b.trade_date.isoformat()
                                 for b in window.get(row["yahoo_symbol"], [])])
            for row in rows
        ]

    def one(row: dict[str, str]) -> EodResult:
        try:
            return update_one(
                row, window.get(row["yahoo_symbol"], []), source, table, store,
                boundary=boundary,
            )
        except Exception as exc:          # rule 12
            return EodResult(row["slug"], row["yahoo_symbol"], "failed",
                             error=f"{type(exc).__name__}: {exc}")

    results = _map_instruments(one, rows, concurrency=concurrency)
    _write_summary(store, results, symbols_behind=len(behind))

    if restated_items := [r for r in results if r.restated_from]:
        slugs = " ".join(r.slug for r in restated_items)
        print(
            f"WARNING: {len(restated_items)} instrument(s) had history restated by the "
            f"source -- almost certainly a split. Their series now splices two price "
            f"scales and needs a re-backfill:\n"
            f"  gh workflow run backfill.yml -f no_resume=true -f slug=\"{slugs}\"",
            flush=True,
        )
        for r in restated_items:
            print(f"  {r.symbol} ({r.slug}) restated from {r.restated_from}", flush=True)

    return results


def _write_summary(
    store: ObjectStore, results: list[EodResult], *, symbols_behind: int = 0,
) -> None:
    ok = [r for r in results if r.status == "ok"]
    payload = {
        "job": "eod",
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "status": "ok" if all(r.status in ("ok", "no_data") for r in results) else "partial",
        "items_ok": len(ok),
        "items_failed": sum(1 for r in results if r.status == "failed"),
        "items_no_data": sum(1 for r in results if r.status == "no_data"),
        "bytes_written": sum(r.bytes_written for r in ok),
        "year_rollovers": sum(1 for r in ok if r.rolled_year),
        # Bars held back because the session had not closed. A nonzero count on the
        # 23:00 firing would mean a venue is trading later than its calendar says.
        # Symbols the source had nothing newer for, even after an individual retry.
        # Not a failure -- the job did everything it could -- but not success either,
        # so it is recorded rather than averaged away into `items_ok`.
        "symbols_behind_venue_close": symbols_behind,
        "items_with_provisional_bars": sum(
            1 for r in results if any(f.startswith("provisional:") for f in r.flags)
        ),
        # Instruments whose stored history the provider has rewritten behind us, almost
        # always a split applied backwards. Each needs a re-backfill: EOD refreshes only
        # the window, so the series is spliced across two price scales until it gets one.
        "restated": [
            {"slug": r.slug, "symbol": r.symbol, "from": r.restated_from}
            for r in results if r.restated_from
        ],
        "failures": [{"slug": r.slug, "error": r.error}
                     for r in results if r.status == "failed"],
    }
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    store.put(f"jobs/eod/{stamp}.json", json.dumps(payload, indent=1).encode(),
              content_type="application/json")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--store", default=".data/r2",
                    help='filesystem path, or "r2" to use the bucket from the environment')
    ap.add_argument("--lookback", type=int, default=LOOKBACK_DAYS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", dest="only_backfilled", action="store_false",
                    help="include instruments with no history in the store yet")
    ap.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY,
                    help="instruments written at once; 1 restores serial behaviour")
    args = ap.parse_args()
    if args.concurrency < 1:
        ap.error("--concurrency must be at least 1")

    results = run(limit=args.limit, store_root=args.store, lookback=args.lookback,
                  dry_run=args.dry_run, only_backfilled=args.only_backfilled,
                  concurrency=args.concurrency)
    ok = [r for r in results if r.status == "ok"]
    print(f"\n{'=' * 60}")
    print(f"ok {len(ok)}  no_data {sum(1 for r in results if r.status == 'no_data')}  "
          f"failed {sum(1 for r in results if r.status == 'failed')}  "
          f"would_update {sum(1 for r in results if r.status == 'would_update')}")
    if ok:
        total = sum(r.bytes_written for r in ok)
        print(f"bytes written {total:,} ({total / len(ok):,.0f} per instrument)")
        if rolls := sum(1 for r in ok if r.rolled_year):
            print(f"year rollovers (full rewritten): {rolls}")
    if held := sum(1 for r in results if any(f.startswith("provisional:") for f in r.flags)):
        print(f"held back {held} instrument(s) with a session still open")
    for r in results:
        if r.status == "failed":
            print(f"  FAIL {r.symbol}: {r.error}")


if __name__ == "__main__":
    main()
