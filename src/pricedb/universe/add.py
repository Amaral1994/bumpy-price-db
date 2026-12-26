"""Add a manually requested listing to seed/universe.csv.

A full `universe.build` re-fetches every Wikipedia table and Nasdaq screener and
re-resolves ~1,650 FIGIs, so using it to add one row risks churning the other 1,646 if a
source page has drifted since. This adds just the rows named in `sources.EXTRA_LISTINGS`,
through the same `make_record` the rebuild uses, so the result is identical to what a
rebuild would have produced for that row.

    python -m pricedb.universe.add                 # every EXTRA_LISTINGS row not yet present
    python -m pricedb.universe.add --ticker VWRL --mic XLON
    python -m pricedb.universe.add --dry-run

The row must be declared in EXTRA_LISTINGS first -- this reads that list, it does not take
an arbitrary ticker. That is what stops the CSV and the generator from diverging, which is
the trap CLAUDE.md records for YAHOO_OVERRIDES.
"""

from __future__ import annotations

import argparse
import csv

import pandas as pd

from . import figi, sources
from .build import SEED, make_record


def _opt(value: object) -> str | None:
    """A missing EXTRA_LISTINGS key arrives as NaN once the list becomes a frame."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    return text or None


def pending(ticker: str | None = None, mic: str | None = None) -> pd.DataFrame:
    """EXTRA_LISTINGS rows, optionally narrowed to one (ticker, mic)."""
    ex = sources.extra_listings()
    if ticker:
        ex = ex[ex["ticker"].str.upper() == ticker.upper()]
    if mic:
        ex = ex[ex["mic"].str.upper() == mic.upper()]
    return ex.reset_index(drop=True)


def add(ticker: str | None, mic: str | None, *, apply: bool) -> int:
    cand = pending(ticker, mic)
    if not len(cand):
        print("nothing to add: no matching row in sources.EXTRA_LISTINGS")
        return 0

    uni = pd.read_csv(SEED, dtype=str, keep_default_na=False)
    have_slug = set(uni["slug"])
    # (symbol, mic) is unique in Postgres and the constraint ignores is_active, so a
    # clash here becomes a UniqueViolation at load time (CLAUDE.md). Catch it now.
    have_pair = {(r.symbol.upper(), r.mic.upper()) for r in uni.itertuples(index=False)}

    # A row may declare its own identity instead of being resolved. That is only for a
    # listing whose composite FIGI OpenFIGI has withdrawn -- a delisted line -- where
    # resolution cannot succeed by construction and the slug keys on the share class
    # instead (see EXTRA_LISTINGS). Resolving it anyway would spend a call to be told
    # "no identifier found" and then refuse the row.
    declared = {
        (r.ticker, r.mic): {
            "composite_figi": _opt(getattr(r, "composite_figi", None)),
            "share_class_figi": _opt(getattr(r, "share_class_figi", None)),
            "figi": _opt(getattr(r, "figi", None)),
            "security_type": _opt(getattr(r, "security_type", None)),
            "key_figi": _opt(getattr(r, "key_figi", None)),
            "slug_key": _opt(getattr(r, "slug_key", None)),
        }
        for r in cand.itertuples(index=False)
        if _opt(getattr(r, "key_figi", None)) or _opt(getattr(r, "slug_key", None))
    }
    pairs = [(r.ticker, r.mic) for r in cand.itertuples(index=False)
             if (r.ticker, r.mic) not in declared]
    names = {(r.ticker, r.mic): r["name"] if isinstance(r, dict) else r.name
             for r in cand.itertuples(index=False)}
    ident = figi.resolve(pairs, names=names) if pairs else {}
    for pair, info in declared.items():
        if info.get("slug_key"):
            print(f"  declared identity for {pair[0]}.{pair[1]}: slug keys on the "
                  f"TICKER '{info['slug_key']}' -- no FIGI of either kind exists")
        else:
            print(f"  declared identity for {pair[0]}.{pair[1]}: slug keys on "
                  f"{info['key_figi']} (composite withdrawn)")
    ident.update(declared)

    added, skipped = [], []
    for row in cand.itertuples(index=False):
        rec, rej = make_record(
            ticker=row.ticker, mic=row.mic, name=row.name, isin=row.isin,
            currency=row.currency, source_list=row.source_list,
            price_unit=getattr(row, "price_unit", None),
            info=ident.get((row.ticker, row.mic), {}),
        )
        if rej and not rec:
            print(f"  REFUSED {row.ticker}.{row.mic}: {rej['reason']}")
            skipped.append(rej)
            continue
        if rej:
            print(f"  note {row.ticker}.{row.mic}: {rej['reason']}")
        if rec["slug"] in have_slug:
            print(f"  already present: {rec['slug']} ({rec['symbol']} {rec['mic']})")
            continue
        clash = (rec["symbol"].upper(), rec["mic"].upper())
        if clash in have_pair:
            print(f"  REFUSED {rec['symbol']}.{rec['mic']}: (symbol, mic) already taken by "
                  f"a different slug -- correcting an identity means a delete, not an add")
            skipped.append({"ticker": row.ticker, "mic": row.mic, "reason": "pair_taken"})
            continue
        added.append(rec)

    if not added:
        print("\nno new rows")
        return 1 if skipped else 0

    print(f"\n{len(added)} row(s) to add:")
    for r in added:
        print(f"  {r['slug']}  {r['symbol']:8} {r['mic']:6} {r['type']:5} "
              f"{r['currency']}/{r['price_unit']:5} isin={r['isin'] or '-':14} "
              f"yahoo={r['yahoo_symbol']:10} share_class={r['share_class_figi']}")
        print(f"      {r['name']}")

    if not apply:
        print("\nDRY RUN -- pass --apply to write seed/universe.csv")
        return 0

    # Append rather than rewrite. `to_csv` on the whole frame re-emits all 1,646 existing
    # rows, and it does not reproduce them byte for byte -- the seed is CRLF and pandas
    # wrote LF, so adding one row showed up as a 1,647-line diff. An append also cannot
    # reorder or requote a row it was never asked to touch.
    raw = open(SEED, "rb").read()
    terminator = "\r\n" if raw.rstrip().endswith(b"\r") or b"\r\n" in raw[:400] else "\n"
    cols = list(uni.columns)
    with open(SEED, "a", encoding="utf-8", newline="") as fh:
        if not raw.endswith(terminator.encode()):
            fh.write(terminator)
        w = csv.writer(fh, lineterminator=terminator)
        for r in added:
            w.writerow(["" if r.get(c) is None else r.get(c, "") for c in cols])
    after = pd.read_csv(SEED, dtype=str, keep_default_na=False)
    print(f"\nappended to {SEED}: {len(uni)} -> {len(after)} rows")
    return 1 if skipped else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ticker")
    ap.add_argument("--mic")
    ap.add_argument("--apply", action="store_true", help="write the CSV (default: dry run)")
    ap.add_argument("--dry-run", action="store_true", help="explicit no-op, the default")
    args = ap.parse_args()
    raise SystemExit(add(args.ticker, args.mic, apply=args.apply and not args.dry_run))


if __name__ == "__main__":
    main()
