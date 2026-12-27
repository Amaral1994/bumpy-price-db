"""Load `seed/aliases.csv` into `instrument_aliases`.

Separate from `loaddb` on purpose. `loaddb` fills the hot slice from R2 and takes ~41
minutes at the full universe; the alias table is a few hundred pointer rows and changes
only when the universe does. Tying the two together would mean a 41-minute job to publish
a ticker mapping, and the generator already runs apart from the backfill.

Order matters: `instruments` must be populated first, because an alias is a foreign key
onto it. A target whose prices have not been loaded yet is skipped and reported, not
inserted — see `db.alias_rows`.

    DATABASE_URL=... python -m pricedb.loadaliases [--dry-run] [--file seed/aliases.csv]
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path

from . import db

FILE = Path("seed/aliases.csv")


def read_aliases(path: Path = FILE) -> list[dict[str, str]]:
    if not path.exists():
        raise SystemExit(
            f"{path} does not exist. Generate it first:\n"
            "    python -m pricedb.universe.aliases"
        )
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def shadowed(aliases: list[dict[str, str]], seed_path: Path = Path("seed/universe.csv")):
    """Aliases that would shadow a real `(symbol, mic)`.

    Checked here as well as in the generator and in `check_db.py`, because this is the
    last point before the rows reach a table the API reads. An alias is tried after a real
    listing at the edge, so a shadowing row would be inert rather than harmful — but inert
    and wrong is how a thing stays broken for three weeks in this project.
    """
    with seed_path.open(newline="", encoding="utf-8-sig") as f:
        real = {(r["symbol"].upper(), r["mic"]) for r in csv.DictReader(f)}
    return [a for a in aliases if (a["symbol"].upper(), a["mic"]) in real]


def run(path: Path = FILE, *, dry_run: bool = False) -> dict[str, int]:
    aliases = read_aliases(path)
    print(f"{len(aliases)} alias(es) in {path}", flush=True)

    clashes = shadowed(aliases)
    if clashes:
        raise SystemExit(
            f"{len(clashes)} alias(es) would shadow a real listing, e.g. "
            f"{clashes[0]['symbol']}.{clashes[0]['mic']}. Refusing to load: a real "
            "listing has prices of its own and must never be hidden."
        )

    per_mic = Counter(a["mic"] for a in aliases)
    print("  by venue: " + ", ".join(f"{m} {n}" for m, n in per_mic.most_common()),
          flush=True)

    if dry_run:
        print("\n--dry-run: nothing written", flush=True)
        return {"aliases": 0, "skipped": 0}

    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL is not set (see docs/SETUP.md)")

    import psycopg

    with psycopg.connect(url, autocommit=False) as conn, conn.cursor() as cur:
        job = db.start_job(cur, "loadaliases")
        try:
            ids = db.instrument_ids(cur)
            rows, skipped = db.alias_rows(aliases, ids)
            written = db.replace_aliases(cur, rows)
            if skipped:
                missing = sorted(set(skipped))
                print(
                    f"  skipped {len(skipped)} alias(es) whose target is not in "
                    f"instruments ({len(missing)} distinct slug(s), e.g. {missing[0]})",
                    flush=True,
                )
            summary = {
                "aliases": written,
                "skipped": len(skipped),
                "venues": dict(per_mic),
            }
            db.finish_job(
                cur, job, status="ok", items_ok=written,
                items_failed=len(skipped), rows_written=written, notes=summary,
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            with conn.cursor() as cur2:
                db.finish_job(cur2, job, status="failed", notes={"error": str(exc)})
                conn.commit()
            raise

    print(f"\nwrote {written} alias(es)", flush=True)
    print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--file", type=Path, default=FILE)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    try:
        run(args.file, dry_run=args.dry_run)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
