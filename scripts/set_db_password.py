#!/usr/bin/env python3
"""Test a database password against Supabase, then store it as the DATABASE_URL secret.

    python scripts/set_db_password.py --ref <project-ref> --region aws-0-eu-central-1

Setting the secret and finding out whether it works were two separate steps, a minute of
CI apart, so a failure never said which half was wrong. This does both at once: the secret
is only written after a connection actually succeeds.

The password is read with getpass, percent-encoded, and never printed. A paste that picked
up a stray space is tried stripped as well, because that failure is invisible otherwise.
"""

from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pricedb.dburl import describe  # noqa: E402

SECRET = "DATABASE_URL"


def build(ref: str, region: str, password: str) -> str:
    return (
        f"postgresql://postgres.{ref}:{urllib.parse.quote(password, safe='')}"
        f"@{region}.pooler.supabase.com:5432/postgres"
    )


def try_connect(url: str) -> str | None:
    """Return None on success, or a short reason."""
    import psycopg

    try:
        with psycopg.connect(url, connect_timeout=20) as conn, conn.cursor() as cur:
            cur.execute("select 1")
        return None
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "password authentication failed" in text:
            return "password rejected"
        if "Tenant or user not found" in text:
            return "project ref or region wrong"
        return text.splitlines()[0][:120]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", help="Supabase project ref; defaults to the one in SUPABASE_URL")
    ap.add_argument("--region", required=True, help="e.g. aws-0-eu-central-1")
    ap.add_argument("--no-set", action="store_true", help="test only, do not touch the secret")
    args = ap.parse_args()

    ref = args.ref
    if not ref and os.environ.get("SUPABASE_URL"):
        ref = urllib.parse.urlsplit(os.environ["SUPABASE_URL"]).hostname.split(".")[0]
    if not ref:
        print("Need --ref (or SUPABASE_URL in the environment).", file=sys.stderr)
        return 2

    print(f"host  {args.region}.pooler.supabase.com:5432")
    print(f"user  postgres.{ref}\n")

    password = getpass.getpass("database password (hidden): ")
    if not password:
        print("\nNothing was entered. If you pasted, the paste did not register.", file=sys.stderr)
        return 2

    # A trailing space or newline from a copy survives getpass and is impossible to see.
    candidates = [("as entered", password)]
    if password.strip() != password:
        candidates.append(("with surrounding whitespace removed", password.strip()))

    print(f"\n{len(password)} characters entered. Testing...\n")

    for label, candidate in candidates:
        url = build(ref, args.region, candidate)
        report = describe(url)
        if not report.ok:
            print(f"FAIL  {label}: {report.problems[0]}", file=sys.stderr)
            continue

        reason = try_connect(url)
        if reason is None:
            print(f"PASS  connected ({label})")
            if args.no_set:
                print("\n--no-set given, secret unchanged.")
                return 0
            subprocess.run(
                ["gh", "secret", "set", SECRET], input=url.encode(), check=True
            )
            print(f"\n{SECRET} set from the password that just worked.")
            return 0
        print(f"FAIL  {label}: {reason}")

    print(
        "\nThe password does not match. Three things to check, in order:\n"
        "  1. Did the reset in Supabase actually complete? Reset it again and copy the\n"
        "     new value immediately -- it is shown once.\n"
        "  2. Is the region right? Yours should match the Session pooler host in\n"
        "     Supabase's Connect dialog.\n"
        "  3. Try typing the password by hand rather than pasting.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
