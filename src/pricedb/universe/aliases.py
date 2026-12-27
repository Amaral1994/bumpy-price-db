"""Derive the alias layer: tickers we do not hold, mapped to the instrument we do.

The universe is listing-centric (rule 4), so the same fund on London, Xetra, Amsterdam,
SIX and Milan is five instruments and we hold only some of them. A holder who searches
`CSPX` gets a 404 even though `SXR8.XETR` is the same fund under the same ISIN. This
module closes that gap without storing a single extra price: an alias is a pointer.

Decided 24 Dec 2026 over both the status quo and a fund-centric rewrite. The measured
basis for serving one venue in place of another, same fund, is a **0.07-0.20% median price
difference from 2012 on**, p95 under 0.75%. Launch-year noise is large and confined to
whichever line was illiquid -- which in the case tested was the *London* one, so a single
canonical series is sometimes the better data, not a compromise.

What does not convert is disclosed rather than hidden, because it is not nothing:
trading calendars differ by about 7 days a year, `currency=native` returns the **target's**
currency and not the alias's, and distributions on a dist line are only approximate once
converted. `x-aliased-from` and `aliased_from` carry that at the API.

**Where the candidates come from.** `ID_BB_GLOBAL_SHARE_CLASS_LEVEL` enumerates every
listing of a share class -- 284 rows for iShares Core S&P 500, 193 for Vanguard FTSE
All-World. Every seed row already carries `share_class_figi`, so this covers the whole
universe, where the ISIN route would reach only the 306 rows that carry an ISIN. ISIN
enumeration (`figi.listings_for_isin`) returns the same shape and is kept as a cross-check.

**Two things are deliberately refused rather than guessed.**

1. *A venue we cannot identify.* `compositeFIGI` is country-level, so one composite spans
   many exchange codes, and `micCode` does not constrain OpenFIGI at all. Measured
   26 Dec 2026, **ARCX, XNAS and XNYS share every one of their twenty exchange codes** --
   `US`, `UN`, `UW`, `UQ` and the rest appear for all three -- so no exchange code can say
   which US venue a candidate belongs to. The map is therefore built from our own holdings
   and keeps only codes that resolve to exactly **one** MIC; everything else is skipped and
   counted. That drops US cross-listings entirely, which is the correct answer rather than
   a limitation: a US ticker is unique nationally and the gap this closes is European.
2. *A share class where we hold more than one listing.* Then "the instrument we do hold" is
   not a single answer, and OpenFIGI does not return a currency to break the tie with.
   Those are skipped and counted too. Over-aliasing points a chart at the wrong series;
   under-aliasing leaves a 404 that was already there.
"""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from pathlib import Path

from .figi import listings_for_share_classes
from .mics import US_MICS

SEED = Path("seed/universe.csv")
#: Listings we know about and deliberately do NOT serve. They are not in `universe.csv`,
#: but 0005 *inserted* them into `instruments` and cleared `is_active`, so Postgres holds
#: a row the seed does not -- and an alias on that pair would shadow it.
UNRESOLVED = Path("seed/unresolved.csv")
OUT = Path("seed/aliases.csv")

FIELDNAMES = ("symbol", "mic", "target_slug", "share_class_figi", "candidate_figi", "source")

#: Exchange codes that never identify a venue on their own, whatever our holdings say.
#: `LA` and `LU` ride along on German composites but are not German venues.
NEVER = frozenset({"LA", "LU"})


def _us_codes(claims: dict[str, set[str]]) -> set[str]:
    """Every code any US venue claims -- unusable even where it looks 1:1.

    ARCX, XNAS and XNYS share all 20 of their exchange codes (measured 19 Dec 2026), so a
    code is only 1:1 to one of them when our holdings happen to be thin on the others.
    Measured 26 Dec 2026: `UW` and `UR` mapped to XNAS and `UQ` to ARCX on exactly that
    accident, producing `FER.XNAS -> ...-xmad` and `LOGI.XNAS -> ...-xswx` -- a genuine,
    liquid USD listing pointed at a EUR and a CHF one. A US holder typing `LOGI` expects
    dollars, and placing a ticker on the wrong US venue is a slug-level identity error,
    which is the one thing an immutable slug cannot absorb (rule 4).

    So the exclusion is on the **alias's** venue, not the target's. A target in the US is
    fine: `0A1U.XLON -> UBER.XNYS` serves genuine Uber prices, and the venue is read from
    our own seed rather than inferred from a code.
    """
    return {code for code, mics in claims.items() if mics & US_MICS}


