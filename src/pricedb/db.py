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
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from .models import CorporateAction, DailyBar, FxRate, IntradayBar

try:  # psycopg is absent in environments that only run the offline tests
    from psycopg.types.json import Json
except ImportError:  # pragma: no cover
    def Json(value):  # type: ignore[misc]
        import json as _json

        return None if value is None else _json.dumps(value)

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


# --- instruments -------------------------------------------------------------------
#
# Conflict is resolved on `slug`, not on (composite_figi, mic). They are one-to-one for
# every instrument that has a composite, and slug is immutable (rule 4), so this is the
# same upsert for those rows -- but a delisted listing whose composite OpenFIGI has
# withdrawn has composite_figi NULL, and `on conflict (composite_figi, mic)` can never
# match a null. It would insert, then fail on the unique slug. Conflicting on slug also
# makes a changed identity fail loudly rather than silently rewriting a row, which
# matches the documented process: correcting an identity means a delete (see 0008).
#
# `slug` is deliberately absent from the UPDATE list. Slugs are R2 object paths, so a
# re-seed that changed one would orphan every history file written under the old name.

INSTRUMENT_COLUMNS = (
    "slug", "composite_figi", "mic", "figi", "share_class_figi", "mic_segment", "isin",
    "symbol", "name", "type", "country", "currency", "price_unit", "timezone",
    "calendar", "yahoo_symbol", "stooq_symbol",
)

UPSERT_INSTRUMENT = f"""
insert into instruments ({", ".join(INSTRUMENT_COLUMNS)})
values ({", ".join(["%s"] * len(INSTRUMENT_COLUMNS))})
on conflict (slug) do update set
    figi             = coalesce(excluded.figi,             instruments.figi),
    share_class_figi = coalesce(excluded.share_class_figi, instruments.share_class_figi),
    mic_segment      = coalesce(excluded.mic_segment,      instruments.mic_segment),
    isin             = coalesce(excluded.isin,             instruments.isin),
    symbol           = excluded.symbol,
    name             = excluded.name,
    type             = excluded.type,
    country          = coalesce(excluded.country,          instruments.country),
    currency         = excluded.currency,
    price_unit       = excluded.price_unit,
    timezone         = excluded.timezone,
    calendar         = coalesce(excluded.calendar,         instruments.calendar),
    yahoo_symbol     = coalesce(excluded.yahoo_symbol,     instruments.yahoo_symbol),
    stooq_symbol     = coalesce(excluded.stooq_symbol,     instruments.stooq_symbol),
    updated_at       = now()
"""

UPDATE_DATE_RANGE = """
update instruments
   set first_date = least(coalesce(first_date, %s), %s),
       last_date  = greatest(coalesce(last_date, %s), %s),
       updated_at = now()
 where id = %s
"""

UPSERT_LATEST_QUOTE = """
insert into latest_quote
    (instrument_id, price, prev_close, as_of, market_state, is_stale, source_id)
values (%s, %s, %s, %s, %s, %s, %s)
on conflict (instrument_id) do update set
    price        = excluded.price,
    prev_close   = coalesce(excluded.prev_close, latest_quote.prev_close),
    as_of        = excluded.as_of,
    market_state = excluded.market_state,
    is_stale     = excluded.is_stale,
    source_id    = excluded.source_id,
    updated_at   = now()
"""

UPSERT_FX_LATEST = """
insert into fx_latest (base, quote, rate, as_of, source_id)
values (%s, %s, %s, %s, %s)
on conflict (base, quote) do update set
    rate = excluded.rate, as_of = excluded.as_of, source_id = excluded.source_id
"""

# data_flags carries no natural key -- the same finding re-raised on every run would
# accumulate duplicates. Clearing an instrument's unresolved flags before reinserting
# keeps a reload idempotent while preserving anything a human has marked resolved.
CLEAR_FLAGS = "delete from data_flags where instrument_id = %s and resolved = false"


def _null(value: str | None) -> str | None:
    """CSV gives '' for an absent value; the schema wants NULL."""
    return value or None


def instrument_rows(seed_rows: Iterable[dict[str, str]]) -> list[tuple[Any, ...]]:
    return [
        tuple(_null(row.get(column)) for column in INSTRUMENT_COLUMNS)
        for row in seed_rows
    ]


MARK_DELISTED = """
update instruments
   set is_delisted = true, updated_at = now()
 where slug = any(%s) and not is_delisted
"""


