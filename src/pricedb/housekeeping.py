"""Nightly housekeeping: back up what cannot be regenerated, prune what grows forever.

Two jobs in one, both cheap enough to run daily.

**Backup.** Supabase's free plan has no backups at all. R2 does hold every price, but it
does not hold the *metadata*: which instrument a slug is, its FIGI, its calendar, the
flags raised against it. Losing `instruments` would mean re-running the whole OpenFIGI
resolution and, worse, re-deriving slugs -- which are R2 object paths (rule 4), so any
drift orphans history. That table is the irreplaceable part, and it is small.

**Prune.** `job_runs` grows by roughly 30 rows a day once intraday is running, and
nothing ever deletes them. The R2 run summaries accumulate the same way. Neither is large
enough to matter this year and both are large enough to matter eventually, which is
exactly the kind of thing that is easier to handle now than to discover later.

    python -m pricedb.housekeeping --store r2
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import db
from .storage import ObjectStore, make_store

# Kept long enough to investigate a bad week, short enough to stay small.
JOB_RUN_RETENTION_DAYS = 90
# R2 run summaries: the newest is what loaddb reads for flags; the rest are history.
SUMMARY_RETENTION_DAYS = 30

BACKUP_TABLES = ("instruments", "sources", "corporate_actions", "data_flags")


@dataclass(slots=True)
class HousekeepingSummary:
    backed_up: dict[str, int] = field(default_factory=dict)
    backup_bytes: int = 0
    job_runs_pruned: int = 0
    summaries_pruned: int = 0
    intraday_pruned: int = 0
    failures: list[str] = field(default_factory=list)


def backup_table(conn, store: ObjectStore, table: str, stamp: str) -> tuple[int, int]:
    """Dump one table to R2 as gzipped NDJSON. Streams in pages; never loads it all."""
    rows = 0
    lines: list[bytes] = []
    with conn.cursor() as cur:
        cur.execute(f"select to_jsonb(t) from {table} t")  # noqa: S608 - fixed table list
        for (payload,) in cur:
            lines.append(json.dumps(payload, separators=(",", ":")).encode())
            rows += 1

    body = gzip.compress(b"\n".join(lines) + b"\n", mtime=0)
    store.put(
        f"backups/{stamp}/{table}.ndjson.gz",
        body,
        content_type="application/x-ndjson",
        content_encoding="gzip",
    )
    return rows, len(body)


def prune_summaries(store: ObjectStore, *, now: datetime) -> int:
    """Delete run summaries older than the retention window, keeping the newest always.

    `loaddb` reads the latest summary for each instrument's flags, so the most recent
    object must survive regardless of age -- a quiet month must not erase it.
    """
    objects = sorted(
        (o for o in store.list("jobs/") if o.key.endswith(".json")),
        key=lambda o: o.key,
    )
    if len(objects) <= 1:
        return 0

    cutoff = (now - timedelta(days=SUMMARY_RETENTION_DAYS)).strftime("%Y%m%dT%H%M%SZ")
    deleted = 0
    for obj in objects[:-1]:                      # never the newest
        stamp = obj.key.rsplit("/", 1)[-1].removesuffix(".json")
        if stamp < cutoff:
            store.delete(obj.key)
            deleted += 1
    return deleted


def run(conn, store: ObjectStore, *, now: datetime | None = None,
        skip_backup: bool = False) -> HousekeepingSummary:
    now = now or datetime.now(UTC)
    stamp = now.strftime("%Y%m%d")
    summary = HousekeepingSummary()

    with conn.cursor() as cur:
        job_id = db.start_job(cur, "housekeeping", os.environ.get("GITHUB_RUN_URL"))
    conn.commit()

    if not skip_backup:
        for table in BACKUP_TABLES:
            try:
                rows, size = backup_table(conn, store, table, stamp)
                summary.backed_up[table] = rows
                summary.backup_bytes += size
            except Exception as exc:  # noqa: BLE001 - rule 12
                conn.rollback()
                summary.failures.append(f"backup {table}: {str(exc)[:160]}")

    try:
        with conn.cursor() as cur:
            cutoff = now - timedelta(days=JOB_RUN_RETENTION_DAYS)
            cur.execute(
                "delete from job_runs where coalesce(finished_at, started_at) < %s",
                (cutoff,),
            )
            summary.job_runs_pruned = cur.rowcount
            summary.intraday_pruned = db.prune_intraday(cur, now=now)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        summary.failures.append(f"prune: {str(exc)[:160]}")

    try:
        summary.summaries_pruned = prune_summaries(store, now=now)
    except Exception as exc:  # noqa: BLE001
        summary.failures.append(f"summaries: {str(exc)[:160]}")

    with conn.cursor() as cur:
        db.finish_job(
            cur, job_id,
            status="partial" if summary.failures else "ok",
            items_ok=len(summary.backed_up),
            items_failed=len(summary.failures),
            rows_written=sum(summary.backed_up.values()),
            notes={
                "backed_up": summary.backed_up,
                "backup_bytes": summary.backup_bytes,
                "job_runs_pruned": summary.job_runs_pruned,
                "intraday_pruned": summary.intraday_pruned,
                "summaries_pruned": summary.summaries_pruned,
                "failures": summary.failures,
            },
        )
    conn.commit()
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default=".data/r2")
    ap.add_argument("--skip-backup", action="store_true")
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (see docs/SETUP.md)", file=sys.stderr)
        return 2

    import psycopg

    with psycopg.connect(url) as conn:
        summary = run(conn, make_store(args.store), skip_backup=args.skip_backup)

    tables = ", ".join(f"{k}={v}" for k, v in sorted(summary.backed_up.items()))
    print(f"backed up {tables or 'nothing'} ({summary.backup_bytes / 1024:.1f} KB)")
    print(
        f"pruned job_runs {summary.job_runs_pruned} | "
        f"intraday {summary.intraday_pruned} | summaries {summary.summaries_pruned}"
    )
    for failure in summary.failures:
        print(f"  ! {failure}", file=sys.stderr)
    return 1 if summary.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
