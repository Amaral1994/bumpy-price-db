"""OpenFIGI identity resolution.

OpenFIGI supplies the natural key (rule 4): compositeFIGI identifies a listing,
shareClassFIGI links the same share class across venues, and securityType gives the
stock/ETF flag authoritatively. It is an open standard, free to redistribute, and needs
no API key.

Limits measured 5 Dec 2026: 10 mapping jobs per request (11 returns HTTP 413) and
25 requests/minute keyless. A free key raises the batch to 100.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from pathlib import Path

import requests

from .mics import US_MICS, VENUE_EXCH_CODES
from .net import UA

ENDPOINT = "https://api.openfigi.com/v3/mapping"
# v2: the cache under v1 stored OpenFIGI's *first* match, which was the bug fixed on
# 19 Dec 2026. Reusing it would make the fix a no-op -- the same trap as editing
# universe.csv instead of YAHOO_OVERRIDES. A new path forces a clean re-resolution.
CACHE = Path(".cache/figi.v2.json")
# Only OpenFIGI's "ETP" is an exchange-traded fund. Deliberately excluded:
#   Closed-End Fund  UK investment trusts (Scottish Mortgage, F&C, ...). 93 of them sit in
#                    the FTSE 100/250 lists, but BRIEF.md 2 excludes funds, and typing an
#                    investment trust as an ETF would be plainly wrong in the app.
#   Preference       preference shares are not common equity.
# To admit investment trusts later, add "Closed-End Fund" to STOCK_TYPES — nothing else
# needs to change.
#
# "ADR" admitted 26 Dec 2026. A depositary receipt is how a foreign company's equity
# actually trades on a US venue, in USD, under its own FIGI — to a holder it is the
# position, not a wrapper around one. Excluding it refused NIO, XPEV and CMPS on request,
# and had already dropped **seven S&P 500 / Nasdaq-100 members** into unresolved.csv
# (ARM, SNY, PDD, ARGX, NTES, SKHY, ONC), so the exclusion was losing index constituents
# the universe claims to cover rather than keeping exotica out.
ETP_TYPES = {"ETP"}
STOCK_TYPES = {"Common Stock", "REIT", "ADR"}


def _batch_size() -> int:
    return 100 if os.environ.get("OPENFIGI_API_KEY") else 10


def _interval() -> float:
    # keyless: 25 req/min -> 2.4 s spacing, plus headroom
    return 0.7 if os.environ.get("OPENFIGI_API_KEY") else 2.5


def _load_cache() -> dict:
    if CACHE.exists():
        return json.loads(CACHE.read_text())
    return {}


def _save_cache(cache: dict) -> None:
    CACHE.parent.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))


def _job(ticker: str, mic: str) -> dict:
    """Build one mapping job.

    US names do not resolve from the operating MIC — XNAS returns no match — so use the
    composite exchCode instead. See CLAUDE.md gotchas.
    """
    if mic in US_MICS:
        return {"idType": "TICKER", "idValue": ticker, "exchCode": "US"}
    return {"idType": "TICKER", "idValue": ticker, "micCode": mic}


# Suffixes and corporate-form words that carry no identifying information. Stripping them
# stops "EUROWAG GROUP PLC" from scoring badly against a seed name of "Eurowag".
_NOISE = re.compile(
    r"\b(plc|nv|n\.v|sa|s\.a|ag|se|spa|s\.p\.a|asa|ab|a/s|oyj|inc|corp|co|ltd|limited|"
    r"holding|holdings|group|the|class|cl|ord|shs|&)\b",
    re.I,
)
# Below this, a name is not the same company by any reading.
NAME_FLOOR = 0.6


def _norm(name: str | None) -> str:
    cleaned = _NOISE.sub(" ", (name or "").lower().replace(".", " ").replace(",", " "))
    return " ".join(cleaned.split())


def name_score(a: str | None, b: str | None) -> float:
    """How alike two security names are, 0..1, ignoring corporate-form noise."""
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def pick(
    matches: list[dict], expected_name: str | None, *, mic: str | None = None,
) -> tuple[dict | None, str | None]:
    """Choose the match that is actually the listing we asked for.

    **`micCode` does not constrain OpenFIGI to the venue.** Measured 19 Dec 2026: ticker
    EWG with `micCode: XLON` returns four rows — three iShares MSCI Germany ETF lines on
    exchCodes EU/XL/E1 and, *fourth*, Eurowag Group on LN. Taking `data[0]`, as this
    module did until then, stored the ETF's FIGI under a slug claiming to be Eurowag on
    XLON. Prices fetched from Yahoo's `EWG.L` were the real FTSE 250 share, so correct
    prices sat under an identity naming a different security — the `IHG.L` mistake moved
    from the price layer to the key layer, and far worse there, because `slug` is
    immutable (rule 4) and R2 object paths are built from it.

    "First match wins" is exactly how `yfinance.isin` fails, documented in CLAUDE.md and
    then repeated here against a different provider.

    **The venue's own exchCode is the discriminator, not the name.** A first attempt
    scored candidate names against the constituent-list name and refused anything
    ambiguous, which looked right on EWG and SHC and was wrong in general: ULVR returns
    four rows all named UNILEVER PLC, so the name separates nothing and the row would
    have been dropped. Worse, it silently preferred `UNITE GROUP PLC` (a multilateral
    line) over `UNITE GROUP PLC/THE` (the real London listing) purely on a suffix.

    So filter to the venue first; the name only breaks a tie between genuinely distinct
    listings that remain. A candidate set with one composite FIGI needs no name at all.
    Returns (chosen, reason_it_was_rejected); a pair that cannot be resolved is left
    unresolved rather than guessed, because a confidently wrong immutable key is worse
    than a row in `unresolved.csv`.
    """
    if not matches:
        return None, "no_figi"

    codes = VENUE_EXCH_CODES.get((mic or "").upper()) if mic else None
    pool = matches
    if codes:
        pool = [m for m in matches if (m.get("exchCode") or "").upper() in codes]
        if not pool:
            # The ticker resolves, but nothing on this venue. Guessing from another
            # venue's line is precisely the EWG failure.
            return None, "no_listing_on_venue"

    # Several rows can share one composite FIGI (XL and E1 commonly do); that is one
    # listing described twice, not a choice.
    distinct: dict[str, dict] = {}
    for m in pool:
        distinct.setdefault((m.get("compositeFIGI") or "").upper(), m)
    if len(distinct) == 1:
        return next(iter(distinct.values())), None

    if not expected_name:
        return None, "ambiguous:no_name"

    scored = sorted(
        ((name_score(m.get("name"), expected_name), m) for m in distinct.values()),
        key=lambda t: t[0],
        reverse=True,
    )
    best_score, best = scored[0]
    if best_score < NAME_FLOOR:
        return None, f"name_mismatch:{best_score:.2f}:{best.get('name')}"
    if best_score - scored[1][0] < 0.05:
        return None, f"ambiguous:{best_score:.2f}~{scored[1][0]:.2f}"
    return best, None


def resolve(
    pairs: list[tuple[str, str]], *, progress: bool = True,
    names: dict[tuple[str, str], str] | None = None,
) -> dict[tuple[str, str], dict]:
    """Resolve (ticker, mic) pairs to FIGI identity. Cached across runs.

    `names` supplies the constituent-list name per pair, which `pick` needs to tell the
    venue's own listing from a same-ticker security elsewhere. Without it a pair with
    several matches resolves to nothing rather than to a guess.
    """
    cache = _load_cache()
    todo = [p for p in pairs if f"{p[0]}|{p[1]}" not in cache]
    size = _batch_size()
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if key := os.environ.get("OPENFIGI_API_KEY"):
        headers["X-OPENFIGI-APIKEY"] = key

    if progress and todo:
        print(f"  OpenFIGI: {len(todo)} to resolve, {len(pairs) - len(todo)} cached "
              f"(~{len(todo) / size * _interval() / 60:.1f} min)")

    for i in range(0, len(todo), size):
        chunk = todo[i : i + size]
        jobs = [_job(t, m) for t, m in chunk]
        for attempt in range(4):
            try:
                r = requests.post(ENDPOINT, json=jobs, headers=headers, timeout=60)
                if r.status_code == 429:
                    time.sleep(float(r.headers.get("retry-after", 8)) + 2)
                    continue
                r.raise_for_status()
                for (t, m), res in zip(chunk, r.json(), strict=True):
                    matches = res.get("data") or []
                    chosen, reason = pick(matches, (names or {}).get((t, m)), mic=m)
                    data = chosen or {}
                    cache[f"{t}|{m}"] = {
                        "composite_figi": data.get("compositeFIGI"),
                        "figi": data.get("figi"),
                        "share_class_figi": data.get("shareClassFIGI"),
                        "security_type": data.get("securityType"),
                        "name": data.get("name"),
                        "exch_code": data.get("exchCode"),
                        # Kept so a rejected pair explains itself in unresolved.csv
                        # instead of looking like OpenFIGI simply had nothing.
                        "candidates": len(matches),
                        "rejected": reason,
                    }
                break
            except requests.RequestException:
                if attempt == 3:
                    for t, m in chunk:
                        cache.setdefault(f"{t}|{m}", {"composite_figi": None})
                else:
                    time.sleep(4 * (attempt + 1))
        if progress and (i // size) % 10 == 0:
            print(f"    {min(i + size, len(todo))}/{len(todo)}", flush=True)
        _save_cache(cache)
        time.sleep(_interval())

    _save_cache(cache)

    # Bloomberg writes a dot in a ticker as a slash, and OpenFIGI follows it. Two shapes:
    #
    #   trailing  BAE Systems is `BA.` on the LSE and `BA/` at OpenFIGI. Queried bare,
    #             `BA` returns no London line at all -- only Boeing's XL/E1/EU rows -- so
    #             the seed stored **Boeing's FIGI** under a slug claiming BAE Systems on
    #             XLON, while Yahoo's `BA.L` served the real BAE prices. A bare ticker
    #             that collides with a foreign company is the worst shape this takes,
    #             because it resolves confidently to the wrong thing.
    #   infix     a US share class: Berkshire Hathaway Cl B is `BRK.B` everywhere a human
    #             writes it and `BRK/B` at OpenFIGI. This one does not resolve wrongly, it
    #             simply returns nothing -- which is why **no dotted ticker at all reached
    #             the seed** and Berkshire, a top-five S&P 500 constituent, was absent
    #             until 26 Dec 2026 along with Brown-Forman. A silent gap in the index the
    #             universe is built from, from the same convention, found by a holdings
    #             list rather than by any check here.
    #
    # So the retry is not LSE-only: substitute the dot wherever there is one, and append
    # the slash only for a venue that writes it trailing.
    def _dotted(ticker: str, mic: str) -> str | None:
        if "." in ticker:
            return ticker.replace(".", "/")
        if VENUE_EXCH_CODES.get(mic) == frozenset({"LN"}):
            return f"{ticker}/"
        return None

    retry = [
        p for p in pairs
        if cache.get(f"{p[0]}|{p[1]}", {}).get("rejected")
        in {"no_listing_on_venue", "no_figi"}
        and _dotted(*p)
    ]
    if retry:
        if progress:
            print(f"  retrying {len(retry)} ticker(s) in dotted form", flush=True)
        for i in range(0, len(retry), size):
            chunk = retry[i : i + size]
            jobs = [_job(_dotted(t, m), m) for t, m in chunk]
            try:
                r = requests.post(ENDPOINT, json=jobs, headers=headers, timeout=60)
                r.raise_for_status()
            except requests.RequestException:
                continue
            for (t, m), res in zip(chunk, r.json(), strict=True):
                matches = res.get("data") or []
                chosen, reason = pick(matches, (names or {}).get((t, m)), mic=m)
                if not chosen:
                    continue
                cache[f"{t}|{m}"] = {
                    "composite_figi": chosen.get("compositeFIGI"),
                    "figi": chosen.get("figi"),
                    "share_class_figi": chosen.get("shareClassFIGI"),
                    "security_type": chosen.get("securityType"),
                    "name": chosen.get("name"),
                    "exch_code": chosen.get("exchCode"),
                    "candidates": len(matches),
                    "rejected": reason,
                }
            time.sleep(_interval())
        _save_cache(cache)

    return {p: cache.get(f"{p[0]}|{p[1]}", {}) for p in pairs}


def classify(security_type: str | None) -> str | None:
    """Map OpenFIGI securityType to our two-valued `type`. None = not a stock or ETF."""
    if not security_type:
        return None
    if security_type in ETP_TYPES:
        return "etf"
    if security_type in STOCK_TYPES:
        return "stock"
    return None


ISIN_CACHE = Path(".cache/figi.isin.json")
#: Share-class enumeration. A separate cache from the ISIN one because the id type, and
#: therefore the result set, is different: `ID_ISIN` names one security, the share-class
#: FIGI names the whole class.
SHARE_CLASS_CACHE = Path(".cache/figi.shareclass.json")


def _load_isin_cache() -> dict:
    if ISIN_CACHE.exists():
        return json.loads(ISIN_CACHE.read_text())
    return {}


def _enumerate(
    id_type: str, values: list[str], cache_path: Path, *, progress: bool, label: str,
) -> dict[str, list[dict]]:
    """Enumerate listings for a batch of identifiers, cached across runs.

    Shared by the ISIN and share-class routes: the batching, the 429 handling and the
    cache-on-every-chunk behaviour are identical, and only the id type differs. Written
    once so a fix to the retry policy cannot land on one route and miss the other.

    **A failed identifier is left absent from the cache, never cached as `[]`.** On a later
    read an empty list is indistinguishable from "this identifier genuinely has no
    listings", so caching the failure would make a transient error permanent.
    """
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    todo = [v for v in values if v and v not in cache]
    size = _batch_size()
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if key := os.environ.get("OPENFIGI_API_KEY"):
        headers["X-OPENFIGI-APIKEY"] = key

    if progress and todo:
        print(f"  OpenFIGI {label}: {len(todo)} to enumerate, "
              f"{len(values) - len(todo)} cached "
              f"(~{len(todo) / size * _interval() / 60:.1f} min)", flush=True)

    for i in range(0, len(todo), size):
        chunk = todo[i : i + size]
        jobs = [{"idType": id_type, "idValue": v} for v in chunk]
        for attempt in range(4):
            try:
                r = requests.post(ENDPOINT, json=jobs, headers=headers, timeout=60)
                if r.status_code == 429:
                    time.sleep(float(r.headers.get("retry-after", 8)) + 2)
                    continue
                r.raise_for_status()
                for value, res in zip(chunk, r.json(), strict=True):
                    cache[value] = res.get("data") or []
                break
            except requests.RequestException:
                if attempt == 3:
                    pass          # leave it absent; the next run retries
                else:
                    time.sleep(4 * (attempt + 1))
        if progress and (i // size) % 10 == 0:
            print(f"    {min(i + size, len(todo))}/{len(todo)}", flush=True)
        cache_path.parent.mkdir(exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=0, sort_keys=True))
        time.sleep(_interval())

    cache_path.parent.mkdir(exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=0, sort_keys=True))
    return {v: cache[v] for v in values if v in cache}


def listings_for_isin(
    isins: list[str], *, progress: bool = True,
) -> dict[str, list[dict]]:
    """Every listing OpenFIGI knows for each ISIN, unfiltered. Cached across runs.

    `idType: ID_ISIN` enumerates a share class across *all* venues -- 193 rows for
    Vanguard FTSE All-World, one per line and per currency variant.

    Returns the raw rows. Filtering to a venue is the caller's job: `micCode` does not
    constrain results (see `pick`), so the only reliable venue test is `exchCode`.
    """
    return _enumerate("ID_ISIN", isins, ISIN_CACHE, progress=progress, label="ISIN")


def listings_for_share_classes(
    share_class_figis: list[str], *, progress: bool = True,
) -> dict[str, list[dict]]:
    """Every listing OpenFIGI knows for each share-class FIGI. Cached across runs.

    This is the alias layer's source. It is preferred over the ISIN route for one blunt
    reason: **every seed row carries `share_class_figi`, and only 306 of 1,690 carry an
    ISIN**, so the ISIN route can see barely a fifth of the universe. Measured 26 Dec 2026,
    `ID_BB_GLOBAL_SHARE_CLASS_LEVEL` returns 284 rows for iShares Core S&P 500, 209 for
    iShares Core EM IMI and 193 for Vanguard FTSE All-World -- the full cross-listing set
    each time, London included.

    The same caveat as `listings_for_isin` applies and matters more here, because the
    result sets are large: these rows span real venues, multilateral trading facilities and
    OTC lines indiscriminately. `aliases.venue_map` is what separates them, and it does so
    from our own holdings rather than from any assumption about what a code means.
    """
    return _enumerate(
        "ID_BB_GLOBAL_SHARE_CLASS_LEVEL", share_class_figis, SHARE_CLASS_CACHE,
        progress=progress, label="share class",
    )
