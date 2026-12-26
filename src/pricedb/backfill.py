"""Backfill: full daily history into the object store, plus the hot slice for Postgres.

Resumable and idempotent (BRIEF.md §7). Per-instrument failures are recorded and the run
continues — rule 12: one failing ticker never fails the job.

Order of operations matters and is not negotiable:

    fetch -> reconcile unit -> normalise to major unit -> validate -> convert -> write

Rule 7: normalisation precedes conversion. Converting pence as though it were pounds
makes every LSE price 100x wrong in all three converted variants at once.

    PYTHONPATH=src python -m pricedb.backfill --limit 50 --store .data/r2
"""

from __future__ import annotations

import argparse
import csv
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from .fx import RateTable, convert_series
from .history import NATIVE, VariantSummary, key_manifest, write_manifest, write_variant
from .models import DailyBar
from .normalise import is_fatal, normalise_bar, validate_series
from .sources.base import SourceError, TemporarySourceError
from .sources.csvfile import CsvSource
from .sources.frankfurter import FrankfurterFx
from .sources.yahoo import YahooSource
from .storage import make_store
from .storage.base import ObjectStore

SEED = Path("seed/universe.csv")
STATE = Path(".cache/backfill_state.json")
TARGET_CURRENCIES = ("USD", "EUR", "GBP")


@dataclass
class ItemResult:
    slug: str
    symbol: str
    status: str                       # ok | failed | skipped
    rows: int = 0
    variants: dict[str, int] = field(default_factory=dict)
    first_date: str | None = None
    last_date: str | None = None
    bytes_written: int = 0
    unit_corrected: str | None = None
    flags: list[str] = field(default_factory=list)
    error: str | None = None
    # Individual rule-6 findings, shaped like data_flags rows so they can be loaded
    # straight into Postgres once a database exists.
    flag_rows: list[dict] = field(default_factory=list, repr=False)


def load_universe(path: Path = SEED, *, limit: int | None = None,
                  slugs: set[str] | None = None) -> list[dict[str, str]]:
    with path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    if slugs:
        rows = [r for r in rows if r["slug"] in slugs]
    # Deterministic order so --limit means the same set on every run.
    rows.sort(key=lambda r: r["slug"])
    return rows[:limit] if limit else rows


def live_rows(rows: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[str]]:
    """Split off instruments that have no provider series to refresh.

    An empty `yahoo_symbol` means Yahoo has nothing usable for this listing -- not that
    the instrument is unknown. IRDM is the case that forced this: Yahoo still answers for
    the ticker, but only with MONTHLY bars dressed as a daily series, so its history came
    from a manual CSV import instead. Letting EOD fetch it nightly would mean asking the
    one provider we know is wrong about it, forever, and risking a bogus bar landing in a
    series that is finished and correct.

    The backfill does NOT use this: a CSV import is keyed by `symbol`, not by the Yahoo
    mapping column, so a blank mapping is exactly right there too.
    """
    live = [r for r in rows if (r.get("yahoo_symbol") or "").strip()]
    imported = [r["slug"] for r in rows if not (r.get("yahoo_symbol") or "").strip()]
    return live, imported


def _load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {}


def _save_state(state: dict) -> None:
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=0, sort_keys=True))


def build_rate_table(currencies: set[str]) -> RateTable:
    """EUR-base rates covering every native and target currency in the run."""
    fx = FrankfurterFx()
    needed = sorted((currencies | set(TARGET_CURRENCIES)) - {"EUR"})
    rates = []
    for ccy in needed:
        try:
            rates.extend(fx.get_history(ccy))
        except SourceError as exc:
            print(f"  ! FX EUR->{ccy} unavailable: {exc}")
    return RateTable(rates)


