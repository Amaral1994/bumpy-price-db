"""Intraday refresh — the `*/30` job (P4).

Postgres only. R2 is the system of record for *daily history* (rule 8); a 30-minute
series kept for five days belongs in the hot slice and nowhere else.

Three things this job must get right, in this order:

1. **Unit normalisation before anything else** (rule 7). Yahoo quotes LSE ordinary shares
   in GBp. An intraday price stored unnormalised would be 100x the daily close of the
   same instrument, in the same table, on the same chart.
2. **Never degrade a good quote** (rule 6). A missing or non-positive price is dropped,
   not written over something valid.
3. **One failure is one instrument** (rule 12).

Coverage matches the EOD job: only instruments already backfilled, derived from the
bucket rather than configured, so it widens itself as the backfill progresses.

    python -m pricedb.intraday --store r2
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import db
from .backfill import live_rows, load_universe
from .eod import backfilled_slugs
from .normalise import to_major
from .sources.base import SourceError
from .sources.yahoo import YahooSource
from .storage import make_store

# A quote older than this while the venue is open means the feed, not the market, is
# quiet. The app shows it as stale rather than as a current price.
STALE_AFTER = timedelta(minutes=90)


@dataclass(slots=True)
class IntradaySummary:
    considered: int = 0
    open_venues: int = 0
    undecided: int = 0
    no_data: int = 0
    instruments: int = 0
    bars: int = 0
    quotes: int = 0
    pruned: int = 0
    failures: list[str] = field(default_factory=list)


def venue_is_open(calendar: str | None, when: datetime) -> bool | None:
    """Whether `calendar` is trading at `when`. None when we cannot tell.

    None is not False: an instrument whose calendar is missing or unrecognised should
    still be refreshed, because a wrong "closed" silently freezes it forever. The cost
    of a needless fetch is one row; the cost of a permanent freeze is a broken app.
    """
    if not calendar:
        return None
    try:
        import exchange_calendars as xcals

        return bool(xcals.get_calendar(calendar).is_open_on_minute(when))
    except Exception:  # noqa: BLE001 - unknown code, or data not loaded for this date
        return None


def market_state(is_open: bool | None) -> str:
    if is_open is True:
        return "open"
    if is_open is False:
        return "closed"
    return "unknown"


def run(
    conn,
    *,
    store_root: str,
    limit: int | None = None,
    lookback_days: int = 1,
    now: datetime | None = None,
    only_open: bool = True,
) -> IntradaySummary:
    now = now or datetime.now(UTC)
    summary = IntradaySummary()
    store = make_store(store_root)

    universe, imported = live_rows(load_universe(limit=limit))
    if imported:
        print(f"intraday: skipping {len(imported)} manually imported instrument(s)")
    known = backfilled_slugs(store)
    rows = [r for r in universe if r["slug"] in known]
    summary.considered = len(rows)
    if not rows:
        print("intraday: nothing backfilled yet")
        return summary

    openness = {r["slug"]: venue_is_open(r.get("calendar"), now) for r in rows}
    summary.undecided = sum(1 for v in openness.values() if v is None)
    if only_open:
        rows = [r for r in rows if openness[r["slug"]] is not False]
    summary.open_venues = len(rows)
    print(f"intraday: {summary.open_venues} of {summary.considered} venues trading at "
          f"{now:%Y-%m-%d %H:%M} UTC")

    # Undecided means the calendar could not answer, and the instrument is refreshed
    # anyway. A handful is normal (missing calendar code). All of them means the filter
    # is not working at all -- exchange_calendars absent, or the date past the last
    # session it ships with, which for 4.13 is about a year out. Either way the job
    # keeps running, but silently fetching every venue around the clock is worth saying.
    if summary.undecided:
        where = "every" if summary.undecided == summary.considered else f"{summary.undecided}"
        print(f"intraday: calendar undecided for {where} instrument(s); refreshing them "
              "regardless", file=sys.stderr)
    if not rows:
        return summary

    source = YahooSource()
    try:
        bars_by_symbol = source.get_intraday_bars(
            [r["yahoo_symbol"] for r in rows], lookback_days=lookback_days
        )
    except SourceError as exc:
        summary.failures.append(f"fetch: {exc}")
        print(f"intraday: fetch failed: {exc}", file=sys.stderr)
        return summary

    with conn.cursor() as cur:
        job_id = db.start_job(cur, "intraday", os.environ.get("GITHUB_RUN_URL"))
        source_id = db.source_ids(cur)[source.code]
        ids = db.instrument_ids(cur)
        baselines = db.prev_closes(cur, now.date())
    conn.commit()

    since = now - timedelta(days=db.HOT_INTRADAY_DAYS)

    for row in rows:
        slug = row["slug"]
        instrument_id = ids.get(slug)
        if instrument_id is None:
            summary.failures.append(f"{slug}: not in instruments")
            continue

        unit = row.get("price_unit") or "major"
        raw = bars_by_symbol.get(row["yahoo_symbol"], [])
        # Rule 7 first: everything downstream compares against daily closes already
        # stored in major units.
        bars = [
            type(b)(ts=b.ts, open=to_major(b.open, unit), high=to_major(b.high, unit),
                    low=to_major(b.low, unit), close=to_major(b.close, unit),
                    volume=b.volume, source=b.source)
            for b in raw
        ]
        if not bars:
            # The source returned nothing for this symbol. Not a failure -- yfinance
            # drops symbols from a batch for transient reasons of its own, and the next
            # firing heals it -- but counting it keeps the summary honest rather than
            # reporting "failed 0" while quietly covering fewer instruments.
            summary.no_data += 1
            continue

        try:
            with conn.cursor() as cur:
                written = db.write_intraday(
                    cur, db.intraday_rows(instrument_id, bars, source_id, since=since)
                )
                last = bars[-1]
                if last.close is not None and last.close > 0:
                    is_open = openness[slug]
                    db.write_latest_quote(
                        cur, instrument_id,
                        _as_daily(last),
                        source_id,
                        prev_close=baselines.get(instrument_id),
                        as_of=last.ts,
                        market_state=market_state(is_open),
                        is_stale=bool(is_open) and (now - last.ts) > STALE_AFTER,
                    )
                    summary.quotes += 1
            conn.commit()
            summary.bars += written
            summary.instruments += 1
        except Exception as exc:  # noqa: BLE001 - rule 12
            conn.rollback()
            summary.failures.append(f"{slug}: {str(exc)[:160]}")

    try:
        with conn.cursor() as cur:
            summary.pruned = db.prune_intraday(cur, now=now)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        summary.failures.append(f"prune: {str(exc)[:160]}")

    with conn.cursor() as cur:
        db.finish_job(
            cur, job_id,
            status="partial" if summary.failures else "ok",
            items_ok=summary.instruments,
            items_failed=len(summary.failures),
            rows_written=summary.bars,
            notes={"failures": summary.failures[:10],
                   "considered": summary.considered,
                   "open_venues": summary.open_venues,
                   "undecided": summary.undecided,
                   "no_data": summary.no_data,
                   "quotes": summary.quotes,
                   "pruned": summary.pruned},
        )
    conn.commit()
    return summary


def _as_daily(bar):
    """write_latest_quote takes a daily bar; an intraday one carries the same close."""
    from .models import DailyBar

    return DailyBar(trade_date=bar.ts.date(), close=bar.close, source=bar.source)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default=".data/r2",
                    help='filesystem path, or "r2" for the bucket in the environment')
    ap.add_argument("--limit", type=int)
    ap.add_argument("--lookback-days", type=int, default=1)
    ap.add_argument("--all-venues", dest="only_open", action="store_false",
                    help="refresh even venues the calendar says are shut")
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (see docs/SETUP.md)", file=sys.stderr)
        return 2

    import psycopg

    with psycopg.connect(url) as conn:
        summary = run(conn, store_root=args.store, limit=args.limit,
                      lookback_days=args.lookback_days, only_open=args.only_open)

    print(
        f"instruments {summary.instruments} | bars {summary.bars} | "
        f"quotes {summary.quotes} | no_data {summary.no_data} | "
        f"pruned {summary.pruned} | failed {len(summary.failures)}"
    )
    for failure in summary.failures[:10]:
        print(f"  ! {failure}", file=sys.stderr)
    return 1 if summary.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