def write_instruments(cur, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    cur.executemany(UPSERT_INSTRUMENT, rows)
    return len(rows)


def mark_delisted(cur, slugs: Sequence[str]) -> int:
    """Flag finished series. Idempotent, and does not touch `is_active`.

    The two flags are not interchangeable: `is_active = false` removes a row from the
    public API, because it *is* the anon RLS policy (0010 proved that by 404ing the
    history it had just imported), while `is_delisted = true` means the series is
    complete and still served. Only the second is correct for a dead listing with data.
    """
    if not slugs:
        return 0
    cur.execute(MARK_DELISTED, (list(slugs),))
    return cur.rowcount


ALIAS_COLUMNS = (
    "symbol", "mic", "instrument_id", "share_class_figi", "candidate_figi", "source",
)

UPSERT_ALIAS = f"""
insert into instrument_aliases ({", ".join(ALIAS_COLUMNS)})
values ({", ".join(["%s"] * len(ALIAS_COLUMNS))})
on conflict (symbol, mic) do update set
    instrument_id    = excluded.instrument_id,
    share_class_figi = excluded.share_class_figi,
    candidate_figi   = excluded.candidate_figi,
    source           = excluded.source
"""

#: Aliases are replaced wholesale per source, not merged. The generated file IS the
#: desired state: a cross-listing OpenFIGI stops reporting, or one whose venue has since
#: become a real listing we hold, must stop resolving -- and a merge would leave it
#: pointing somewhere forever. The same shape as `replace_flags`, and safe for the same
#: reason: a few hundred rows inside one transaction. Keyed on `source` so a hand-added
#: alias would survive a regenerated OpenFIGI set.
CLEAR_ALIASES = "delete from instrument_aliases where source = %s"


def alias_rows(
    seed_rows: Iterable[dict[str, str]], ids: dict[str, int]
) -> tuple[list[tuple[Any, ...]], list[str]]:
    """Alias CSV rows to tuples, resolving `target_slug` to an instrument id.

    An alias whose target is not in `instruments` is **dropped, not inserted as null**:
    the foreign key would reject it anyway, and the usual cause is benign -- `loaddb`
    populates the catalogue, so a target whose prices have not been loaded yet simply is
    not there. The dropped slugs come back with the rows so the caller can say how many
    and which, rather than the count silently not adding up.
    """
    out, skipped = [], []
    for row in seed_rows:
        instrument_id = ids.get(row["target_slug"])
        if instrument_id is None:
            skipped.append(row["target_slug"])
            continue
        out.append((
            row["symbol"].upper(),
            row["mic"],
            instrument_id,
            row["share_class_figi"].upper(),
            row["candidate_figi"].upper(),
            row.get("source") or "openfigi",
        ))
    return out, skipped


def replace_aliases(
    cur, rows: Sequence[tuple[Any, ...]], *, source: str = "openfigi"
) -> int:
    """Clear this source's aliases and insert the given set. One transaction."""
    cur.execute(CLEAR_ALIASES, (source,))
    if not rows:
        return 0
    cur.executemany(UPSERT_ALIAS, rows)
    return len(rows)


def instrument_ids(cur) -> dict[str, int]:
    cur.execute("select slug, id from instruments")
    return dict(cur.fetchall())


def update_date_range(cur, instrument_id: int, first: date, last: date) -> None:
    cur.execute(UPDATE_DATE_RANGE, (first, first, last, last, instrument_id))


def write_latest_quote(
    cur,
    instrument_id: int,
    bar: DailyBar,
    source_id: int,
    *,
    prev_close: Any = None,
    as_of: Any = None,
    market_state: str = "closed",
    is_stale: bool = False,
) -> None:
    """Record the most recent close as the current quote.

    Rule 6: a bar whose close is missing or non-positive must not replace a good quote.
    The schema would reject it anyway; refusing here keeps the error out of the job.
    """
    if bar.close is None or bar.close <= 0:
        return
    cur.execute(
        UPSERT_LATEST_QUOTE,
        (
            instrument_id,
            bar.close,
            prev_close,
            as_of or datetime.combine(bar.trade_date, time(0, 0), tzinfo=UTC),
            market_state,
            is_stale,
            source_id,
        ),
    )


def write_fx_latest(cur, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    cur.executemany(UPSERT_FX_LATEST, rows)
    return len(rows)


def replace_flags(cur, instrument_id: int, flags: Sequence[dict[str, Any]]) -> int:
    """Reload an instrument's unresolved flags, dropping any that no longer apply."""
    cur.execute(CLEAR_FLAGS, (instrument_id,))
    rows = [
        (instrument_id, f.get("trade_date"), f["kind"], Json(f.get("detail")))
        for f in flags
    ]
    if rows:
        cur.executemany(INSERT_FLAG, rows)
    return len(rows)


def start_job(cur, job: str, run_url: str | None = None) -> int:
    cur.execute(START_JOB, (job, run_url))
    return cur.fetchone()[0]


#: The only statuses `job_runs.status` accepts (0001). Named here because a call site
#: that invents one -- `"success"` -- fails the CHECK *while reporting its own result*,
#: which is how the loader's happy path broke on its first live run: every test passed, a
#: dry run passed, and the constraint only exists in Postgres.
JOB_STATUSES = frozenset({"running", "ok", "partial", "failed"})


def finish_job(
    cur,
    job_id: int,
    *,
    status: str,
    items_ok: int = 0,
    items_failed: int = 0,
    rows_written: int = 0,
    notes: Any = None,
) -> None:
    """Close out a job_runs row.

    `notes` is a jsonb column, so a bare Python str binds as text and Postgres will not
    implicitly cast it -- the first job that actually had something to report would have
    failed while recording that it failed. Anything passed here is wrapped as JSON; a
    plain string is kept as a one-element list so the shape is stable for readers.
    """
    # Checked here, not only in Postgres. The CHECK fires inside the UPDATE that reports
    # the job's own outcome, so a bad status turns a finished job into a failed one and
    # loses the summary with it -- which is strictly worse than the job having failed.
    if status not in JOB_STATUSES:
        raise ValueError(
            f"job status {status!r} is not one of {sorted(JOB_STATUSES)}; "
            "job_runs.status has a CHECK and would reject it"
        )
    if notes is None:
        payload = None
    elif isinstance(notes, str):
        payload = Json([notes])
    else:
        payload = Json(notes)
    cur.execute(FINISH_JOB, (status, items_ok, items_failed, rows_written, payload, job_id))


# --- intraday (P4) -----------------------------------------------------------------
#
# Postgres only: intraday never reaches R2. R2 holds daily history, and a 30-minute
# series would multiply its object count for data the app shows for five days at most.

HOT_INTRADAY_DAYS = 5

UPSERT_INTRADAY = """
insert into intraday_bars (instrument_id, ts, open, high, low, close, volume, source_id)
values (%s, %s, %s, %s, %s, %s, %s, %s)
on conflict (instrument_id, ts) do update set
    open   = coalesce(excluded.open,   intraday_bars.open),
    high   = coalesce(excluded.high,   intraday_bars.high),
    low    = coalesce(excluded.low,    intraday_bars.low),
    close  = excluded.close,
    volume = coalesce(excluded.volume, intraday_bars.volume),
    source_id = excluded.source_id
"""

# Unbounded growth is the one way this table can threaten the 500 MB ceiling, so the
# prune runs as part of the job rather than as something to remember.
PRUNE_INTRADAY = "delete from intraday_bars where ts < %s"

# The previous session's close, which is what a change-on-day figure is measured against.
# Taken from daily_prices rather than carried forward from latest_quote, so an intraday
# update cannot slowly turn its own earlier price into the baseline.
PREV_CLOSES = """
select distinct on (instrument_id) instrument_id, close
  from daily_prices
 where trade_date < %s
 order by instrument_id, trade_date desc
"""


def intraday_rows(
    instrument_id: int, bars: Iterable[IntradayBar], source_id: int, *, since: datetime
) -> list[tuple[Any, ...]]:
    """Parameter tuples for UPSERT_INTRADAY, trimmed to the retention window.

    Rule 6: a bar with no close, or a non-positive one, is dropped rather than written —
    the CHECK would reject it anyway and take the whole batch down with it.
    """
    return [
        (instrument_id, b.ts, b.open, b.high, b.low, b.close, b.volume, source_id)
        for b in bars
        if b.ts >= since and b.close is not None and b.close > 0
    ]


def write_intraday(cur, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    cur.executemany(UPSERT_INTRADAY, rows)
    return len(rows)


def prune_intraday(cur, *, now: datetime | None = None, days: int = HOT_INTRADAY_DAYS) -> int:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    cur.execute(PRUNE_INTRADAY, (cutoff,))
    return cur.rowcount


def prev_closes(cur, today: date | None = None) -> dict[int, Any]:
    cur.execute(PREV_CLOSES, (today or date.today(),))
    return dict(cur.fetchall())