# Earliest trustworthy trade date, per instrument. Below this the source's series is not
# merely noisy but on the wrong scale, so the rows are dropped at write time rather than
# stored and flagged.
#
# **This is a product decision, not validation.** Rule 6 says never overwrite good data
# and flag a >50% move for review instead of guessing -- and that is still what happens
# everywhere else. These twelve are the cases where review happened and concluded the
# rows are not data. Measured 19 Dec 2026 across all 246 XLON instruments:
#
#   * 115 carry pre-1999 history, 267,712 rows between them, with 282 day-over-day moves
#     >50% before 1999 against 25 after. Only 15 instruments were affected at all, and
#     COA, ULVR and BA held 91% of every bad point -- so blanket truncation of pre-1999
#     LSE history would have discarded a quarter of a million good rows to fix 282.
#   * The breakage is a *scale* error, not a price: ULVR oscillates ~52x between adjacent
#     days, including a print on 1990-01-01, a UK bank holiday when the LSE was shut.
#   * **`adj_close` jumps identically to `close` at every one of these points.** A real
#     split moves the raw close and leaves the adjusted series continuous, so that test
#     is what separates a corporate action from corruption -- and no split was found.
#   * Only moves that are extreme (>2.5x or <0.4x) or that reverse within three sessions
#     are treated as corruption. A moderate one-way move that holds is plausible price
#     action, which is why `BTRW`, `GDWN` and `PAG` get no floor despite appearing in the
#     first count, and why COA 2000-09-08, HILS 1992-02-25 and KGF 1995-03-29 survive --
#     flagged under rule 6, as intended.
#
# Total cost: 14,304 rows of 9.77M (0.15%). Keyed by slug, which is immutable (rule 4);
# `check_floors` asserts every key still exists so a stale entry fails loudly instead of
# quietly doing nothing -- the mistake YAHOO_OVERRIDES in the CSV would have made.
#
# IRDM (added 26 Dec 2026) is a floor for a **different reason**, and the distinction
# matters: those rows are not corrupt, they belong to another company. Iridium's listing
# began life as GHL Acquisition Corp, a SPAC, and only became Iridium on 2009-09-29 --
# before which the "price" is a cash trust, pinned between $8.80 and $9.92 for 17 months
# and then gapping from $10.70 to open at $12 on the merger. The data-quality split is
# exact and independent of that argument: of 4,718 rows, **every one** of the 67
# zero-volume rows, 9 rows dated on days the XNAS calendar says the market was shut
# (Good Friday, 4 July, Thanksgiving, Christmas) and 116 flat-OHLC filler rows falls
# before the merger, and the 4,331 rows after it have none of any kind.
HISTORY_FLOOR: dict[str, date] = {
    "bbg000c0m876-xlon": date(1999, 5, 5),   # ULVR  104 bad points, drops 2,828 rows
    "bbg000bf7w87-xlon": date(1998, 7, 30),   # SVS     1 bad points, drops 2,616 rows
    "bbg000bd7jf3-xlon": date(1998, 6, 4),   # COA   112 bad points, drops 2,589 rows
    "bbg000bd5t18-xlon": date(1998, 5, 6),   # BA     34 bad points, drops 2,568 rows
    "bbg000bdblh1-xlon": date(1995, 3, 31),   # VSVS    3 bad points, drops 1,760 rows
    "bbg000bdlkz2-xlon": date(1990, 1, 3),   # HILS    2 bad points, drops 393 rows
    "bbg000bf1h40-xlon": date(1990, 1, 3),   # SGRO    1 bad points, drops 393 rows
    "bbg000bkh1g4-xlon": date(1990, 1, 3),   # KGF     1 bad points, drops 393 rows
    "bbg000bs6936-xlon": date(1989, 6, 20),   # DGE     1 bad points, drops 295 rows
    "bbg0149n4yb9-xlon": date(1997, 7, 2),   # SHEL    1 bad points, drops 219 rows
    "bbg000bf33f7-xlon": date(1989, 1, 27),   # TATE    1 bad points, drops 150 rows
    "bbg000bzt267-xlon": date(1990, 4, 28),   # PNN     3 bad points, drops 100 rows
    # Not corruption: a predecessor entity. See the note above.
    "bbg001t21jt7-xnas": date(2009, 9, 29),   # IRDM  GHL Acquisition Corp before this
    # The same shape one week later, from a different provider. Kibot's unadjusted and
    # split-adjusted variants both start 2020-10-06; the fully adjusted one starts
    # 2021-07-01, and the 169 rows between are **Holicity**, the SPAC that became Astra
    # Space on 30 June 2021. Measured 26 Dec 2026: those rows carry split-adjusted closes
    # from 146.25 to 318.75 -- so they are NOT the flat cash trust an earlier note here
    # claimed, they are a SPAC trading up into its merger, which is more plausible and
    # therefore worse. Under Astra's identity they would read as a 2020 share price.
    "astr-xnas": date(2021, 7, 1),   # ASTR  Holicity Inc. before this
}


