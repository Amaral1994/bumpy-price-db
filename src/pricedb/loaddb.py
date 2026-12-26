"""Load the hot slice from the object store into Postgres.

R2 is the system of record (rule 8); this fills the small, recent window the API serves
from Postgres. It reads what the backfill and EOD jobs already wrote rather than calling
any provider, so it is cheap, repeatable, and cannot introduce a different view of the
data than the one in R2.

Everything is an upsert keyed on the natural key, so re-running is a no-op -- which is
what makes it safe to run after any backfill, and what rule 12 asks for when one
instrument fails.

    python -m pricedb.loaddb --store .data/r2 --limit 50
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

from . import db
from .backfill import DELISTED_SLUGS, TARGET_CURRENCIES, load_universe
from .history import read_series, rows_to_bars
from .sources.base import SourceError
from .sources.frankfurter import FrankfurterFx
from .storage import ObjectStore, make_store

NATIVE = "native"
PRICE_SOURCE = "yahoo"
FX_SOURCE = "frankfurter"


@dataclass(slots=True)
class LoadResult:
    slug: str
    status: str = "ok"
    bars: int = 0
    flags: int = 0
    error: str | None = None


@dataclass(slots=True)
class LoadSummary:
    instruments: int = 0
    daily_rows: int = 0
    quotes: int = 0
    flags: int = 0
    fx_rows: int = 0
    failures: list[str] = field(default_factory=list)
    results: list[LoadResult] = field(default_factory=list)


def latest_backfill_flags(store: ObjectStore) -> dict[str, list[dict]]:
    """Collect per-slug flag rows from the backfill summaries already in the store.

    The summaries carry `flag_rows` shaped for data_flags. Later runs win, so a reload
    after a re-backfill reflects the most recent view of each instrument.
    """
    summaries = sorted(store.list("jobs/backfill/"), key=lambda o: o.key)
    flags: dict[str, list[dict]] = {}
    for obj in summaries:
        if not obj.key.endswith(".json"):
            continue
        body = store.get(obj.key)
        if not body:
            continue
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            continue
        for item in payload.get("items", []):
            if item.get("status") == "ok":
                flags[item["slug"]] = item.get("flag_rows") or []
    return flags


def load_one(
    cur,
    store: ObjectStore,
    slug: str,
    instrument_id: int,
    source_id: int,
    *,
    cutoff: date,
    flags: list[dict],
) -> LoadResult:
    rows = read_series(store, slug, NATIVE)
    if not rows:
        return LoadResult(slug, status="skipped")

    bars = rows_to_bars(rows, source=PRICE_SOURCE)
    written = db.write_daily(cur, db.daily_rows(instrument_id, bars, source_id, cutoff=cutoff))

    # first_date comes from the whole series, not the hot slice: it is what the API
    # advertises as the start of available history, and that history lives in R2.
    db.update_date_range(cur, instrument_id, bars[0].trade_date, bars[-1].trade_date)

    prev_close = bars[-2].close if len(bars) > 1 else None
    db.write_latest_quote(
        cur, instrument_id, bars[-1], source_id, prev_close=prev_close, market_state="closed"
    )

    return LoadResult(slug, bars=written, flags=db.replace_flags(cur, instrument_id, flags))


def load_fx(cur, source_id: int, currencies: set[str], *, cutoff: date) -> int:
    """Persist the EUR-base series Frankfurter publishes, for the hot window only.

    One request per quote currency, as the API is shaped. A currency that fails is
    skipped rather than failing the job (rule 12); the R2 variants already hold the
    converted history, so this table is a convenience for the API, not the source.
    """
    source = FrankfurterFx()
    needed = sorted((currencies | set(TARGET_CURRENCIES)) - {source.base})
    rates = []
    for currency in needed:
        try:
            rates.extend(source.get_history(currency, start=cutoff))
        except SourceError as exc:
            print(f"  ! FX {source.base}->{currency} unavailable: {exc}", file=sys.stderr)
    written = db.write_fx(cur, db.fx_rows(rates, source_id))

    by_pair: dict[tuple[str, str], object] = {}
    for rate in rates:
        key = (rate.base, rate.quote)
        current = by_pair.get(key)
        if current is None or rate.rate_date > current.rate_date:
            by_pair[key] = rate
    db.write_fx_latest(
        cur,
        [
            (r.base, r.quote, r.rate,
             datetime.combine(r.rate_date, time(0, 0), tzinfo=UTC), source_id)
            for r in by_pair.values()
        ],
    )
    return written


def run(
    conn,
    store: ObjectStore,
    *,
    limit: int | None = None,
    slugs: set[str] | None = None,
    skip_fx: bool = False,
    today: date | None = None,
) -> LoadSummary:
    summary = LoadSummary()
    cutoff = db.hot_cutoff(today)
    universe = load_universe(limit=limit, slugs=slugs)

    with conn.cursor() as cur:
        job_id = db.start_job(cur, "load_db", os.environ.get("GITHUB_RUN_URL"))
        sources = db.source_ids(cur)
        price_source = sources[PRICE_SOURCE]

        summary.instruments = db.write_instruments(cur, db.instrument_rows(universe))
        # Applied on every load: a finished series must never read as merely stale, or
        # the app renders a final close as a current price.
        loaded = {r["slug"] for r in universe}
        newly = db.mark_delisted(cur, sorted(DELISTED_SLUGS & loaded))
        if newly:
            print(f"  marked {newly} instrument(s) delisted")
    conn.commit()

    with conn.cursor() as cur:
        ids = db.instrument_ids(cur)
    flags_by_slug = latest_backfill_flags(store)

    for row in universe:
        slug = row["slug"]
        instrument_id = ids.get(slug)
        if instrument_id is None:  # pragma: no cover - the upsert above guarantees it
            summary.failures.append(f"{slug}: no instrument id after upsert")
            continue

        # Rule 12: one bad instrument must not take the job down. Each gets its own
        # transaction so a rollback cannot discard the ones that already succeeded.
        try:
            with conn.cursor() as cur:
                result = load_one(
                    cur, store, slug, instrument_id, price_source,
                    cutoff=cutoff, flags=flags_by_slug.get(slug, []),
                )
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            result = LoadResult(slug, status="failed", error=str(exc)[:200])
            summary.failures.append(f"{slug}: {result.error}")

        summary.results.append(result)
        if result.status == "ok":
            summary.daily_rows += result.bars
            summary.flags += result.flags
            if result.bars:
                summary.quotes += 1

    if not skip_fx:
        try:
            currencies = {r["currency"] for r in universe if r.get("currency")}
            with conn.cursor() as cur:
                summary.fx_rows = load_fx(
                    cur, sources[FX_SOURCE], currencies, cutoff=cutoff
                )
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            summary.failures.append(f"fx: {str(exc)[:200]}")

    with conn.cursor() as cur:
        db.finish_job(
            cur,
            job_id,
            status="partial" if summary.failures else "ok",
            items_ok=sum(1 for r in summary.results if r.status == "ok"),
            items_failed=len(summary.failures),
            rows_written=summary.daily_rows + summary.fx_rows,
            notes={"failures": summary.failures[:10],
                   "instruments": summary.instruments,
                   "quotes": summary.quotes,
                   "flags": summary.flags,
                   "fx_rows": summary.fx_rows},
        )
    conn.commit()
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default=".data/r2",
                    help='filesystem path, or "r2" for the bucket in the environment')
    ap.add_argument("--limit", type=int, help="first N instruments of the universe")
    ap.add_argument("--slug", action="append",
                    help="load specific slugs only; a full reload is ~40 min")
    ap.add_argument("--skip-fx", action="store_true")
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (see docs/SETUP.md)", file=sys.stderr)
        return 2

    import psycopg

    store = make_store(args.store)
    with psycopg.connect(url) as conn:
        summary = run(conn, store, limit=args.limit,
                      slugs=set(args.slug) if args.slug else None,
                      skip_fx=args.skip_fx)

    skipped = sum(1 for r in summary.results if r.status == "skipped")
    print(
        f"instruments {summary.instruments} | daily rows {summary.daily_rows} | "
        f"quotes {summary.quotes} | flags {summary.flags} | fx {summary.fx_rows} | "
        f"no history in store {skipped} | failed {len(summary.failures)}"
    )
    for failure in summary.failures[:10]:
        print(f"  ! {failure}", file=sys.stderr)
    return 1 if summary.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