def load_seed(path: Path = SEED) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def excluded_pairs(path: Path = UNRESOLVED) -> set[tuple[str, str]]:
    """`(symbol, mic)` pairs that exist in `instruments` but not in the seed.

    `unresolved.csv` is the record of a listing we resolved, understood, and chose not to
    price -- `AD.XBRU` is Ahold Delhaize's real Brussels line, which Yahoo does not carry.
    0005 deactivated those rows rather than deleting them, so **Postgres holds a row the
    seed does not**, and a generator that only reads the seed cannot see it.

    That divergence is what let `AD.XBRU` through to the live table on 27 Dec 2026, caught
    by `check_db.py`. An alias there would not merely shadow a row: it would route around
    a deliberate decision not to serve one, and serve **Amsterdam** prices under a
    Brussels ticker -- which CLAUDE.md names, about this exact instrument, as "the IHG.L
    mistake made on purpose".
    """
    if not path.exists():
        return set()
    with path.open(newline="", encoding="utf-8-sig") as f:
        return {
            (r["ticker"].upper(), r["mic"])
            for r in csv.DictReader(f)
            if r.get("ticker") and r.get("mic")
        }


def venue_map(
    rows: list[dict[str, str]], listings: dict[str, list[dict]]
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Build `exchCode -> MIC` from our own holdings, keeping only 1:1 codes.

    For every listing we hold, the rows of its share class that carry *our* composite tell
    us which exchange codes that venue answers to. A code claimed by two MICs is unusable
    and is dropped: that is what happens to every US code, since ARCX, XNAS and XNYS are
    indistinguishable this way.

    Returns the usable map and, for the record, the codes that were dropped and why.
    """
    claims: dict[str, set[str]] = defaultdict(set)
    ours = {r["composite_figi"].upper(): r["mic"] for r in rows if r["composite_figi"]}

    for data in listings.values():
        for row in data:
            composite = (row.get("compositeFIGI") or "").upper()
            code = row.get("exchCode")
            if code and composite in ours:
                claims[code].add(ours[composite])

    blocked = NEVER | _us_codes(claims)
    usable = {
        code: next(iter(mics))
        for code, mics in claims.items()
        if len(mics) == 1 and code not in blocked
    }
    contested = {
        code: mics
        for code, mics in claims.items()
        if len(mics) > 1 or code in blocked
    }
    return usable, contested


def derive(
    rows: list[dict[str, str]],
    listings: dict[str, list[dict]],
    *,
    venues: dict[str, str] | None = None,
    unresolved: Path = UNRESOLVED,
) -> tuple[list[dict[str, str]], Counter]:
    """Alias rows plus a tally of everything refused, by reason.

    An alias is emitted only when all of these hold:

    * the candidate's `compositeFIGI` is **not** one we already hold -- otherwise it is the
      instrument, not an alias;
    * its exchange code maps to exactly one MIC (see `venue_map`);
    * exactly one listing of that share class is held, so the target is unambiguous;
    * `(symbol, mic)` is not a real instrument. **An alias must never shadow a real
      listing**: the real row has prices of its own and the alias would hide them.
    """
    held_composites = {r["composite_figi"].upper() for r in rows if r["composite_figi"]}
    # Seeded pairs AND pairs we deliberately do not serve. The second set is invisible
    # in the seed by construction; see `excluded_pairs`.
    held_pairs = {(r["symbol"].upper(), r["mic"]) for r in rows} | excluded_pairs(unresolved)
    by_share: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in rows:
        if r.get("share_class_figi"):
            by_share[r["share_class_figi"].upper()].append(r)

    # The map is normally learned from `rows` themselves. It is injectable because the
    # learning is only as broad as our holdings: a venue where we hold nothing is a venue
    # whose exchange code we have never seen, so a caller reasoning about one listing in
    # isolation would get an empty map and conclude, wrongly, that nothing can be aliased.
    usable = venues if venues is not None else venue_map(rows, listings)[0]
    out: dict[tuple[str, str], dict[str, str]] = {}
    why: Counter = Counter()

    for share_class, held in sorted(by_share.items()):
        data = listings.get(share_class) or []
        if not data:
            why["share_class_not_enumerated"] += 1
            continue
        if len(held) > 1:
            # Ambiguous target; see the module docstring.
            why["several_listings_held"] += 1
            continue
        target = held[0]

        for row in data:
            composite = (row.get("compositeFIGI") or "").upper()
            ticker = (row.get("ticker") or "").upper()
            code = row.get("exchCode")
            if not composite or not ticker:
                why["row_without_composite_or_ticker"] += 1
                continue
            if composite in held_composites:
                why["already_held"] += 1
                continue
            mic = usable.get(code)
            if mic is None:
                why["venue_not_identifiable"] += 1
                continue
            if (ticker, mic) in held_pairs:
                # Would shadow a real listing. This is the assertion `check_db.py` makes
                # against the live table; refusing here means it can never be violated.
                why["would_shadow_real_listing"] += 1
                continue
            key = (ticker, mic)
            if key in out:
                if out[key]["target_slug"] != target["slug"]:
                    # Two funds' candidates collide on one (ticker, MIC). Neither can win.
                    why["candidate_collision"] += 1
                    # The first candidate was already counted as emitted. Withdraw it,
                    # or the tally reports an alias the file does not contain.
                    why["aliased"] -= 1
                    out.pop(key, None)
                    held_pairs.add(key)       # block it for the rest of the run
                continue
            out[key] = {
                "symbol": ticker,
                "mic": mic,
                "target_slug": target["slug"],
                "share_class_figi": share_class,
                "candidate_figi": composite,
                "source": "openfigi",
            }
            why["aliased"] += 1

    return [out[k] for k in sorted(out)], why


def write(aliases: list[dict[str, str]], path: Path = OUT) -> int:
    """Write `seed/aliases.csv`, CRLF like the universe seed, sorted and deterministic."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES, lineterminator="\r\n")
        w.writeheader()
        for row in aliases:
            w.writerow(row)
    return len(aliases)


def build(*, seed: Path = SEED, out: Path = OUT, progress: bool = True) -> list[dict[str, str]]:
    rows = load_seed(seed)
    share_classes = sorted(
        {r["share_class_figi"].upper() for r in rows if r.get("share_class_figi")}
    )
    if progress:
        print(f"{len(rows)} instruments, {len(share_classes)} share classes", flush=True)

    listings = listings_for_share_classes(share_classes, progress=progress)
    usable, contested = venue_map(rows, listings)
    if progress:
        print(f"\nvenue map: {len(usable)} usable exchange code(s), "
              f"{len(contested)} contested", flush=True)
        for code, mics in sorted(contested.items())[:6]:
            print(f"  {code}: claimed by {', '.join(sorted(mics))}", flush=True)
        if len(contested) > 6:
            print(f"  ... and {len(contested) - 6} more", flush=True)

    aliases, why = derive(rows, listings)
    if progress:
        print(f"\n{len(aliases)} aliases", flush=True)
        for reason, n in why.most_common():
            print(f"  {reason:<30}{n}", flush=True)
        per_mic = Counter(a["mic"] for a in aliases)
        print("\nby venue:", flush=True)
        for mic, n in per_mic.most_common():
            print(f"  {mic:<8}{n}", flush=True)

    write(aliases, out)
    if progress:
        print(f"\nwrote {out}", flush=True)
    return aliases


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seed", type=Path, default=SEED)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    build(seed=args.seed, out=args.out, progress=not args.quiet)


if __name__ == "__main__":
    main()
