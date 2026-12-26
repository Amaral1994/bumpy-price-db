#!/usr/bin/env python3
"""Prove DATABASE_URL reaches Supabase over the pooler, before a job depends on it.

    set -a && . ./.env && set +a
    python scripts/check_db.py

The URL's shape is inspected first, as raw text, because the likely mistakes -- the
placeholder password left in place, the IPv6-only direct host, the transaction pooler on
6543 -- either look correct or break the parser itself. Only a URL that passes gets a
connection attempt.

Read-only. Never prints the password, and scrubs it from error text, because this also
runs in a public repository's CI log.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pricedb.dburl import describe, scrubber  # noqa: E402


def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set.", file=sys.stderr)
        print("Locally: fill it in .env, then: set -a && . ./.env && set +a", file=sys.stderr)
        print("In CI: it comes from GitHub Secrets (docs/SETUP.md step 3).", file=sys.stderr)
        return 2

    report = describe(url)

    if report.host:
        print(f"host {report.host}")
        print(f"port {report.port}")
        print(f"user {report.user}")
        print(f"db   {report.dbname or '(none)'}")
        print(f"password {'present' if report.has_password else 'MISSING'}\n")

    if not report.ok:
        print("FAIL  the URL is wrong before we even connect:\n", file=sys.stderr)
        for problem in report.problems:
            print(f"  - {problem}\n", file=sys.stderr)
        return 1

    print("PASS  URL shape: session pooler, port 5432, project ref in the username")

    try:
        import psycopg
    except ImportError:
        print("FAIL  psycopg is not installed: pip install -r requirements.txt", file=sys.stderr)
        return 1

    scrub = scrubber(url)
    try:
        with psycopg.connect(url, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute("select version(), current_user, current_database()")
            version, who, dbname = cur.fetchone()
            print(f"PASS  connected as {who} to {dbname}")
            print(f"      {version.split(' on ')[0]}")

            # Counted apart, because they are protected by different mechanisms and
            # information_schema.tables lumps them together -- which is how this check
            # once announced "RLS enabled on all 12 table(s)" after inspecting 11.
            cur.execute(
                "select count(*) filter (where relkind = 'r'), "
                "       count(*) filter (where relkind = 'v') "
                "  from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                " where n.nspname = 'public' and relkind in ('r', 'v')"
            )
            tables, views = cur.fetchone()

            cur.execute("select to_regclass('public.schema_migrations') is not null")
            (tracked,) = cur.fetchone()

            if tracked:
                cur.execute("select filename, applied_at from schema_migrations order by 1")
                print(f"PASS  schema applied: {tables} table(s), {views} view(s) in public")
                for filename, when in cur.fetchall():
                    print(f"      {filename}  {when:%Y-%m-%d %H:%M}")

                # Rule: RLS on every public table. Supabase hands the anon key access to
                # `public`, so a table with RLS off is readable by every app install.
                cur.execute(
                    "select relname from pg_class c "
                    "join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = 'public' and c.relkind = 'r' "
                    "and not c.relrowsecurity order by 1"
                )
                unprotected = [r[0] for r in cur.fetchall()]
                if unprotected:
                    print(f"FAIL  RLS is OFF on: {', '.join(unprotected)}", file=sys.stderr)
                    return 1
                print(f"PASS  RLS enabled on all {tables} table(s)")

                # RLS without a GRANT denies everything: a policy filters rows a role can
                # already read. The live API returned 42501 until 0002 fixed exactly this,
                # so the check asserts both halves from now on.
                cur.execute(
                    "select c.relname from pg_class c "
                    "join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = 'public' and c.relkind = 'r' "
                    "and exists (select 1 from pg_policies p "
                    "            where p.schemaname = 'public' and p.tablename = c.relname "
                    "            and 'anon' = any(p.roles)) "
                    "and not has_table_privilege('anon', c.oid, 'select') "
                    "order by 1"
                )
                ungranted = [r[0] for r in cur.fetchall()]
                if ungranted:
                    print(
                        "FAIL  anon has a read policy but no SELECT grant on: "
                        f"{', '.join(ungranted)}",
                        file=sys.stderr,
                    )
                    return 1
                print("PASS  anon read policies are backed by matching grants")

                # A view does not have RLS of its own: it runs with its owner's rights
                # unless security_invoker is set, so a postgres-owned view handed to anon
                # reads straight past every policy on the tables underneath it. RLS on all
                # the tables is worth nothing if one view quietly tunnels under it.
                cur.execute(
                    "select c.relname from pg_class c "
                    "join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = 'public' and c.relkind = 'v' "
                    "and has_table_privilege('anon', c.oid, 'select') "
                    "and not coalesce('security_invoker=true' = any(c.reloptions), false) "
                    "and not coalesce('security_invoker=on' = any(c.reloptions), false) "
                    "order by 1"
                )
                leaky = [r[0] for r in cur.fetchall()]
                if leaky:
                    print(
                        "FAIL  view(s) readable by anon without security_invoker, so they "
                        f"bypass RLS: {', '.join(leaky)}",
                        file=sys.stderr,
                    )
                    return 1
                print(f"PASS  all {views} view(s) run with the caller's privileges")

                # An alias must never shadow a real (symbol, mic). The real listing has
                # prices of its own and the alias would hide them, pointing a chart at a
                # different fund. The generator refuses to emit such a row and the edge
                # tries aliases last, so this is the third independent guard -- the one
                # that catches a row inserted by hand or left behind by an older run.
                cur.execute(
                    "select a.symbol, a.mic from instrument_aliases a "
                    "join instruments i on i.symbol = a.symbol and i.mic = a.mic "
                    "order by 1, 2"
                )
                shadows = [f"{s}.{m.strip()}" for s, m in cur.fetchall()]
                if shadows:
                    print(
                        "FAIL  alias(es) shadowing a real listing: "
                        f"{', '.join(shadows)}",
                        file=sys.stderr,
                    )
                    return 1
                cur.execute("select count(*) from instrument_aliases")
                print(f"PASS  {cur.fetchone()[0]} alias(es), none shadowing a real listing")

                # Rule 4 as amended by 0009: a slug is an R2 object path, so every
                # instrument must have something immutable behind it. A row keyed on a
                # share class is the delisted exception; a row with neither FIGI has no
                # identity at all and must never exist.
                # 0014 allows a row with neither FIGI, where both have been withdrawn.
                # The invariant is no longer "has a FIGI" -- it is that such a row is
                # keyed on something unique, which for `ticker_venue` is `(symbol, mic)`.
                # A CHECK cannot express that; this can, and it also reports how many take
                # the weak route, which is the number worth watching.
                cur.execute(
                    "select slug from instruments "
                    "where identity_kind = 'ticker_venue' "
                    "and (symbol is null or mic is null) "
                    "order by 1"
                )
                orphans = [r[0] for r in cur.fetchall()]
                if orphans:
                    print(
                        "FAIL  ticker_venue instrument(s) with nothing unique behind "
                        f"an immutable slug: {', '.join(orphans)}",
                        file=sys.stderr,
                    )
                    return 1
                cur.execute(
                    "select identity_kind, count(*) from instruments "
                    "group by 1 order by 2 desc"
                )
                kinds = dict(cur.fetchall())
                print(
                    "PASS  every instrument has an identity "
                    f"({kinds.get('composite', 0)} composite, "
                    f"{kinds.get('share_class', 0)} share class, "
                    f"{kinds.get('ticker_venue', 0)} ticker+venue)"
                )
                if kinds.get("ticker_venue"):
                    # Not a failure -- 0014 allows it deliberately -- but a ticker is
                    # reassigned by exchanges and a FIGI is not, so the count is worth
                    # seeing every run rather than discovering later.
                    cur.execute(
                        "select slug from instruments "
                        "where identity_kind = 'ticker_venue' order by 1"
                    )
                    weak = ", ".join(r[0] for r in cur.fetchall())
                    print(f"      keyed on ticker+venue, no FIGI exists: {weak}")

                # Supabase free is 500 MB; CLAUDE.md estimates ~200 MB at full universe.
                # Printing it each run is how that estimate gets checked against reality.
                cur.execute("select pg_size_pretty(pg_database_size(current_database()))")
                print(f"\n      database size {cur.fetchone()[0]}")

                cur.execute(
                    "select relname, n_live_tup from pg_stat_user_tables "
                    "where schemaname = 'public' and n_live_tup > 0 "
                    "order by n_live_tup desc"
                )
                for name, count in cur.fetchall():
                    print(f"      {name:20} {count:>10,}")
            else:
                print(f"PASS  database is empty: {tables} table(s) in public, schema not applied")
                print("\nNext: python scripts/apply_migrations.py --dry-run")
    except Exception as exc:  # noqa: BLE001
        print(f"\nFAIL  could not connect: {scrub(str(exc))}", file=sys.stderr)
        print(
            "\nA password-authentication failure means the password is wrong, or was "
            "pasted with the square brackets still around it. A timeout from a "
            "correct-looking pooler host usually means the project is still "
            "provisioning, or has been paused for inactivity.",
            file=sys.stderr,
        )
        return 1

    print("\nDatabase is reachable.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
