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
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from .backfill import TARGET_CURRENCIES, build_rate_table, load_universe
from .fx import RateTable, convert_series
from .history import (
    NATIVE,
    VariantSummary,
    decode_rows,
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
    flags: list[str] = field(default_factory=list)
    error: str | None = None


def merge_bars(existing: list[DailyBar], incoming: list[DailyBar]) -> list[DailyBar]:
    """Incoming bars win per trade date; the result is sorted and deduplicated."""
    by_date = {b.trade_date: b for b in existing}
    by_date.update({b.trade_date: b for b in incoming})
    return [by_date[d] for d in sorted(by_date)]


def update_variant(
    store: ObjectStore, slug: str, currency: str, incoming: list[DailyBar], *, boundary: int
) -> tuple[VariantSummary, bool, int]:
    """Merge `incoming` into one variant, rewriting `recent` only where possible.

    Returns (summary, rolled_year, bytes_written). `full` is rewritten only when merged
    bars fall before the boundary year, which happens on the first run of a new year.
    """
    recent_body = store.get(key_series(slug, currency, "recent"))
    existing = rows_to_bars(decode_rows(_gunzip(recent_body))) if recent_body else []
    merged = merge_bars(existing, incoming)

    to_full, to_recent = split_by_year(merged, boundary)
    written = 0
    rolled = False

    if to_full:
        # Year rollover: last year's bars must move out of recent and into full.
        full_body = store.get(key_series(slug, currency, "full"))
        full_bars = rows_to_bars(decode_rows(_gunzip(full_body))) if full_body else []
        combined = merge_bars(full_bars, to_full)
        summary = write_variant(store, slug, currency, combined + to_recent, boundary=boundary)
        written = summary.full_bytes + summary.recent_bytes
        rolled = True
        return summary, rolled, written

    # Normal path: rewrite the recent member alone, leave full untouched.
    from .history import CONTENT_TYPE, encode_rows, gzip_bytes

    body = gzip_bytes(encode_rows(to_recent))
    store.put(
        key_series(slug, currency, "recent"), body,
        content_type=CONTENT_TYPE, content_encoding="gzip",
    )
    written = len(body)

    full_body = store.get(key_series(slug, currency, "full"))
    full_rows = len(decode_rows(_gunzip(full_body))) if full_body else 0
    first = (
        rows_to_bars(decode_rows(_gunzip(full_body)))[0].trade_date
        if full_rows
        else (to_recent[0].trade_date if to_recent else None)
    )
    summary = VariantSummary(
        currency=currency,
        rows=full_rows + len(to_recent),
        first_date=first,
        last_date=to_recent[-1].trade_date if to_recent else None,
        full_bytes=len(full_body) if full_body else 0,
        recent_bytes=len(body),
    )
    return summary, rolled, written


def _gunzip(body: bytes | None) -> bytes:
    import gzip

    return gzip.decompress(body) if body else b""


def update_one(
    row: dict[str, str], bars: list[DailyBar], source: YahooSource, table: RateTable,
    store: ObjectStore, *, boundary: int, declared_currency: str | None = None,
) -> EodResult:
    slug, symbol = row["slug"], row["yahoo_symbol"]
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

    bars = [normalise_bar(b, unit) for b in bars]
    kept, rejections = validate_series(bars)
    if dropped := sum(1 for r in rejections if is_fatal(r.kind)):
        res.flags.append(f"dropped:{dropped}")
    if not kept:
        raise SourceError("all incoming rows rejected by validation")

    variants: dict[str, VariantSummary] = {}
    summary, rolled, written = update_variant(store, slug, NATIVE, kept, boundary=boundary)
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
            store, slug, target, converted, boundary=boundary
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


def run(
    *, limit: int | None, store_root: str, lookback: int, boundary: int | None = None,
    dry_run: bool = False, only_backfilled: bool = True,
) -> list[EodResult]:
    rows = load_universe(limit=limit)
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
    window = source.get_daily_window([r["yahoo_symbol"] for r in rows], start=start, end=end)
    fetched = sum(1 for v in window.values() if v)
    print(f"  fetched {fetched}/{len(rows)} symbols")

    table = build_rate_table({r["currency"].upper() for r in rows})

    results: list[EodResult] = []
    for row in rows:
        bars = window.get(row["yahoo_symbol"], [])
        if dry_run:
            results.append(
                EodResult(row["slug"], row["yahoo_symbol"],
                          "would_update" if bars else "no_data",
                          new_dates=[b.trade_date.isoformat() for b in bars])
            )
            continue
        try:
            results.append(update_one(row, bars, source, table, store, boundary=boundary))
        except Exception as exc:          # rule 12
            results.append(EodResult(row["slug"], row["yahoo_symbol"], "failed",
                                     error=f"{type(exc).__name__}: {exc}"))

    if not dry_run:
        _write_summary(store, results)
    return results


def _write_summary(store: ObjectStore, results: list[EodResult]) -> None:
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
    args = ap.parse_args()

    results = run(limit=args.limit, store_root=args.store, lookback=args.lookback,
                  dry_run=args.dry_run, only_backfilled=args.only_backfilled)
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
    for r in results:
        if r.status == "failed":
            print(f"  FAIL {r.symbol}: {r.error}")


if __name__ == "__main__":
    main()
