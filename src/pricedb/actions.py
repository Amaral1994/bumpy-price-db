"""Corporate-action ingest: splits and dividends into Postgres.

The table, the upsert and the adapter method all existed from P3 -- what was missing was
a caller, so `corporate_actions` sat empty while `/v1/history` served raw closes with no
way to explain a 4-for-1 as anything but a 4x cliff. This is that caller.

Why a job of its own rather than a step inside EOD:

  * `get_corporate_actions` reads the provider's whole history for a symbol, the same
    expensive frame the backfill pulls. Running that for 1,646 instruments is
    backfill-grade work (~100 min), which is exactly what must not be bolted onto a
    nightly job -- that mistake already cost one EOD run its 90-minute timeout.
  * Splits are rare and retroactive. Measured across a sample: ~3.1 splits and ~64
    dividends per instrument, so ~5,100 and ~105,000 rows at the full universe, roughly
    10 MB against a 500 MB budget. A weekly pass is ample; a nightly one would buy
    nothing and cost an hour.

Rule 12 applies as everywhere else: one symbol's failure is counted, logged and skipped,
never allowed to take the run down.
"""

from __future__ import annotations

import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import db
from .models import CorporateAction
from .sources.base import PriceSource
from .sources.yahoo import YahooSource

PRICE_SOURCE = "yahoo"
DEFAULT_CONCURRENCY = 8

# A split ratio outside this range is a provider artefact, not a corporate action. The
# widest real split in the sample is 4-for-1; 100:1 reverse splits exist, so the floor is
# generous. Rule 6 in spirit: refuse to write a value that would corrupt a chart.
RATIO_MIN = 0.001
RATIO_MAX = 1000


@dataclass
class ActionsSummary:
    instruments: int = 0
    splits: int = 0
    dividends: int = 0
    skipped: int = 0
    failures: list[str] = field(default_factory=list)


def sane(action: CorporateAction) -> bool:
    """Reject what would be worse stored than absent."""
    if action.kind == "split":
        return action.ratio is not None and RATIO_MIN <= float(action.ratio) <= RATIO_MAX
    if action.kind == "dividend":
        return action.amount is not None and action.amount > 0
    return False


def action_rows(
    instrument_id: int,
    actions: list[CorporateAction],
    source_id: int,
    currency: str | None,
) -> list[tuple]:
    """Shape actions for `UPSERT_ACTION`, dropping any that fail `sane`.

    A dividend carries the instrument's trading currency; a split is a pure ratio and
    carries none, which is why `currency` is nullable in the schema.
    """
    rows = []
    for a in actions:
        if not sane(a):
            continue
        rows.append((
            instrument_id,
            a.kind,
            a.ex_date,
            a.ratio if a.kind == "split" else None,
            a.amount if a.kind == "dividend" else None,
            currency if a.kind == "dividend" else None,
            source_id,
        ))
    return rows


def fetch_one(source: PriceSource, symbol: str) -> list[CorporateAction]:
    return source.get_corporate_actions(symbol)


def run(
    conn,
    source: PriceSource | None = None,
    *,
    slugs: set[str] | None = None,
    limit: int | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> ActionsSummary:
    source = source or YahooSource()
    summary = ActionsSummary()

    with conn.cursor() as cur:
        job_id = db.start_job(cur, "actions", os.environ.get("GITHUB_RUN_URL"))
        source_id = db.source_ids(cur)[PRICE_SOURCE]
        # Only instruments Postgres actually knows: the ids are foreign keys, and a
        # universe row with no loaded instrument has nothing to hang an action on.
        cur.execute(
            "select slug, id, yahoo_symbol, currency from instruments "
            "where is_active and yahoo_symbol is not null order by id"
        )
        catalogue = [
            {"slug": s, "id": i, "symbol": y, "currency": c}
            for s, i, y, c in cur.fetchall()
        ]
    conn.commit()

    if slugs:
        catalogue = [r for r in catalogue if r["slug"] in slugs]
    if limit:
        catalogue = catalogue[:limit]
    summary.instruments = len(catalogue)

    fetched: dict[str, list[CorporateAction]] = {}
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {
            pool.submit(fetch_one, source, row["symbol"]): row for row in catalogue
        }
        done = 0
        for future in as_completed(futures):
            row = futures[future]
            done += 1
            try:
                fetched[row["slug"]] = future.result()
            except Exception as exc:  # the provider throws widely; rule 12
                summary.failures.append(f"{row['slug']}: {type(exc).__name__}: {exc}")
            if done % 100 == 0 or done == len(catalogue):
                print(f"  fetched {done}/{len(catalogue)}", flush=True)

    with conn.cursor() as cur:
        for row in catalogue:
            actions = fetched.get(row["slug"])
            if not actions:
                summary.skipped += 1
                continue
            rows = action_rows(row["id"], actions, source_id, row["currency"])
            if not rows:
                summary.skipped += 1
                continue
            try:
                db.write_actions(cur, rows)
            except Exception as exc:  # rule 12
                conn.rollback()
                summary.failures.append(f"{row['slug']}: write failed: {exc}")
                continue
            summary.splits += sum(1 for r in rows if r[1] == "split")
            summary.dividends += sum(1 for r in rows if r[1] == "dividend")
        conn.commit()

    with conn.cursor() as cur:
        db.finish_job(
            cur,
            job_id,
            status="ok" if not summary.failures else "partial",
            items_ok=summary.instruments - len(summary.failures),
            items_failed=len(summary.failures),
            rows_written=summary.splits + summary.dividends,
            # A dict, not json.dumps: finish_job wraps it with Json() itself, and a
            # pre-encoded string would land as a jsonb *string* rather than an object.
            notes={
                "instruments": summary.instruments,
                "splits": summary.splits,
                "dividends": summary.dividends,
                "no_actions": summary.skipped,
                "failures": summary.failures[:20],
                "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        )
    conn.commit()
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", action="append", help="specific slugs only")
    ap.add_argument("--limit", type=int, help="first N instruments")
    ap.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (see docs/SETUP.md)", file=sys.stderr)
        return 2

    import psycopg

    with psycopg.connect(url) as conn:
        summary = run(
            conn,
            slugs=set(args.slug) if args.slug else None,
            limit=args.limit,
            concurrency=args.concurrency,
        )

    print(
        f"instruments {summary.instruments} | splits {summary.splits} | "
        f"dividends {summary.dividends} | no actions {summary.skipped} | "
        f"failed {len(summary.failures)}"
    )
    for failure in summary.failures[:10]:
        print(f"  ! {failure}", file=sys.stderr)
    return 1 if summary.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
