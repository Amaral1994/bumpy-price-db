#!/usr/bin/env python3
"""Prove DATABASE_URL reaches Supabase over the pooler, before a job depends on it.

    set -a && . ./.env && set +a
    python scripts/check_db.py

Checks the URL's shape first -- the two mistakes that are easy to make here (the direct
host, which is IPv6-only on the free plan, and the transaction pooler, which breaks
psycopg's prepared statements) both look fine until CI fails -- then actually connects and
reports what is in the database.

Read-only. Prints the host, port and username but never the password, and scrubs it from
any error text, because this also runs in a public repository's CI log.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import unquote, urlsplit


def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set.", file=sys.stderr)
        print("Locally: fill it in .env, then: set -a && . ./.env && set +a", file=sys.stderr)
        print("In CI: it comes from GitHub Secrets (docs/SETUP.md step 3).", file=sys.stderr)
        return 2

    parts = urlsplit(url)
    password = unquote(parts.password or "")

    def scrub(text: str) -> str:
        return text.replace(password, "***") if password else text

    host = parts.hostname or "(none)"
    port = parts.port
    user = parts.username or "(none)"
    print(f"host {host}\nport {port}\nuser {user}\ndb   {parts.path.lstrip('/') or '(none)'}")
    print(f"password {'present' if password else 'MISSING'}\n")

    problems: list[str] = []

    if "[YOUR-PASSWORD]" in url or "YOUR-PASSWORD" in url:
        problems.append(
            "The password placeholder is still in the URL. Substitute your real "
            "database password for [YOUR-PASSWORD], brackets included."
        )
    elif not password:
        problems.append("No password in the URL.")

    if host.startswith("db.") and host.endswith(".supabase.co"):
        problems.append(
            f"{host} is the DIRECT connection, which is IPv6-only on the free plan. "
            "GitHub Actions runners are IPv4-only, so CI will fail. Use the Session "
            "pooler URI instead (Connect -> Direct -> Session pooler)."
        )
    elif "pooler.supabase.com" not in host:
        problems.append(f"{host} is not a Supabase pooler host; expected *.pooler.supabase.com.")

    if port == 6543:
        problems.append(
            "Port 6543 is the TRANSACTION pooler, which does not support prepared "
            "statements -- psycopg uses them by default. Use the session pooler on 5432."
        )
    elif port != 5432:
        problems.append(f"Port {port} is unexpected; the session pooler listens on 5432.")

    if "." not in user:
        problems.append(
            f"Username {user!r} has no project ref. The pooler needs "
            "postgres.<project-ref>, not plain postgres."
        )

    if problems:
        print("FAIL  the URL is wrong before we even connect:", file=sys.stderr)
        for line in problems:
            print(f"  - {line}", file=sys.stderr)
        return 1

    print("PASS  URL shape: session pooler, port 5432, project ref in the username")

    try:
        import psycopg
    except ImportError:
        print("FAIL  psycopg is not installed: pip install -r requirements.txt", file=sys.stderr)
        return 1

    try:
        with psycopg.connect(url, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute("select version(), current_user, current_database()")
            version, who, dbname = cur.fetchone()
            print(f"PASS  connected as {who} to {dbname}")
            print(f"      {version.split(' on ')[0]}")

            cur.execute(
                "select count(*) from information_schema.tables "
                "where table_schema = 'public'"
            )
            (tables,) = cur.fetchone()

            cur.execute("select to_regclass('public.schema_migrations') is not null")
            (tracked,) = cur.fetchone()

            if tracked:
                cur.execute("select filename, applied_at from schema_migrations order by 1")
                applied = cur.fetchall()
                print(f"PASS  schema applied: {tables} table(s) in public")
                for filename, when in applied:
                    print(f"      {filename}  {when:%Y-%m-%d %H:%M}")
            else:
                print(f"      {tables} table(s) in public; schema not applied yet")
                print("\nNext: python scripts/apply_migrations.py --dry-run")
    except Exception as exc:  # noqa: BLE001
        print(f"\nFAIL  could not connect: {scrub(str(exc))}", file=sys.stderr)
        print(
            "\nA password-authentication failure means the password is wrong or was "
            "pasted with the brackets. A timeout from a correct-looking pooler host "
            "usually means the project is still provisioning or has been paused.",
            file=sys.stderr,
        )
        return 1

    print("\nDatabase is reachable.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
