"""Postgres write layer — the hot slice only (rule 8).

Never executed against a live database yet: this environment has no Supabase project and
no Postgres binary is installable on it. The SQL is unit-tested for shape; applying it is
an open item in CLAUDE.md.

Rule 6 is enforced twice over. The schema's CHECK constraints reject non-positive prices
outright, and every UPDATE here COALESCEs the incoming value over the stored one, so a
NULL arriving from a flaky source can never erase a good value.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from typing import Any

from .models import CorporateAction, DailyBar, FxRate

HOT_DAILY_YEARS = 2

UPSERT_DAILY = """
insert into daily_prices
    (instrument_id, trade_date, open, high, low, close, adj_close, volume, source_id)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (instrument_id, trade_date) do update set
    open      = coalesce(excluded.open,      daily_prices.open),
    high      = coalesce(excluded.high,      daily_prices.high),
    low       = coalesce(excluded.low,       daily_prices.low),
    close     = excluded.close,
    adj_close = coalesce(excluded.adj_close, daily_prices.adj_close),
    volume    = coalesce(excluded.volume,    daily_prices.volume),
    source_id = excluded.source_id,
    ingested_at = now()
"""

UPSERT_ACTION = """
insert into corporate_actions
    (instrument_id, kind, ex_date, ratio, amount, currency, source_id)
values (%s, %s, %s, %s, %s, %s, %s)
on conflict (instrument_id, kind, ex_date) do update set
    ratio    = coalesce(excluded.ratio,    corporate_actions.ratio),
    amount   = coalesce(excluded.amount,   corporate_actions.amount),
    currency = coalesce(excluded.currency, corporate_actions.currency)
"""

UPSERT_FX = """
insert into fx_daily (base, quote, rate_date, rate, source_id)
values (%s, %s, %s, %s, %s)
on conflict (base, quote, rate_date) do update set
    rate = excluded.rate, source_id = excluded.source_id
"""

INSERT_FLAG = """
insert into data_flags (instrument_id, trade_date, kind, detail)
values (%s, %s, %s, %s)
"""

START_JOB = """
insert into job_runs (job, github_run_url) values (%s, %s) returning id
"""

FINISH_JOB = """
update job_runs
   set finished_at = now(), status = %s, items_ok = %s,
       items_failed = %s, rows_written = %s, notes = %s
 where id = %s
"""


def source_ids(cur) -> dict[str, int]:
    cur.execute("select code, id from sources")
    return dict(cur.fetchall())


def hot_cutoff(today: date | None = None, years: int = HOT_DAILY_YEARS) -> date:
    """Oldest trade date kept in Postgres. Everything older lives only in R2."""
    return (today or date.today()) - timedelta(days=365 * years)


def daily_rows(
    instrument_id: int, bars: Iterable[DailyBar], source_id: int, *, cutoff: date
) -> list[tuple[Any, ...]]:
    """Parameter tuples for UPSERT_DAILY, trimmed to the hot window."""
    return [
        (instrument_id, b.trade_date, b.open, b.high, b.low, b.close,
         b.adj_close, b.volume, source_id)
        for b in bars
        if b.trade_date >= cutoff
    ]


def action_rows(
    instrument_id: int, actions: Iterable[CorporateAction], source_id: int
) -> list[tuple[Any, ...]]:
    return [
        (instrument_id, a.kind, a.ex_date, a.ratio, a.amount, a.currency, source_id)
        for a in actions
    ]


def fx_rows(rates: Iterable[FxRate], source_id: int) -> list[tuple[Any, ...]]:
    return [(r.base, r.quote, r.rate_date, r.rate, source_id) for r in rates]


def write_daily(cur, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    cur.executemany(UPSERT_DAILY, rows)
    return len(rows)


def write_actions(cur, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    cur.executemany(UPSERT_ACTION, rows)
    return len(rows)


def write_fx(cur, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    cur.executemany(UPSERT_FX, rows)
    return len(rows)
