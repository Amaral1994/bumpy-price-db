#!/usr/bin/env python3
"""Apply db/migrations/*.sql in order, once each.

    DATABASE_URL=postgresql://... python scripts/apply_migrations.py [--dry-run]

Each file runs in its own transaction and is recorded in schema_migrations, so re-running
is a no-op. Writes use the service-role / owner connection; never the anon key.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pricedb.dburl import describe  # noqa: E402

MIGRATIONS = Path(__file__).resolve().parent.parent / "db" / "migrations"

# This table is created here rather than in a migration, so it misses the migration's
# RLS block. Supabase grants the anon key access to `public` by default, and a table with
# RLS off and no policy is world-readable -- enable it with no policy at all, which denies
# everyone except the service role that writes here.
TRACKING = """
create table if not exists schema_migrations (
    filename    text primary key,
    sha256      text        not null,
    applied_at  timestamptz not null default now()
);
alter table schema_migrations enable row level security;
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="list what would run, then exit")
    args = ap.parse_args()

    files = sorted(MIGRATIONS.glob("*.sql"))
    if not files:
        print(f"no migrations found in {MIGRATIONS}")
        return 1

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (see .env.example)", file=sys.stderr)
        return 2

    # Check the URL before psycopg does: an unencoded password makes the stdlib parser
    # raise, which reads as a crash rather than as the configuration error it is.
    report = describe(url)
    if not report.ok:
        print("DATABASE_URL is not usable:\n", file=sys.stderr)
        for problem in report.problems:
            print(f"  - {problem}\n", file=sys.stderr)
        print("Run scripts/check_db.py for the same check on its own.", file=sys.stderr)
        return 2

    import psycopg

    with psycopg.connect(url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(TRACKING)
        conn.commit()

        with conn.cursor() as cur:
            cur.execute("select filename, sha256 from schema_migrations")
            applied = dict(cur.fetchall())

        for path in files:
            body = path.read_text()
            digest = hashlib.sha256(body.encode()).hexdigest()

            if path.name in applied:
                if applied[path.name] != digest:
                    print(f"!! {path.name} already applied but its contents changed.\n"
                          f"   Add a new migration instead of editing one that has run.",
                          file=sys.stderr)
                    return 3
                print(f"   {path.name} already applied")
                continue

            if args.dry_run:
                print(f" + {path.name} would be applied ({len(body)} bytes)")
                continue

            print(f" + applying {path.name}")
            try:
                with conn.cursor() as cur:
                    cur.execute(body)
                    cur.execute(
                        "insert into schema_migrations (filename, sha256) values (%s, %s)",
                        (path.name, digest),
                    )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                print(f"!! {path.name} failed, rolled back: {exc}", file=sys.stderr)
                return 4

    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
