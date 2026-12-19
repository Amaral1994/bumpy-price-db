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
from .normalise import is_fatal, normalise_bar, validate_series
from .sources.base import SourceError, TemporarySourceError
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


def backfill_one(
    row: dict[str, str], source: YahooSource, table: RateTable, store: ObjectStore,
    *, boundary: int,
) -> ItemResult:
    slug, symbol = row["slug"], row["yahoo_symbol"]
    res = ItemResult(slug=slug, symbol=symbol, status="failed")

    bars = source.get_daily_history(symbol)
    if not bars:
        raise SourceError("empty history")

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
    pace: float, boundary: int | None = None,
) -> list[ItemResult]:
    rows = load_universe(limit=limit, slugs=slugs)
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

    source = YahooSource()
    results: list[ItemResult] = []
    started = time.time()

    for i, row in enumerate(rows, 1):
        slug = row["slug"]
        if resume and slug in done:
            results.append(ItemResult(slug=slug, symbol=row["yahoo_symbol"], status="skipped"))
            continue
        try:
            res = backfill_one(row, source, table, store, boundary=boundary)
        except TemporarySourceError as exc:
            res = ItemResult(slug, row["yahoo_symbol"], "failed", error=f"temporary: {exc}")
        except (SourceError, Exception) as exc:   # rule 12: never abort the run
            res = ItemResult(slug, row["yahoo_symbol"], "failed",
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
    args = ap.parse_args()

    results = run(limit=args.limit, store_root=args.store, resume=args.resume,
                  slugs=set(args.slug) if args.slug else None, pace=args.pace)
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