#: Listings whose series is COMPLETE: they stopped trading, so `last_date` is final and
#: will never advance. Still served -- `is_delisted` is a label, unlike `is_active`, which
#: is the anon RLS policy and removes a row from the public API altogether (0010/0011).
#:
#: Declared here rather than set by a migration because a migration runs before `loaddb`
#: creates the row, so `update ... where slug = ...` would match **nothing** and say so
#: only by printing a 0 nobody reads. Applied on every load instead, which is idempotent
#: and order-independent.
DELISTED_SLUGS: frozenset[str] = frozenset({
    "bbg001t21jt7-xnas",   # IRDM  Iridium, taken private 2026
    "astr-xnas",           # ASTR  Astra Space, delisted 2024-07-17
})


def check_floors(rows: list[dict[str, str]]) -> None:
    """Fail if a floor names a slug the universe no longer has."""
    unknown = set(HISTORY_FLOOR) - {r["slug"] for r in rows}
    if unknown:
        raise SystemExit(
            f"HISTORY_FLOOR names {len(unknown)} slug(s) not in the universe: "
            + ", ".join(sorted(unknown))
        )


def apply_floor(slug: str, bars: list[DailyBar]) -> tuple[list[DailyBar], int]:
    """Drop bars before this instrument's floor. Returns (kept, dropped)."""
    floor = HISTORY_FLOOR.get(slug)
    if not floor:
        return bars, 0
    kept = [b for b in bars if b.trade_date >= floor]
    return kept, len(bars) - len(kept)

def _symbol(source: object, row: dict[str, str]) -> str:
    return row[getattr(source, "symbol_column", "yahoo_symbol")]


def backfill_one(
    row: dict[str, str], source: YahooSource, table: RateTable, store: ObjectStore,
    *, boundary: int,
) -> ItemResult:
    # Which seed column names this instrument at this source. Yahoo has its own symbol
    # mapping (rule 4: mapping columns only); a CSV import is keyed by the canonical
    # ticker, because that is what the exported file is named after.
    slug = row["slug"]
    symbol = row[getattr(source, "symbol_column", "yahoo_symbol")]
    res = ItemResult(slug=slug, symbol=symbol, status="failed")

    bars = source.get_daily_history(symbol)
    if not bars:
        raise SourceError("empty history")

    bars, truncated = apply_floor(slug, bars)
    if truncated:
        # Recorded, not silent: a shorter series than the source offers is a decision
        # someone has to be able to find again.
        res.flags.append(f"pre_floor_truncated:{truncated}")
    if not bars:
        raise SourceError("history entirely before the trust floor")

    # --- rule 7: the source describes its own numbers; the seed is only a default ---
    seed_currency = row["currency"].upper()
    seed_unit = row["price_unit"]
    declared = source.get_source_currency(symbol)
    currency, unit = seed_currency, seed_unit
    if declared:
        currency, unit = declared.currency, declared.unit
        if declared.unit != seed_unit or declared.currency != seed_currency:
            res.unit_corrected = f"{seed_currency}/{seed_unit} -> {currency}/{unit}"
            # A unit disagreement is a convention difference on the same security, and
            # taking the source's answer is what stops GBp being read as GBP. A *currency*
            # disagreement is a different claim: measured on IHG.L and CPG.L, Yahoo serves
            # the US ADR's USD series under the .L ticker, so the prices are consistent but
            # belong to another listing. Flagged separately so it can be found.
            res.flags.append(
                "currency_mismatch" if declared.currency != seed_currency else "unit_suspect"
            )

    bars = [normalise_bar(b, unit) for b in bars]

    kept, rejections = validate_series(bars)
    res.flag_rows = [
        {"slug": slug, "trade_date": str(r.trade_date), "kind": r.kind,
         "detail": r.detail, "dropped": is_fatal(r.kind)}
        for r in rejections
    ]
    if res.unit_corrected:
        res.flag_rows.append(
            {"slug": slug, "trade_date": None,
             "kind": "currency_mismatch" if "currency_mismatch" in res.flags
                     else "unit_suspect",
             "detail": res.unit_corrected, "dropped": False}
        )
    dropped = sum(1 for r in rejections if is_fatal(r.kind))
    if dropped:
        res.flags.append(f"dropped:{dropped}")
    jumps = sum(1 for r in rejections if not is_fatal(r.kind))
    if jumps:
        res.flags.append(f"jump_gt_50pct:{jumps}")
    if not kept:
        raise SourceError(f"all {len(bars)} rows rejected by validation")

    # A missing adjusted close means the provider's adjustment was unusable. Worth
    # surfacing: it makes total-return charts wrong without making prices wrong.
    missing_adj = sum(1 for b in kept if b.adj_close is None)
    if missing_adj:
        res.flags.append(f"no_adj_close:{missing_adj}")
        res.flag_rows.append(
            {"slug": slug, "trade_date": None, "kind": "no_adj_close",
             "detail": f"adj_close unusable on {missing_adj}/{len(kept)} rows",
             "dropped": False}
        )

    variants: dict[str, VariantSummary] = {
        NATIVE: write_variant(store, slug, NATIVE, kept, boundary=boundary)
    }
    for target in TARGET_CURRENCIES:
        if target == currency:
            continue          # the native file already serves this currency
        converted, skipped = convert_series(kept, table, currency, target)
        if not converted:
            res.flags.append(f"no_fx:{target}")
            continue
        if skipped:
            res.flags.append(f"{target}_truncated:{len(skipped)}")
        variants[target] = write_variant(store, slug, target, converted, boundary=boundary)

    write_manifest(
        store, slug, symbol=symbol, native_currency=currency, price_unit=unit,
        source=source.code, variants=variants,
    )

    res.status = "ok"
    res.rows = len(kept)
    res.variants = {k: v.rows for k, v in variants.items()}
    res.first_date = kept[0].trade_date.isoformat()
    res.last_date = kept[-1].trade_date.isoformat()
    res.bytes_written = sum(v.full_bytes + v.recent_bytes for v in variants.values())
    return res


