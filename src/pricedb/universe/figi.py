"""OpenFIGI identity resolution.

OpenFIGI supplies the natural key (rule 4): compositeFIGI identifies a listing,
shareClassFIGI links the same share class across venues, and securityType gives the
stock/ETF flag authoritatively. It is an open standard, free to redistribute, and needs
no API key.

Limits measured 5 Dec 2026: 10 mapping jobs per request (11 returns HTTP 413) and
25 requests/minute keyless. A free key raises the batch to 100.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import requests

from .mics import US_MICS
from .net import UA

ENDPOINT = "https://api.openfigi.com/v3/mapping"
CACHE = Path(".cache/figi.json")
# Only OpenFIGI's "ETP" is an exchange-traded fund. Deliberately excluded:
#   Closed-End Fund  UK investment trusts (Scottish Mortgage, F&C, ...). 93 of them sit in
#                    the FTSE 100/250 lists, but BRIEF.md 2 excludes funds, and typing an
#                    investment trust as an ETF would be plainly wrong in the app.
#   Preference       preference shares are not common equity.
# To admit investment trusts later, add "Closed-End Fund" to STOCK_TYPES — nothing else
# needs to change.
ETP_TYPES = {"ETP"}
STOCK_TYPES = {"Common Stock", "REIT"}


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


def resolve(pairs: list[tuple[str, str]], *, progress: bool = True) -> dict[tuple[str, str], dict]:
    """Resolve (ticker, mic) pairs to FIGI identity. Cached across runs."""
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
                    data = (res.get("data") or [{}])[0]
                    cache[f"{t}|{m}"] = {
                        "composite_figi": data.get("compositeFIGI"),
                        "figi": data.get("figi"),
                        "share_class_figi": data.get("shareClassFIGI"),
                        "security_type": data.get("securityType"),
                        "name": data.get("name"),
                        "exch_code": data.get("exchCode"),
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