def completed_slugs(store: ObjectStore) -> set[str]:
    """Slugs already fully written, derived from the store rather than from local state.

    The manifest is written last, after every currency variant, so its presence means the
    instrument finished -- a partially written one has no manifest and is retried.

    This is what makes resume work in CI at all. The state file lives in .cache/, which is
    ephemeral on a GitHub runner, so every scheduled run started from scratch no matter
    what the workflow claimed. One LIST (Class B, 10M/month) fixes it, and the same trick
    already backs eod.backfilled_slugs.
    """
    marker = "/" + key_manifest("").rsplit("/", 1)[-1]
    return {
        obj.key[len("history/"):-len(marker)]
        for obj in store.list("history/")
        if obj.key.endswith(marker)
    }


def run(
    *, limit: int | None, store_root: str, resume: bool, slugs: set[str] | None,
    pace: float, boundary: int | None = None, csv_dir: str | None = None,
    kibot_archive: str | None = None,
) -> list[ItemResult]:
    rows = load_universe(limit=limit, slugs=slugs)
    # Checked against the whole universe, not the filtered rows: a --slug run must still
    # notice a floor whose instrument has gone.
    check_floors(load_universe())
    if not rows:
        print("nothing to do")
        return []

    store = make_store(store_root)
    boundary = boundary or date.today().year
    state = _load_state() if resume else {}
    done: set[str] = set()
    if resume:
        done = completed_slugs(store)
        local = {s for s, v in state.items() if v.get("status") == "ok"}
        done |= local
        print(f"resume: {len(done)} instrument(s) already complete in {store_root}")

    print(f"backfill: {len(rows)} instruments -> {store_root} (boundary year {boundary})")
    print("fetching FX history")
    table = build_rate_table({r["currency"].upper() for r in rows})
    print(f"  rate table covers {sorted(table.currencies)}")

    # A CSV import is the same pipeline with a different adapter (rule 3): the series
    # is still normalised, validated, FX-converted and written to R2 identically, and
    # every row still records where it came from (rule 5).
    if csv_dir and kibot_archive:
        raise SystemExit("--csv-dir and --kibot-archive are alternatives, not both")
    if kibot_archive:
        # Reads bytes already on disk; makes no Kibot request. A *pull* may only run
        # locally (the licence scope is two computers, which CI runners are not), and
        # keeping the reader in its own class is what stops a backfill from becoming one.
        from .sources.kibotarchive import KibotArchiveSource
        source = KibotArchiveSource(make_store(kibot_archive))
        print(f"source: Kibot archive at {kibot_archive} (no request is made)")
    elif csv_dir:
        source = CsvSource(csv_dir)
        print(f"source: manual CSV import from {csv_dir}")
    else:
        source = YahooSource()
    results: list[ItemResult] = []
    started = time.time()

    for i, row in enumerate(rows, 1):
        slug = row["slug"]
        if resume and slug in done:
            results.append(
                ItemResult(slug=slug, symbol=_symbol(source, row), status="skipped")
            )
            continue
        try:
            res = backfill_one(row, source, table, store, boundary=boundary)
        except TemporarySourceError as exc:
            res = ItemResult(slug, _symbol(source, row), "failed", error=f"temporary: {exc}")
        except (SourceError, Exception) as exc:   # rule 12: never abort the run
            res = ItemResult(slug, _symbol(source, row), "failed",
                             error=f"{type(exc).__name__}: {exc}")

        results.append(res)
        state[slug] = {"status": res.status, "rows": res.rows, "last_date": res.last_date,
                       "error": res.error}
        _save_state(state)

        mark = "ok " if res.status == "ok" else "FAIL"
        extra = f" {','.join(res.flags)}" if res.flags else ""
        print(f"  [{i:3}/{len(rows)}] {mark} {res.symbol:12} rows={res.rows:6} "
              f"variants={len(res.variants)}{extra}"
              + (f" :: {res.error}" if res.error else ""))
        if pace:
            time.sleep(pace)

    _write_run_summary(store, results, elapsed=time.time() - started)
    return results


def _write_run_summary(store: ObjectStore, results: list[ItemResult], *, elapsed: float) -> None:
    """Stand-in for the job_runs row until a database exists (rule 12)."""
    ok = [r for r in results if r.status == "ok"]
    failed = [r for r in results if r.status == "failed"]
    payload = {
        "job": "backfill",
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "elapsed_seconds": round(elapsed, 1),
        "status": "ok" if not failed else ("partial" if ok else "failed"),
        "items_ok": len(ok),
        "items_failed": len(failed),
        "items_skipped": sum(1 for r in results if r.status == "skipped"),
        "rows_written": sum(r.rows for r in ok),
        "bytes_written": sum(r.bytes_written for r in ok),
        "unit_corrections": [r.unit_corrected for r in ok if r.unit_corrected],
        "failures": [{"slug": r.slug, "error": r.error} for r in failed],
        "items": [asdict(r) for r in results],
    }
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    store.put(f"jobs/backfill/{stamp}.json",
              json.dumps(payload, indent=1).encode(), content_type="application/json")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--store", default=".data/r2",
                    help='filesystem path, or "r2" to use the bucket from the environment')
    ap.add_argument("--slug", action="append", help="backfill specific slugs only")
    ap.add_argument("--no-resume", dest="resume", action="store_false",
                    help="re-fetch instruments already marked ok")
    ap.add_argument("--pace", type=float, default=0.0, help="seconds between instruments")
    ap.add_argument("--csv-dir",
                    help="import from {dir}/{symbol}.csv instead of fetching from Yahoo")
    ap.add_argument("--kibot-archive",
                    help="import from an existing pricedb.archive store (no request is "
                         "made); a filesystem path, or \"r2-raw\" for the private bucket")
    args = ap.parse_args()

    results = run(limit=args.limit, store_root=args.store, resume=args.resume,
                  slugs=set(args.slug) if args.slug else None, pace=args.pace,
                  csv_dir=args.csv_dir, kibot_archive=args.kibot_archive)
    if not results:
        return

    ok = [r for r in results if r.status == "ok"]
    failed = [r for r in results if r.status == "failed"]
    print(f"\n{'=' * 64}")
    print(f"ok {len(ok)}  failed {len(failed)}  skipped "
          f"{sum(1 for r in results if r.status == 'skipped')}")
    print(f"rows {sum(r.rows for r in ok):,}  bytes {sum(r.bytes_written for r in ok):,}")
    if corr := [r for r in ok if r.unit_corrected]:
        print(f"\nunit corrections ({len(corr)}) — seed price_unit was wrong:")
        for r in corr:
            print(f"  {r.symbol:12} {r.unit_corrected}")
    if failed:
        print(f"\nfailures ({len(failed)}):")
        for r in failed[:10]:
            print(f"  {r.symbol:12} {r.error}")


if __name__ == "__main__":
    main()
